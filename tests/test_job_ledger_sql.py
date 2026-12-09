"""A job's ledger rows, selected in SQL, must equal filtering the full ledger.

The job stages used to read a job's revenue and expenses by loading every
ledger row (``Treasury.entries``), several times per job and partly under the
treasury lock: ~400ms a read at 100k entries. They now use
``Treasury.entries_for_job`` and ``Treasury.expense_aggregate``. The scan
defines the semantics; these tests compare the two on random ledgers built to
hit the edges: NULL vendors and job ids, every kind, refunds, and ties on ``ts``
(ordered by ``id``, as the scan is) so "the first revenue entry" is the same row.
"""

from __future__ import annotations

import random
import sqlite3
import time
import uuid
from dataclasses import asdict
from types import SimpleNamespace

import pytest

from solvent.guardrails import Guardrails, SpendPolicy
from solvent.pricing import PricingPolicy
from solvent.stages import StageRunner
from solvent.stages_fulfill import _FulfillStagesMixin
from solvent.stripe_client import StripeClient
from solvent.treasury import REFUND_VENDOR, Treasury

VENDORS = [None, "nvidia-nemotron", "web-search-api", REFUND_VENDOR, "pdf-render-saas"]
JOBS = [None, "J1", "J2", "J3"]
KINDS = ["revenue", "expense", "capital"]
UNSET = object()


def _ledger(tmp_path, seed: int) -> Treasury:
    rng = random.Random(seed)
    t = Treasury(tmp_path / f"l{seed}.db")
    t.seed(1_000_000)
    now = time.time()
    shared_ts = [now - 10, now - 500, now - 86_400]  # ties: order falls to id
    rows = [
        (
            ("rs_" if rng.random() < 0.2 else "le_") + uuid.uuid4().hex[:12],
            rng.choice(["expense", "expense", "revenue", "revenue", "capital"]),
            rng.randint(1, 900),
            "m",
            rng.choice(JOBS),
            rng.choice(VENDORS),
            rng.choice(shared_ts) if rng.random() < 0.4 else now - rng.uniform(0, 2 * 86_400),
            rng.choice([None, "pi_" + uuid.uuid4().hex[:8]]),
            rng.choice([None, "cs_" + uuid.uuid4().hex[:8]]),
            rng.choice([None, "pi_" + uuid.uuid4().hex[:8]]),
        )
        for _ in range(rng.randint(0, 150))
    ]
    with sqlite3.connect(t.path) as conn:
        conn.executemany(
            "INSERT INTO ledger (id, kind, amount_cents, memo, job_id, vendor, ts, "
            "stripe_ref, stripe_session_id, payment_ref) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
    return t


def _scan(t: Treasury, job_id, kind=None, vendor=UNSET):
    return [
        e
        for e in t.entries
        if e.job_id == job_id
        and (kind is None or e.kind == kind)
        and (vendor is UNSET or e.vendor == vendor)
    ]


@pytest.mark.parametrize("seed", range(40))
def test_entries_for_job_equals_the_scan(tmp_path, seed):
    t = _ledger(tmp_path, seed)
    for job in [*JOBS, "J-missing"]:
        for kind in [None, *KINDS]:
            for vendor in [UNSET, *VENDORS, "unknown-vendor"]:
                kw = {} if vendor is UNSET else {"vendor": vendor}
                got = [asdict(e) for e in t.entries_for_job(job, kind=kind, **kw)]
                want = [asdict(e) for e in _scan(t, job, kind, vendor)]
                assert got == want, (job, kind, vendor)


@pytest.mark.parametrize("seed", range(40))
def test_the_stages_reads_equal_their_old_scans(tmp_path, seed):
    t = _ledger(tmp_path, seed)
    stage = SimpleNamespace(t=t)
    for job in JOBS:
        # stages.py / stages_payment.py: the job's first revenue entry.
        first = next((e for e in t.entries if e.job_id == job and e.kind == "revenue"), None)
        new = t.entries_for_job(job, kind="revenue")[:1]
        assert [asdict(e) for e in new] == ([asdict(first)] if first else []), job

        # stages_fulfill.py: the job's operating cost, refunds excluded.
        cost = sum(
            e.amount_cents
            for e in t.entries
            if e.kind == "expense" and e.job_id == job and e.vendor != REFUND_VENDOR
        )
        assert t.expense_aggregate(job_id=job, exclude_vendor=REFUND_VENDOR) == cost, job

        # stages_fulfill.py ``_unpaid``: one vendor's charges on the job.
        for vendor in VENDORS[1:]:
            charges = [
                e
                for e in t.entries
                if e.kind == "expense" and e.job_id == job and e.vendor == vendor
            ]
            booked = sum(e.amount_cents for e in charges)
            expected = booked if any(e.id.startswith("rs_") for e in charges) else 500
            want = (booked, expected, max(0, expected - booked))
            assert _FulfillStagesMixin._unpaid(stage, job, vendor, 500) == want, (job, vendor)


def test_a_job_and_its_retry_never_load_the_whole_ledger(tmp_path, monkeypatch):
    monkeypatch.setenv("SOLVENT_HOME", str(tmp_path))
    monkeypatch.setenv("SOLVENT_DELIVERY_SECRET", "x" * 32)
    monkeypatch.delenv("STRIPE_API_KEY", raising=False)
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    monkeypatch.setattr("solvent.delivery.OUTBOX_DIR", tmp_path / "outbox")
    t = _ledger(tmp_path, 3)
    runner = StageRunner(
        treasury=t,
        guard=Guardrails(t, SpendPolicy()),
        stripe=StripeClient(),
        pricing=PricingPolicy(),
        render_dashboard=False,
    )

    def no_scan(self):
        raise AssertionError("a job stage scanned the whole ledger")

    monkeypatch.setattr(Treasury, "entries", property(no_scan))
    job = {
        "id": "JOB-NOSCAN",
        "topic": "Grid battery storage economics",
        "budget_cents": 5_000,
        "customer_email": "buyer@example.com",
        "est_tokens": 500,
        "market_data_calls": 1,
        "web_search_calls": 1,
    }
    assert runner.run_job(job)["status"] == "completed"
    paid = t.entries_for_job(job["id"], kind="revenue")
    assert len(paid) == 1

    # A paid job resumed mid-fulfilment, or retried after a failed one, takes
    # its payment from its revenue entry (stages.py, both branches).
    handed: list[dict] = []
    fulfil = runner._stage_fulfill_and_book

    def spy(job_, quote_, paid_):
        handed.append(dict(paid_))
        return fulfil(job_, quote_, paid_)

    monkeypatch.setattr(runner, "_stage_fulfill_and_book", spy)
    for status in ("in_progress", "failed"):
        t.upsert_job(job["id"], status, current_stage="fulfill")
        if status == "failed":
            runner.retry_job(job["id"])
        else:
            runner.advance_job(job["id"])
    want = {"stripe_ref": paid[0].stripe_ref, "amount_cents": paid[0].amount_cents}
    assert handed == [want, want]
    assert t.entries_for_job(job["id"], kind="revenue") == paid
