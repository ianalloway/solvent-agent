"""``solvent finance`` from SQL must equal the report built from every ledger row.

``finance.main`` loaded the whole ledger through ``Treasury.entries`` and built
the report in Python. It now calls ``treasury_report``, which reads SQL
aggregates. ``build_report(t.entries)`` stays the definition; these tests
compare the two on random ledgers built to hit the edges: missing and empty
vendors and job ids, a vendor literally named "unattributed", equal vendor
totals, an unknown kind, ties on ``ts``, entries on exact UTC midnights, more
entries than sparkline points, and empty ledgers.
"""

from __future__ import annotations

import random
import sqlite3
import time
import uuid

import pytest

from solvent import finance
from solvent.finance import build_report, treasury_report
from solvent.treasury import REFUND_VENDOR, Treasury

VENDORS = [None, "", "unattributed", "nvidia-nemotron", "web-search-api", REFUND_VENDOR]
JOBS = [None, "", "J1", "J2", "J3", "J4"]
KINDS = ["revenue", "expense", "expense", "capital", "adjustment"]


def _ledger(tmp_path, seed: int) -> Treasury:
    rng = random.Random(seed)
    t = Treasury(tmp_path / f"f{seed}.db")
    if rng.random() < 0.8:
        t.seed(rng.randint(1, 200_000))
    now = time.time()
    midnight = (now // 86_400) * 86_400
    shared = [now - 10, now - 3_600, now - 5 * 86_400, midnight, midnight - 7 * 86_400]
    size = rng.choice([0, 1, 2, 39, 40, 41, rng.randint(3, 150), rng.randint(500, 1_500)])
    rows = [
        (
            uuid.uuid4().hex[: rng.choice([4, 12])],
            rng.choice(KINDS),
            rng.choice([100, 250, rng.randint(1, 5_000)]),  # repeats make equal totals
            "m",
            rng.choice(JOBS),
            rng.choice(VENDORS),
            rng.choice(shared) if rng.random() < 0.4 else now - rng.uniform(0, 90 * 86_400),
        )
        for _ in range(size)
    ]
    with sqlite3.connect(t.path) as conn:
        conn.executemany(
            "INSERT OR IGNORE INTO ledger (id, kind, amount_cents, memo, job_id, vendor, ts) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
    return t


@pytest.mark.parametrize("seed", range(80))
def test_report_from_sql_equals_the_scan(tmp_path, seed):
    t = _ledger(tmp_path, seed)
    entries = t.entries
    for period in ("day", "week", "month"):
        for reserve, horizon in ((0, 30), (50_000, 1), (10**9, 90)):
            kwargs = dict(reserve_cents=reserve, period=period, horizon_days=horizon)
            got = treasury_report(t, **kwargs)
            want = build_report(entries, **kwargs)
            assert got == want
            # dict equality ignores order; the vendor table and periods are shown in order
            assert list(got["income_statement"]["expense_by_vendor"].items()) == list(
                want["income_statement"]["expense_by_vendor"].items()
            )


@pytest.mark.parametrize("seed", range(80))
def test_balance_samples_equal_the_series(tmp_path, seed):
    t = _ledger(tmp_path, seed)
    entries = t.entries
    for buckets in (1, 2, 7, 40, 1_000):
        assert t.balance_samples(buckets) == finance.balance_series(entries, buckets)


def test_ties_keep_ledger_order(tmp_path):
    """Same instant: vendors with equal totals and the running balance go by id."""
    t = Treasury(tmp_path / "ties.db")
    ts = 1_700_000_000.0
    with sqlite3.connect(t.path) as conn:
        conn.executemany(
            "INSERT INTO ledger (id, kind, amount_cents, memo, job_id, vendor, ts) "
            "VALUES (?, ?, ?, 'm', NULL, ?, ?)",
            [
                ("le_b", "expense", 300, "AA", ts),
                ("le_a", "expense", 300, "ZZ", ts),
                ("le_c", "capital", 1_000, None, ts),
                ("le_d", "expense", 300, "MM", ts),
            ],
        )
    vendors = list(treasury_report(t)["income_statement"]["expense_by_vendor"])
    assert vendors == ["ZZ", "AA", "MM"]
    assert vendors == list(build_report(t.entries)["income_statement"]["expense_by_vendor"])
    assert t.balance_samples(40) == [-300, -600, 400, 100]


def test_report_reads_no_rows(tmp_path, monkeypatch):
    t = _ledger(tmp_path, 3)

    def _no_scan(self):
        raise AssertionError("treasury_report loaded the whole ledger")

    monkeypatch.setattr(Treasury, "entries", property(_no_scan))
    treasury_report(t, period="week")


def test_unknown_period_is_refused(tmp_path):
    with pytest.raises(ValueError):
        treasury_report(Treasury(tmp_path / "p.db"), period="year")
