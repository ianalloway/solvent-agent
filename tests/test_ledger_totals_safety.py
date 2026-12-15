"""The running balance totals (#192) survive everything that rewrites the ledger.

``ledger_totals`` is kept by triggers. These cases end with the totals equal to a
fresh ``SUM`` over the ledger: a reset, a backup and restore, several processes
upgrading an old database while writes land, and a repair when they ever drift.
"""

from __future__ import annotations

import multiprocessing as mp
import sqlite3
import sys
import time
import uuid
from pathlib import Path

import pytest

from solvent import backup, doctor, reconcile
from solvent.treasury import Treasury

from .test_backup import home  # noqa: F401

TRIGGERS = ("ledger_totals_ai", "ledger_totals_ad", "ledger_totals_au")


def _old_database(path: Path, rows: int) -> None:
    """A database as written before #192: ledger rows, no totals table or triggers."""
    t = Treasury(path)
    t.seed(10_000)
    with sqlite3.connect(path) as conn:
        for name in TRIGGERS:
            conn.execute(f"DROP TRIGGER {name}")
        conn.execute("DROP TABLE ledger_totals")
        conn.executemany(
            "INSERT INTO ledger (id, kind, amount_cents, memo, ts) VALUES (?, 'expense', ?, 'old', ?)",
            [(uuid.uuid4().hex, i % 97 + 1, time.time()) for i in range(rows)],
        )


def test_reset_leaves_totals_at_zero(tmp_path):
    t = Treasury(tmp_path / "t.db")
    t.seed(5_000)
    t.spend(700, "x", vendor="nvidia-nemotron")
    t.reset()
    assert t.balance_cents() == 0
    assert t.ledger_totals_drift() == {}


def test_a_restored_backup_keeps_its_totals_and_triggers(home, tmp_path):  # noqa: F811
    from solvent import treasury as treasury_mod

    t = Treasury()
    t.spend(1_234, "vendor bill", vendor="nvidia-nemotron")
    balance = t.balance_cents()
    archive = backup.create(tmp_path / "archives")["path"]
    into = tmp_path / "restored"
    backup.restore(Path(archive), into)

    restored = Treasury(into / "data" / "solvent.db")
    assert restored.balance_cents() == balance
    assert restored.ledger_totals_drift() == {}
    restored.earn(500, "after restore", job_id="J-after")  # the triggers came along
    assert restored.balance_cents() == balance + 500
    assert restored.ledger_totals_drift() == {}
    assert Path(treasury_mod.DB_PATH) != restored.path


def test_drift_is_reported_by_doctor_and_repaired_by_reconcile(tmp_path, monkeypatch, capsys):
    from solvent import treasury as treasury_mod

    monkeypatch.setenv("SOLVENT_HOME", str(tmp_path))
    monkeypatch.setattr(treasury_mod, "DB_PATH", tmp_path / "t.db")
    t = Treasury()
    t.seed(5_000)
    with sqlite3.connect(t.path) as conn:  # e.g. a hand edit that bypassed the triggers
        conn.execute(
            "UPDATE ledger_totals SET total_cents = total_cents + 99 WHERE kind = 'capital'"
        )
    assert t.ledger_totals_drift() == {"capital": (5_099, 5_000)}

    check = next(c for c in doctor.run_checks() if c["name"] == "ledger_totals")
    assert not check["ok"] and "solvent reconcile --rebuild-totals" in check["detail"]

    monkeypatch.setattr(sys, "argv", ["solvent reconcile", "--rebuild-totals"])
    reconcile.main()
    assert "capital 5099 -> 5000" in capsys.readouterr().out
    assert t.ledger_totals_drift() == {} and t.balance_cents() == 5_000
    assert next(c for c in doctor.run_checks() if c["name"] == "ledger_totals")["ok"]


def _open(path: str, start) -> None:
    start.wait()
    Treasury(Path(path)).balance_cents()


def _write(path: str, start, n: int) -> None:
    start.wait()
    for _ in range(n):
        for _attempt in range(100):
            try:
                with sqlite3.connect(path, timeout=30) as conn:
                    conn.execute(
                        "INSERT INTO ledger (id, kind, amount_cents, memo, ts) "
                        "VALUES (?, 'revenue', 7, 'w', ?)",
                        (uuid.uuid4().hex, time.time()),
                    )
                break
            except sqlite3.OperationalError:
                time.sleep(0.01)


@pytest.mark.skipif(sys.platform == "win32", reason="fork-based process start")
def test_processes_upgrading_an_old_database_at_once_agree_with_the_ledger(tmp_path):
    # Splitting the build's scan and trigger creation into two transactions
    # makes this fail (writes between them go uncounted).
    path = tmp_path / "old.db"
    _old_database(path, rows=5_000)
    ctx = mp.get_context("fork")
    start = ctx.Barrier(6)
    procs = [ctx.Process(target=_open, args=(str(path), start)) for _ in range(4)]
    procs += [ctx.Process(target=_write, args=(str(path), start, 100)) for _ in range(2)]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join(120)
    assert [proc.exitcode for proc in procs] == [0] * len(procs)
    t = Treasury(path)
    assert t.ledger_totals_drift() == {}
    with sqlite3.connect(path) as conn:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    assert set(TRIGGERS) <= names


def test_the_drift_check_never_false_alarms_while_the_ledger_is_written(tmp_path):
    # `solvent alerts` raises a critical (pushed to the phone) on drift. Reading
    # the two sums in separate statements let a write land between them; with a
    # writer that does not take the treasury lock, ~25% of checks saw "drift".
    import threading

    t = Treasury(tmp_path / "busy.db")
    t.seed(1_000)
    stop = threading.Event()

    def writer():
        conn = sqlite3.connect(t.path, timeout=30, isolation_level=None)
        for _ in range(1_500):
            if stop.is_set():
                break
            conn.execute(
                "INSERT INTO ledger (id, kind, amount_cents, memo, ts) VALUES (?, 'revenue', 3, 'w', ?)",
                (uuid.uuid4().hex, time.time()),
            )
            time.sleep(0.0005)
        conn.close()

    thread = threading.Thread(target=writer)
    thread.start()
    checks = alarms = 0
    try:
        while thread.is_alive() and checks < 150:
            alarms += bool(t.ledger_totals_drift())
            checks += 1
    finally:
        stop.set()
        thread.join()
    assert checks > 20 and alarms == 0
