"""The health sweep's ledger reads, in SQL, must equal the full-ledger scans they replace.

``check_cash`` (runway), ``check_stuck_jobs`` (turnaround) and
``check_spend_headroom`` (capacity) each loaded every ledger row through
``Treasury.entries``: ~400ms apiece at 100k entries, 1.15s a sweep. They now
read SQL aggregates. The scans, kept here verbatim, define the semantics; these
tests compare the two on random ledgers built to hit the edges: missing and
empty job ids and vendors, refunds, an unknown kind, every kind, ties on ``ts``
(between jobs and within one), and ledgers with no operating entries at all.
"""

from __future__ import annotations

import random
import sqlite3
import time
import uuid
from collections import defaultdict

import pytest

from solvent import alerts, capacity
from solvent.finance import runway, treasury_runway
from solvent.treasury import REFUND_VENDOR, Treasury
from solvent.turnaround import measure

VENDORS = [None, "", "nvidia-nemotron", "web-search-api", "pdf-render-saas", REFUND_VENDOR]
JOBS = [None, "", "J1", "J2", "J3", "J4"]
KINDS = ["revenue", "expense", "expense", "capital", "adjustment"]


def _ledger(tmp_path, seed: int) -> Treasury:
    rng = random.Random(seed)
    t = Treasury(tmp_path / f"l{seed}.db")
    if rng.random() < 0.8:
        t.seed(rng.randint(1, 200_000))
    now = time.time()
    shared = [now - 10, now - 3_600, now - 5 * 86_400]  # ties between and within jobs
    rows = [
        (
            uuid.uuid4().hex[: rng.choice([4, 12])],
            rng.choice(KINDS),
            rng.randint(1, 5_000),
            "m",
            rng.choice(JOBS),
            rng.choice(VENDORS),
            rng.choice(shared) if rng.random() < 0.4 else now - rng.uniform(0, 30 * 86_400),
        )
        for _ in range(rng.choice([0, 1, 2, rng.randint(3, 150)]))
    ]
    with sqlite3.connect(t.path) as conn:
        conn.executemany(
            "INSERT OR IGNORE INTO ledger (id, kind, amount_cents, memo, job_id, vendor, ts) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        for job in JOBS[2:]:
            if rng.random() < 0.8:  # most delivered after payment, some before
                conn.execute(
                    "INSERT INTO events (id, ts, job_id, stage, payload_json) "
                    "VALUES (?, ?, ?, 'delivered', '{}')",
                    (uuid.uuid4().hex, now - rng.choice([0, 60, rng.uniform(0, 20 * 86_400)]), job),
                )
    return t


def _scan_paid_at(t: Treasury) -> list[tuple[str, float]]:
    """turnaround.measure's original loop."""
    paid_at: dict[str, float] = {}
    for entry in t.entries:
        if entry.kind == "revenue" and entry.job_id:
            paid_at[entry.job_id] = min(paid_at.get(entry.job_id, entry.ts), entry.ts)
    return list(paid_at.items())


def _scan_unit_costs(t: Treasury) -> dict | None:
    """capacity.unit_costs's original loop, the realized branch."""
    by_job: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for entry in t.entries:
        if entry.kind != "expense" or not entry.job_id or entry.vendor == REFUND_VENDOR:
            continue
        if entry.vendor:
            by_job[entry.job_id][entry.vendor] += entry.amount_cents
    if not by_job:
        return None
    vendors: dict[str, float] = defaultdict(float)
    for spends in by_job.values():
        for vendor, cents in spends.items():
            vendors[vendor] += cents
    jobs = len(by_job)
    per_vendor = {vendor: total / jobs for vendor, total in vendors.items()}
    return {
        "source": "realized",
        "sample_jobs": jobs,
        "cost_per_job_cents": round(sum(per_vendor.values())),
        "per_vendor_cents": {v: round(c) for v, c in per_vendor.items()},
        "payments_per_job": round(sum(len(s) for s in by_job.values()) / jobs, 2),
    }


@pytest.mark.parametrize("seed", range(60))
def test_runway_from_sql_equals_the_scan(tmp_path, seed):
    t = _ledger(tmp_path, seed)
    for reserve in (0, 1, 50_000, 10**9):
        assert treasury_runway(t, reserve_cents=reserve) == runway(t.entries, reserve_cents=reserve)


@pytest.mark.parametrize("seed", range(60))
def test_first_payments_and_turnaround_equal_the_scan(tmp_path, seed):
    t = _ledger(tmp_path, seed)
    assert t.first_payment_times() == _scan_paid_at(t)  # same jobs, times and order

    delivered = t.latest_stage_times("delivered")
    rows = []
    for job_id, start in _scan_paid_at(t):
        end = delivered.get(job_id)
        if end is not None and end >= start:
            rows.append(
                {
                    "job_id": job_id,
                    "paid_at": start,
                    "delivered_at": end,
                    "seconds": round(end - start, 2),
                }
            )
    rows.sort(key=lambda row: row["paid_at"])
    assert measure(t) == rows


@pytest.mark.parametrize("seed", range(60))
def test_unit_costs_equal_the_scan(tmp_path, seed):
    t = _ledger(tmp_path, seed)
    want = _scan_unit_costs(t)
    got = capacity.unit_costs(t)
    if want is None:
        assert got["source"] == "estimated"
    else:
        assert got == want


def test_the_sweep_no_longer_loads_the_whole_ledger(tmp_path, monkeypatch):
    t = _ledger(tmp_path, 7)

    def no_scan(self):
        raise AssertionError("the health sweep scanned the whole ledger")

    monkeypatch.setattr(Treasury, "entries", property(no_scan))
    for alert in alerts.run_checks(t):
        assert "check failed" not in alert.message, alert


def test_jobs_first_paid_at_the_same_instant_keep_ledger_order(tmp_path):
    # Ledger order is (ts, id): job ZZ's payment row sorts first by id, although
    # its job id sorts last. The scan listed ZZ first; so must SQL.
    t = Treasury(tmp_path / "tie.db")
    with sqlite3.connect(t.path) as conn:
        conn.executemany(
            "INSERT INTO ledger (id, kind, amount_cents, memo, job_id, ts) "
            "VALUES (?, 'revenue', 100, 'm', ?, 1000.0)",
            [("le_b", "AA"), ("le_a", "ZZ"), ("le_c", "MM")],
        )
    assert (
        t.first_payment_times()
        == _scan_paid_at(t)
        == [
            ("ZZ", 1000.0),
            ("AA", 1000.0),
            ("MM", 1000.0),
        ]
    )
