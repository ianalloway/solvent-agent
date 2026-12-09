"""The running ledger totals must equal summing the ledger, however it was written.

``balance_cents`` and the per-kind totals read ``ledger_totals``, which SQLite
triggers keep in step with the ledger, instead of summing every row (~9ms a call
at 100k entries, ~10 calls a job). The sum over ``entries`` defines the
semantics; these tests compare the two after random writes through ``record``
and straight through sqlite3 (inserts, deletes, updates of kind and amount, an
unknown kind), after ``reset``, on a database from before the totals existed,
and with several processes writing at once.
"""

from __future__ import annotations

import multiprocessing
import random
import sqlite3
import uuid

import pytest

from solvent.treasury import Treasury

KINDS = ["revenue", "expense", "capital"]


def _scan(t: Treasury) -> dict:
    entries = t.entries
    by_kind = {k: sum(e.amount_cents for e in entries if e.kind == k) for k in KINDS}
    balance = sum(
        e.amount_cents if e.kind in ("revenue", "capital") else -e.amount_cents for e in entries
    )
    return {"balance": balance, **by_kind}


def _totals(t: Treasury) -> dict:
    return {
        "balance": t.balance_cents(),
        "revenue": t.revenue_cents(),
        "expense": t.expense_cents(),
        "capital": t.capital_cents(),
    }


def _churn(t: Treasury, rng: random.Random, steps: int) -> None:
    for _ in range(steps):
        op = rng.random()
        if op < 0.35:
            t.record(rng.choice(KINDS), rng.randint(1, 900), "m", job_id=rng.choice([None, "J1"]))
            continue
        with sqlite3.connect(t.path) as conn:
            ids = [r[0] for r in conn.execute("SELECT id FROM ledger")]
            if op < 0.6 or not ids:
                kind = rng.choice([*KINDS, "adjustment"])  # unknown kinds count as outflow
                conn.execute(
                    "INSERT INTO ledger (id, kind, amount_cents, memo, ts) VALUES (?, ?, ?, 'm', 0)",
                    (uuid.uuid4().hex, kind, rng.randint(1, 900)),
                )
            elif op < 0.75:
                conn.execute("DELETE FROM ledger WHERE id = ?", (rng.choice(ids),))
            elif op < 0.9:
                conn.execute(
                    "UPDATE ledger SET amount_cents = ? WHERE id = ?",
                    (rng.randint(1, 900), rng.choice(ids)),
                )
            else:
                conn.execute(
                    "UPDATE ledger SET kind = ? WHERE id = ?",
                    (rng.choice(KINDS), rng.choice(ids)),
                )


@pytest.mark.parametrize("seed", range(30))
def test_running_totals_equal_the_scan(tmp_path, seed):
    rng = random.Random(seed)
    t = Treasury(tmp_path / "t.db")
    assert _totals(t) == _scan(t) == {"balance": 0, "revenue": 0, "expense": 0, "capital": 0}
    t.seed(rng.randint(0, 100_000))
    _churn(t, rng, rng.randint(0, 80))
    assert _totals(t) == _scan(t)
    # Writes from a second Treasury on the same file land in the same totals.
    _churn(Treasury(tmp_path / "t.db"), rng, 20)
    assert _totals(t) == _scan(t)
    t.reset()
    assert _totals(t) == _scan(t)
    _churn(t, rng, 20)
    assert _totals(t) == _scan(t)


def _pre_totals_database(path) -> None:
    """A ledger as an older version left it: no totals table, no triggers."""
    Treasury(path)
    with sqlite3.connect(path) as conn:
        for name in Treasury._LEDGER_TOTALS_TRIGGERS:
            conn.execute(f"DROP TRIGGER {name}")
        conn.execute("DROP TABLE ledger_totals")
        conn.executemany(
            "INSERT INTO ledger (id, kind, amount_cents, memo, ts) VALUES (?, ?, ?, 'm', 0)",
            [(f"le_{i}", KINDS[i % 3], 10 + i) for i in range(300)],
        )


def test_an_upgraded_database_builds_its_totals_from_the_ledger(tmp_path):
    path = tmp_path / "old.db"
    _pre_totals_database(path)
    t = Treasury(path)
    assert _totals(t) == _scan(t)
    assert t.balance_cents() == sum(10 + i if i % 3 != 1 else -(10 + i) for i in range(300))


def test_a_partly_installed_database_is_rebuilt(tmp_path):
    path = tmp_path / "t.db"
    t = Treasury(path)
    t.seed(5_000)
    with sqlite3.connect(path) as conn:
        conn.execute("DROP TRIGGER ledger_totals_ad")
        conn.execute("DELETE FROM ledger")  # not seen by the totals
    t = Treasury(path)
    assert _totals(t) == _scan(t) == {"balance": 0, "revenue": 0, "expense": 0, "capital": 0}


def test_an_installed_database_is_not_rescanned(tmp_path):
    path = tmp_path / "t.db"
    Treasury(path).seed(5_000)
    with sqlite3.connect(path) as conn:  # would be undone by a rebuild
        conn.execute("UPDATE ledger_totals SET total_cents = 7 WHERE kind = 'capital'")
    assert Treasury(path).capital_cents() == 7


def _writer(path: str, seed: int) -> None:
    rng = random.Random(seed)
    t = Treasury(path)
    for _ in range(40):
        t.record(rng.choice(KINDS), rng.randint(1, 900), "m")


def test_concurrent_writers_and_first_opens_keep_the_totals_exact(tmp_path):
    path = tmp_path / "shared.db"
    _pre_totals_database(path)  # every process races to install the totals
    ctx = multiprocessing.get_context("spawn")
    procs = [ctx.Process(target=_writer, args=(str(path), s)) for s in range(4)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(60)
        assert p.exitcode == 0
    t = Treasury(path)
    assert len(t.entries) == 300 + 4 * 40
    assert _totals(t) == _scan(t)
