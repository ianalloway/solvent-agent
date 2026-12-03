"""The spend guard's counters, in SQL, must equal the original full-ledger scan.

On a real Treasury the 24h totals, the hourly count and a job's total come from
SQL aggregates (a scan cost ~2s per spend check at 100k entries). Ledger-only
stand-ins keep the scan, which defines the semantics. These tests compare the
two on random ledgers built to hit the edges: NULL vendors and job ids, refunds,
entries either side of each window, and pending reservations.
"""

from __future__ import annotations

import random
import sqlite3
import time
import uuid

import pytest

from solvent.guardrails import Guardrails, SpendPolicy
from solvent.treasury import REFUND_VENDOR, Treasury

VENDORS = [None, "nvidia-nemotron", "web-search-api", REFUND_VENDOR, "pdf-render-saas"]
JOBS = [None, "J1", "J2", "J3"]


class _ScanOnly:
    """The same ledger seen through ``entries`` only, as the simulator sees it."""

    def __init__(self, t: Treasury):
        self._t = t

    @property
    def entries(self):
        return self._t.entries

    def reserved_spends(self):
        return self._t.reserved_spends()

    def balance_cents(self):
        return self._t.balance_cents()

    def get_job(self, job_id):
        return self._t.get_job(job_id)


def _ledger(tmp_path, seed: int) -> Treasury:
    rng = random.Random(seed)
    t = Treasury(tmp_path / f"l{seed}.db")
    t.seed(1_000_000)
    now = time.time()
    edges = [now - 30, now - 3_599, now - 3_601, now - 86_399, now - 86_401, now - 10 * 86_400]
    rows = [
        (
            uuid.uuid4().hex,
            rng.choice(["expense", "expense", "expense", "revenue"]),
            rng.randint(1, 900),
            "m",
            rng.choice(JOBS),
            rng.choice(VENDORS),
            rng.choice(edges) if rng.random() < 0.5 else now - rng.uniform(0, 2 * 86_400),
        )
        for _ in range(rng.randint(0, 120))
    ]
    with sqlite3.connect(t.path) as conn:
        conn.executemany(
            "INSERT INTO ledger (id, kind, amount_cents, memo, job_id, vendor, ts) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
    for _ in range(rng.randint(0, 4)):
        vendor = rng.choice([v for v in VENDORS if v is not None])
        t.reserve_spend(rng.randint(1, 300), vendor, "r", rng.choice(JOBS))
    return t


@pytest.mark.parametrize("seed", range(40))
def test_sql_counters_equal_the_scan(tmp_path, seed):
    t = _ledger(tmp_path, seed)
    sql, scan = Guardrails(t, SpendPolicy()), Guardrails(_ScanOnly(t), SpendPolicy())
    assert sql._sql_ledger() and not scan._sql_ledger()

    assert sql._spent_last_24h() == scan._spent_last_24h()
    for vendor in VENDORS[1:]:
        assert sql._spent_last_24h(vendor) == scan._spent_last_24h(vendor), vendor
    assert sql._txns_last_hour() == scan._txns_last_hour()
    for job in JOBS:
        assert sql._job_spent(job) == scan._job_spent(job), job
    for job in JOBS:
        for vendor in VENDORS[1:4]:
            a = sql.evaluate(25, vendor, job_id=job).as_dict()
            b = scan.evaluate(25, vendor, job_id=job).as_dict()
            assert a == b, (job, vendor)


def test_a_spend_check_no_longer_loads_the_whole_ledger(tmp_path, monkeypatch):
    t = _ledger(tmp_path, 1)
    guard = Guardrails(t, SpendPolicy())

    def no_scan(self):
        raise AssertionError("spend check scanned the whole ledger")

    monkeypatch.setattr(Treasury, "entries", property(no_scan))
    guard.evaluate(25, "nvidia-nemotron", job_id="J1")
    guard.check_spend(25, "nvidia-nemotron", job_id="J1")
