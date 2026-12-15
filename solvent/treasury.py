"""
treasury.py — SOLVENT's balance sheet.

Every dollar the agent earns or spends is written here as a ledger entry.
The treasury is the agent's economic memory: it is what lets SOLVENT know
whether it is solvent, what each job actually cost, and whether the business
as a whole is profitable.

Storage is a SQLite database so it is thread-safe, concurrent, and survives restarts.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

from . import _filelock
from .paths import db_path as _db_path, private_file
from .treasury_records import METRIC_COLUMNS, _RecordsMixin  # noqa: F401 — re-exported
from .treasury_schema import _SchemaMixin
from .treasury_sessions import _SessionsMixin

DB_PATH = _db_path()

#: "No filter" for :meth:`Treasury.expense_aggregate` and :meth:`Treasury.entries_for_job`
#: (``None`` means no job id / no vendor).
_UNSET: Any = object()

EntryKind = Literal["revenue", "expense", "capital"]


#: Vendor tag for money returned to a customer. A refund is an outflow, but it
#: is not operating spend: the spend policy's budgets govern what the agent
#: pays its vendors, and a refund must not eat into that (see guardrails.py).
REFUND_VENDOR = "customer-refund"


@dataclass
class LedgerEntry:
    kind: EntryKind  # revenue (money in), expense (money out), capital (seed)
    amount_cents: int  # always positive; `kind` carries the sign
    memo: str  # human-readable description
    job_id: str | None = None
    vendor: str | None = None
    stripe_ref: str | None = None  # PaymentIntent / issuing card / refund id
    stripe_session_id: str | None = None  # Checkout Session (cs_...)
    stripe_link_id: str | None = None  # Payment Link (plink_...)
    payment_ref: str | None = None  # generic earn ref (pi_… or Nano block hash)
    ts: float = field(default_factory=time.time)
    id: str = field(default_factory=lambda: "le_" + uuid.uuid4().hex[:12])

    def signed_cents(self) -> int:
        return self.amount_cents if self.kind in ("revenue", "capital") else -self.amount_cents

    def resolved_payment_ref(self) -> str | None:
        """Prefer payment_ref; fall back to stripe_ref for pre-alias rows."""
        return self.payment_ref or self.stripe_ref


class Treasury(_SchemaMixin, _RecordsMixin, _SessionsMixin):
    _thread_local = threading.local()

    def __init__(self, path: Path | None = None):
        if path is None:
            self.path = DB_PATH
        else:
            self.path = Path(path)
            # Support transition from legacy JSON paths to DB paths transparently
            if self.path.suffix == ".json":
                self.path = self.path.with_suffix(".db")

        self.lock_path = self.path.with_suffix(".lock")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        private_file(self.path)
        self._init_db()
        self._restore_legacy_refund_intents()

    def _restore_legacy_refund_intents(self) -> None:
        """Quarantine pre-upgrade refund failures whose outcome was never booked.

        Older versions logged a timeout as refund_failed without saving intent.
        Treat those events conservatively too, rather than unlocking a retry on
        upgrade. No provider request is made and no successful refund is assumed.
        """
        with self.lock(), self._conn() as conn:
            rows = conn.execute(
                "SELECT DISTINCT l.job_id, l.stripe_ref, l.amount_cents FROM ledger l "
                "WHERE l.kind = 'revenue' AND l.stripe_ref LIKE 'pi_%' "
                "AND EXISTS (SELECT 1 FROM events e WHERE e.job_id = l.job_id "
                "AND e.stage = 'refund_failed') "
                "AND NOT EXISTS (SELECT 1 FROM ledger r WHERE r.job_id = l.job_id "
                "AND r.kind = 'expense' AND r.vendor = ?)",
                (REFUND_VENDOR,),
            ).fetchall()
            for row in rows:
                self.begin_refund(row["job_id"], row["stripe_ref"], row["amount_cents"])

    @contextmanager
    def _conn(self):
        """Open a connection to the SQLite database with a busy timeout for concurrency safety."""
        conn = sqlite3.connect(self.path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def lock(self):
        """Re-entrant file lock (across processes and threads) to guarantee absolute atomicity."""
        if not hasattr(self._thread_local, "lock_count"):
            self._thread_local.lock_count = 0
            self._thread_local.lock_file = None

        if self._thread_local.lock_count > 0:
            self._thread_local.lock_count += 1
            try:
                yield
            finally:
                self._thread_local.lock_count -= 1
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            f = open(self.lock_path, "w")
            try:
                _filelock.acquire(f, timeout=60.0)
                self._thread_local.lock_file = f
                self._thread_local.lock_count = 1
                yield
            finally:
                self._thread_local.lock_count -= 1
                if self._thread_local.lock_count == 0:
                    _filelock.release(f)
                    f.close()
                    self._thread_local.lock_file = None

    @contextmanager
    def fulfillment_lock(self, job_id: str):
        """Serialize fulfillment and cancellation without blocking other jobs.

        Cancellation waits for an already-running fulfillment attempt to finish,
        then rechecks its result. Once cancellation commits, no later fulfillment
        attempt may start. Never acquire this while holding the treasury lock.
        """
        digest = hashlib.sha256(job_id.encode()).hexdigest()
        path = self.path.with_name(self.path.name + "." + digest + ".fulfill.lock")
        with path.open("a") as handle:
            _filelock.acquire(handle, timeout=60.0)
            try:
                yield
            finally:
                _filelock.release(handle)

    # ---- persistence (legacy compatibility stubs) --------------------
    def _load(self) -> None:
        pass

    _ENTRY_COLUMNS = (
        "id, kind, amount_cents, memo, job_id, vendor, stripe_ref, "
        "stripe_session_id, stripe_link_id, payment_ref, ts"
    )

    @staticmethod
    def _entry(row: sqlite3.Row) -> LedgerEntry:
        return LedgerEntry(
            id=row["id"],
            kind=row["kind"],
            amount_cents=row["amount_cents"],
            memo=row["memo"],
            job_id=row["job_id"],
            vendor=row["vendor"],
            stripe_ref=row["stripe_ref"],
            stripe_session_id=row["stripe_session_id"],
            stripe_link_id=row["stripe_link_id"],
            payment_ref=row["payment_ref"] if "payment_ref" in row.keys() else None,
            ts=row["ts"],
        )

    def _load_locked(self) -> list[LedgerEntry]:
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT {self._ENTRY_COLUMNS} FROM ledger ORDER BY ts ASC, id ASC"
            ).fetchall()
            return [self._entry(row) for row in rows]

    def _save(self) -> None:
        pass

    @property
    def entries(self) -> list[LedgerEntry]:
        with self.lock():
            return self._load_locked()

    def entries_for_job(
        self, job_id: str | None, kind: EntryKind | None = None, vendor: Any = _UNSET
    ) -> list[LedgerEntry]:
        """One job's ledger entries, in ledger order, selected in SQL.

        The same rows, in the same order, as filtering :attr:`entries` with
        ``e.job_id == job_id`` (and ``e.kind == kind``, ``e.vendor == vendor``
        when given), without loading the whole ledger. As with ``==``,
        ``job_id=None`` / ``vendor=None`` select rows with no job id / vendor;
        ``kind=None`` and an omitted ``vendor`` do not filter.
        """
        clauses, params = ["job_id IS ?"], [job_id]
        if kind is not None:
            # Unary + keeps the planner on ledger_job: without ANALYZE stats it
            # would otherwise pick ledger_kind_ts and walk every row of a kind.
            clauses.append("+kind = ?")
            params.append(kind)
        if vendor is not _UNSET:
            clauses.append("vendor IS ?")
            params.append(vendor)
        with self.lock(), self._conn() as conn:
            rows = conn.execute(
                f"SELECT {self._ENTRY_COLUMNS} FROM ledger WHERE {' AND '.join(clauses)} "
                "ORDER BY ts ASC, id ASC",
                params,
            ).fetchall()
            return [self._entry(row) for row in rows]

    def reset(self) -> None:
        """Clear the ledger and jobs table."""
        with self.lock(), self._conn() as conn, conn:
            conn.execute("DELETE FROM ledger")
            conn.execute("DELETE FROM spend_reservations")
            conn.execute("DELETE FROM jobs")
            conn.execute("DELETE FROM job_stages")
            conn.execute("DELETE FROM job_metrics")
            conn.execute("DELETE FROM stripe_checkout")
            conn.execute("DELETE FROM nano_invoices")
            conn.execute("DELETE FROM events")
            conn.execute("DELETE FROM chat_messages")
            conn.execute("DELETE FROM chat_sessions")
            conn.execute("DELETE FROM telegram_pairing")

    # ---- writes ------------------------------------------------------
    def record(self, kind: EntryKind, amount_cents: int, memo: str, **kw) -> LedgerEntry:
        amount = int(amount_cents)
        if amount <= 0:
            raise ValueError(f"amount_cents must be positive, got {amount_cents!r}")
        with self.lock():
            # Thin alias: payment_ref is the generic earn/spend proof; keep
            # stripe_ref populated for older readers when only one is supplied.
            payment_ref = kw.get("payment_ref")
            stripe_ref = kw.get("stripe_ref")
            if payment_ref and not stripe_ref:
                kw["stripe_ref"] = payment_ref
            elif stripe_ref and not payment_ref:
                kw["payment_ref"] = stripe_ref
            entry = LedgerEntry(kind=kind, amount_cents=amount, memo=memo, **kw)
            with self._conn() as conn, conn:
                conn.execute(
                    """
                        INSERT INTO ledger (
                            id, kind, amount_cents, memo, job_id, vendor,
                            stripe_ref, stripe_session_id, stripe_link_id, payment_ref, ts
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        entry.id,
                        entry.kind,
                        entry.amount_cents,
                        entry.memo,
                        entry.job_id,
                        entry.vendor,
                        entry.stripe_ref,
                        entry.stripe_session_id,
                        entry.stripe_link_id,
                        entry.payment_ref,
                        entry.ts,
                    ),
                )
            return entry

    def seed(
        self, amount_cents: int, memo: str = "Initial operating capital"
    ) -> LedgerEntry | None:
        """Book starting capital. A zero seed is valid and books nothing."""
        if int(amount_cents) == 0:
            return None
        return self.record("capital", amount_cents, memo)

    def earn(self, amount_cents: int, memo: str, **kw) -> LedgerEntry:
        return self.record("revenue", amount_cents, memo, **kw)

    def spend(self, amount_cents: int, memo: str, **kw) -> LedgerEntry:
        return self.record("expense", amount_cents, memo, **kw)

    def reserved_spends(self) -> list[LedgerEntry]:
        """Unresolved liabilities count against every budget until reconciled.

        Do not age these out: a worker can die after the provider accepted a
        request but before recording its usage. Reclaiming that reservation
        automatically would authorize the same money twice.
        """
        with self.lock(), self._conn() as conn:
            return [
                LedgerEntry(kind="expense", **dict(row))
                for row in conn.execute(
                    "SELECT id, job_id, vendor, amount_cents, memo FROM spend_reservations"
                )
            ]

    def reserve_spend(self, amount: int, vendor: str, memo: str, job_id: str | None) -> str:
        """Insert a liability; callers must hold lock() across policy evaluation."""
        reservation_id = "rs_" + uuid.uuid4().hex
        with self.lock(), self._conn() as conn, conn:
            conn.execute(
                "INSERT INTO spend_reservations VALUES (?, ?, ?, ?, ?)",
                (reservation_id, job_id, vendor, amount, memo),
            )
        return reservation_id

    def settle_spend(self, reservation_id: str, actual: int) -> None:
        """Atomically replace a reservation with incurred cost, at most once."""
        with self.lock(), self._conn() as conn, conn:
            row = conn.execute(
                "SELECT * FROM spend_reservations WHERE id = ?", (reservation_id,)
            ).fetchone()
            if row is None:
                return
            if type(actual) is not int or not 0 <= actual <= row["amount_cents"]:
                raise ValueError("actual spend exceeds reservation")
            if actual:
                conn.execute(
                    "INSERT INTO ledger (id, kind, amount_cents, memo, job_id, vendor, ts) "
                    "VALUES (?, 'expense', ?, ?, ?, ?, ?)",
                    (
                        reservation_id,
                        actual,
                        row["memo"],
                        row["job_id"],
                        row["vendor"],
                        time.time(),
                    ),
                )
            conn.execute("DELETE FROM spend_reservations WHERE id = ?", (reservation_id,))

    # ---- reads -------------------------------------------------------
    def balance_cents(self) -> int:
        """Revenue and capital less everything else, from the running totals.

        Equal to summing the ledger (``ledger_totals`` is kept by triggers; see
        ``_ensure_ledger_totals``) without reading every row.
        """
        with self.lock(), self._conn() as conn:
            row = conn.execute("""
                    SELECT SUM(
                        CASE WHEN kind IN ('revenue', 'capital') THEN total_cents
                             ELSE -total_cents
                        END
                    ) as bal
                    FROM ledger_totals
                """).fetchone()
            return row["bal"] or 0

    def ledger_totals_drift(self) -> dict[str, tuple[int, int]]:
        """Kinds whose running total differs from the ledger: ``{kind: (running, actual)}``.

        Empty when ``ledger_totals`` agrees with ``SUM(amount_cents) GROUP BY kind``,
        which the triggers keep true. One full scan: a check for ``solvent doctor``,
        not a hot path.
        """
        with self.lock(), self._conn() as conn:
            # One read transaction: both sums come from the same snapshot, so a
            # write landing between them (from a writer that does not take this
            # lock) cannot show up as drift and raise a false critical alert.
            conn.execute("BEGIN")
            try:
                actual = {
                    r[0]: r[1]
                    for r in conn.execute(
                        "SELECT kind, SUM(amount_cents) FROM ledger GROUP BY kind"
                    )
                }
                running = {
                    r[0]: r[1] for r in conn.execute("SELECT kind, total_cents FROM ledger_totals")
                }
            finally:
                conn.execute("COMMIT")
        kinds = set(actual) | set(running)
        drift = {k: (running.get(k, 0) or 0, actual.get(k, 0) or 0) for k in kinds}
        return {k: v for k, v in drift.items() if v[0] != v[1]}

    def rebuild_ledger_totals(self) -> dict[str, tuple[int, int]]:
        """Recompute ``ledger_totals`` from the ledger; returns the drift it repaired.

        Runs in one IMMEDIATE transaction, so no write lands between the scan and
        the new totals.
        """
        before = self.ledger_totals_drift()
        with self.lock(), self._conn() as conn, conn:
            conn.execute("DELETE FROM ledger_totals")
            conn.execute(
                "INSERT INTO ledger_totals (kind, total_cents) "
                "SELECT kind, SUM(amount_cents) FROM ledger GROUP BY kind"
            )
        return before

    def operating_span(self) -> dict[str, Any]:
        """What runway needs from the ledger, without reading its rows.

        ``balance`` and ``net`` (revenue less expenses) come from the running
        totals; ``first``/``last`` are the earliest and latest revenue or
        expense timestamps, from the ``(kind, ts)`` index. ``first`` is None when
        the ledger has no revenue or expense at all. Equal to the same figures
        summed over :attr:`entries` (see ``tests/test_sweep_scans_sql.py``).
        """
        with self.lock(), self._conn() as conn:
            times = [
                conn.execute(
                    "SELECT MIN(ts), MAX(ts) FROM ledger WHERE kind = ?", (kind,)
                ).fetchone()
                for kind in ("revenue", "expense")
            ]
        firsts = [t[0] for t in times if t[0] is not None]
        lasts = [t[1] for t in times if t[1] is not None]
        return {
            "balance": self.balance_cents(),
            "net": self._kind_total("revenue") - self._kind_total("expense"),
            "first": min(firsts) if firsts else None,
            "last": max(lasts) if lasts else None,
        }

    def first_payment_times(self) -> list[tuple[str, float]]:
        """``(job_id, ts)`` of each job's earliest revenue entry, in ledger order.

        Jobs come in the order their first revenue entry appears in
        :attr:`entries` (``ts``, then ``id``), so a stable sort on the time keeps
        ties exactly as the scan did. Entries with no or an empty job id are
        skipped, as ``if entry.job_id`` skipped them.
        """
        with self.lock(), self._conn() as conn:
            rows = conn.execute(
                """
                WITH paid AS (
                    SELECT job_id, MIN(ts) AS ts FROM ledger
                    WHERE kind = 'revenue' AND job_id IS NOT NULL AND job_id != ''
                    GROUP BY job_id
                )
                SELECT paid.job_id, paid.ts, (
                    SELECT MIN(l.id) FROM ledger l
                    WHERE l.job_id = paid.job_id AND +l.kind = 'revenue' AND l.ts = paid.ts
                ) AS first_id
                FROM paid ORDER BY paid.ts, first_id
                """
            ).fetchall()
            return [(row[0], row[1]) for row in rows]

    def job_vendor_costs(self, exclude_vendor: str) -> dict[str, Any]:
        """Operating spend attributed to jobs, by vendor, for the capacity model.

        Counts expenses with a job id and a vendor (both non-empty) other than
        ``exclude_vendor``: per-vendor totals (vendors in order of first spend),
        the number of distinct jobs, and of distinct (job, vendor) pairs.
        """
        where = (
            "kind = 'expense' AND job_id IS NOT NULL AND job_id != '' "
            "AND vendor IS NOT NULL AND vendor != '' AND vendor != ?"
        )
        with self.lock(), self._conn() as conn:
            vendors = conn.execute(
                f"SELECT vendor, SUM(amount_cents) FROM ledger WHERE {where} "
                "GROUP BY vendor ORDER BY MIN(ts), vendor",
                (exclude_vendor,),
            ).fetchall()
            jobs, pairs = conn.execute(
                f"SELECT COUNT(DISTINCT job_id), COUNT(*) FROM "
                f"(SELECT job_id FROM ledger WHERE {where} GROUP BY job_id, vendor)",
                (exclude_vendor,),
            ).fetchone()
        return {
            "vendor_cents": {row[0]: row[1] for row in vendors},
            "jobs": jobs,
            "pairs": pairs,
        }

    # The calendar day (UTC) of a ledger row, as a day number since the epoch.
    _DAY = (
        "(CAST(ts / 86400.0 AS INTEGER)"
        " - (ts < 0 AND CAST(ts / 86400.0 AS INTEGER) != ts / 86400.0))"
    )

    def expense_by_vendor(self) -> list[tuple[str, int]]:
        """Expense totals by vendor, largest first, for the income statement.

        A missing or empty vendor is ``"unattributed"``. Equal totals keep the
        order of each vendor's first expense in :attr:`entries` (``ts``, then
        ``id``), as the stable sort over the scan did.
        """
        name = "COALESCE(NULLIF(vendor, ''), 'unattributed')"
        with self.lock(), self._conn() as conn:
            rows = conn.execute(
                f"""
                WITH v AS (
                    SELECT {name} AS name, SUM(amount_cents) AS total, MIN(ts) AS first_ts
                    FROM ledger WHERE kind = 'expense' GROUP BY name
                )
                SELECT v.name, v.total, (
                    SELECT MIN(id) FROM ledger
                    WHERE kind = 'expense' AND ts = v.first_ts AND {name} = v.name
                ) AS first_id
                FROM v ORDER BY v.total DESC, v.first_ts, first_id
                """
            ).fetchall()
        return [(row[0], row[1]) for row in rows]

    def paid_job_totals(self) -> tuple[int, int, int]:
        """``(jobs, revenue, expense)`` over jobs whose revenue is positive.

        Only revenue and expense rows with a non-empty job id count, as in
        ``finance.unit_economics``.
        """
        with self.lock(), self._conn() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*), COALESCE(SUM(rev), 0), COALESCE(SUM(exp), 0) FROM (
                    SELECT SUM(CASE WHEN kind = 'revenue' THEN amount_cents ELSE 0 END) AS rev,
                           SUM(CASE WHEN kind = 'expense' THEN amount_cents ELSE 0 END) AS exp
                    FROM ledger
                    WHERE kind IN ('revenue', 'expense') AND job_id IS NOT NULL AND job_id != ''
                    GROUP BY job_id
                ) WHERE rev > 0
                """
            ).fetchone()
        return (row[0], row[1], row[2])

    def daily_totals(self) -> list[tuple[int, int, int, int]]:
        """``(day, revenue, expense, other)`` per UTC day with entries, in order.

        ``day`` counts days since 1970-01-01; ``other`` sums every kind that is
        neither revenue nor expense (capital, and anything unknown).
        """
        with self.lock(), self._conn() as conn:
            rows = conn.execute(
                f"""
                SELECT {self._DAY} AS day,
                       SUM(CASE WHEN kind = 'revenue' THEN amount_cents ELSE 0 END),
                       SUM(CASE WHEN kind = 'expense' THEN amount_cents ELSE 0 END),
                       SUM(CASE WHEN kind NOT IN ('revenue', 'expense')
                                THEN amount_cents ELSE 0 END)
                FROM ledger GROUP BY day ORDER BY day
                """
            ).fetchall()
        return [(row[0], row[1], row[2], row[3]) for row in rows]

    def balance_samples(self, buckets: int) -> list[int]:
        """The running balance after each entry, down-sampled to ``buckets`` points.

        Entries run in ledger order (``ts``, then ``id``). With more entries
        than ``buckets``, point ``i`` is the balance after entry
        ``int(i * n / buckets)``, as in ``finance.balance_series``.
        """
        with self.lock(), self._conn() as conn:
            n = conn.execute("SELECT COUNT(*) FROM ledger").fetchone()[0]
            if n <= buckets:
                picks = list(range(n))
            else:
                step = n / buckets
                picks = [min(n - 1, int(i * step)) for i in range(buckets)]
            if not picks:
                return []
            wanted = sorted({p + 1 for p in picks})
            rows = conn.execute(
                f"""
                SELECT rn, running FROM (
                    SELECT ROW_NUMBER() OVER w AS rn,
                           SUM(CASE WHEN kind IN ('revenue', 'capital') THEN amount_cents
                                    ELSE -amount_cents END) OVER w AS running
                    FROM ledger WINDOW w AS (ORDER BY ts, id ROWS UNBOUNDED PRECEDING)
                ) WHERE rn IN ({", ".join("?" * len(wanted))})
                """,
                wanted,
            ).fetchall()
        at = {row[0]: row[1] for row in rows}
        return [at[p + 1] for p in picks]

    def _kind_total(self, kind: str) -> int:
        with self.lock(), self._conn() as conn:
            row = conn.execute(
                "SELECT total_cents FROM ledger_totals WHERE kind = ?", (kind,)
            ).fetchone()
            return (row["total_cents"] if row else 0) or 0

    def expense_aggregate(
        self,
        *,
        since: float | None = None,
        vendor: str | None = None,
        exclude_vendor: str | None = None,
        job_id: Any = _UNSET,
        count: bool = False,
    ) -> int:
        """Sum (or count) ledger expenses matching every given filter, in SQL.

        ``vendor``/``exclude_vendor`` compare like Python ``==``/``!=``: an
        expense with no vendor is never ``vendor``, and is not the excluded one.
        ``job_id=None`` selects expenses with no job id. Reservations are not
        included; the spend guard adds them.
        """
        clauses, params = ["kind = 'expense'"], []
        if since is not None:
            clauses.append("ts >= ?")
            params.append(since)
        if vendor is not None:
            clauses.append("vendor = ?")
            params.append(vendor)
        if exclude_vendor is not None:
            clauses.append("(vendor IS NULL OR vendor != ?)")
            params.append(exclude_vendor)
        if job_id is not _UNSET:
            clauses.append("job_id IS ?")
            params.append(job_id)
        agg = "COUNT(*)" if count else "COALESCE(SUM(amount_cents), 0)"
        with self.lock(), self._conn() as conn:
            row = conn.execute(
                f"SELECT {agg} FROM ledger WHERE {' AND '.join(clauses)}", params
            ).fetchone()
            return int(row[0])

    def revenue_cents(self) -> int:
        return self._kind_total("revenue")

    def expense_cents(self) -> int:
        return self._kind_total("expense")

    def capital_cents(self) -> int:
        return self._kind_total("capital")

    def net_profit_cents(self) -> int:
        """Profit excludes seed capital — it is revenue minus operating spend."""
        return self.revenue_cents() - self.expense_cents()

    def margin_pct(self) -> float:
        rev = self.revenue_cents()
        return 0.0 if rev == 0 else round(100 * self.net_profit_cents() / rev, 1)

    def job_pnl_cents(self, job_id: str) -> int:
        with self.lock():
            with self._conn() as conn:
                rev = (
                    conn.execute(
                        "SELECT SUM(amount_cents) as s FROM ledger WHERE job_id = ? AND kind = 'revenue'",
                        (job_id,),
                    ).fetchone()["s"]
                    or 0
                )
                exp = (
                    conn.execute(
                        "SELECT SUM(amount_cents) as s FROM ledger WHERE job_id = ? AND kind = 'expense'",
                        (job_id,),
                    ).fetchone()["s"]
                    or 0
                )
                return rev - exp

    def snapshot(self) -> dict:
        with self.lock():
            entries = self._load_locked()
            balance = self.balance_cents()
            capital = self.capital_cents()
            revenue = self.revenue_cents()
            expense = self.expense_cents()
            net_profit = revenue - expense
            margin = 0.0 if revenue == 0 else round(100 * net_profit / revenue, 1)
            return {
                "balance_cents": balance,
                "pending_refunds": self.pending_refunds(),
                "available_balance_cents": balance
                - sum(e.amount_cents for e in self.reserved_spends()),
                "capital_cents": capital,
                "revenue_cents": revenue,
                "expense_cents": expense,
                "net_profit_cents": net_profit,
                "margin_pct": margin,
                "entries": [asdict(e) for e in entries],
            }

    # ---- job queue ----------------------------------------------------
    _JOB_COLS = (
        "topic",
        "budget_cents",
        "customer_email",
        "est_tokens",
        "market_data_calls",
        "web_search_calls",
        "error_reason",
        "checkout_session_id",
        "checkout_url",
        "deliverable_url",
        "current_stage",
        "quote_json",
        "locked_until",
        "job_payload_json",
        "retry_count",
        "job_owner_session_id",
        "public_intake",
        "not_before",
    )

    def upsert_job(self, job_id: str, status: str, **kwargs) -> None:
        """Upsert a job's status and other fields in the persistent job queue table."""
        with self.lock(), self._conn() as conn, conn:
            existing = conn.execute(
                "SELECT id, status FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
            ts = time.time()
            if existing:
                # Cancellation is terminal even for a stage that read an older
                # status before the operator cancelled. Use a new job to restart.
                if existing["status"] == "cancelled" and status != "cancelled":
                    return
                fields = ["status = ?", "updated_at = ?"]
                params = [status, ts]
                for col in self._JOB_COLS:
                    if col in kwargs:
                        val = kwargs[col]
                        if col == "job_payload_json" and isinstance(val, dict):
                            val = json.dumps(val)
                        fields.append(f"{col} = ?")
                        params.append(val)
                params.append(job_id)
                conn.execute(f"UPDATE jobs SET {', '.join(fields)} WHERE id = ?", params)
            else:
                self._insert_job_row(conn, job_id, status, ts, kwargs, verb="INSERT")

    def _insert_job_row(
        self,
        conn: sqlite3.Connection,
        job_id: str,
        status: str,
        ts: float,
        kwargs: dict,
        *,
        verb: str,
    ) -> int:
        cols = ["id", "status", "created_at", "updated_at"]
        vals = [job_id, status, ts, ts]
        for col in self._JOB_COLS:
            cols.append(col)
            val = kwargs.get(col, 0 if col == "public_intake" else None)
            if col == "job_payload_json" and isinstance(val, dict):
                val = json.dumps(val)
            vals.append(val)
        placeholders = ", ".join(["?"] * len(cols))
        cur = conn.execute(f"{verb} INTO jobs ({', '.join(cols)}) VALUES ({placeholders})", vals)
        return cur.rowcount

    def insert_job(self, job_id: str, status: str, **kwargs) -> bool:
        """Create a new job row atomically; return False if the id is already taken.

        Unlike `upsert_job` this never touches an existing record, so it is the
        only write a fresh submission may make before it owns the row.
        """
        with self.lock(), self._conn() as conn, conn:
            inserted = self._insert_job_row(
                conn, job_id, status, time.time(), kwargs, verb="INSERT OR IGNORE"
            )
            return inserted == 1

    def admit_public_job(self, job_id: str, *, now: float | None = None) -> str:
        """Atomically reserve database/checkout work before processing public intake."""
        ts = time.time() if now is None else now
        quotas = (
            ("minute", int(ts // 60), 12),
            ("day", int(ts // 86400), 120),
            ("lifetime", 0, 10_000),
        )
        with self.lock(), self._conn() as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT 1 FROM jobs WHERE id = ?", (job_id,)).fetchone():
                return "duplicate"
            counts = {}
            for name, window, limit in quotas:
                row = conn.execute(
                    "SELECT window, used FROM public_admission WHERE name = ?", (name,)
                ).fetchone()
                used = row["used"] if row and row["window"] >= window else 0
                if used >= limit:
                    return "limited"
                counts[name] = (max(window, row["window"]) if row else window, used + 1)
            self._insert_job_row(conn, job_id, "received", ts, {"public_intake": 1}, verb="INSERT")
            conn.executemany(
                "INSERT INTO public_admission (name, window, used) VALUES (?, ?, ?) "
                "ON CONFLICT(name) DO UPDATE SET window=excluded.window, used=excluded.used",
                [(name, *values) for name, values in counts.items()],
            )
            return "admitted"

    def recent_jobs_for_customer(self, email: str, cutoff: float) -> list[dict]:
        """Fetch only the customer's bounded screening window, using the intake index."""
        with self.lock(), self._conn() as conn:
            rows = conn.execute(
                "SELECT id, status, topic, created_at, updated_at FROM jobs "
                "WHERE lower(trim(customer_email)) = ? AND created_at >= ?",
                (email, cutoff),
            ).fetchall()
            return [dict(row) for row in rows]

    def get_job(self, job_id: str) -> dict | None:
        with self.lock(), self._conn() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            return dict(row) if row else None

    def list_jobs(self) -> list[dict]:
        with self.lock(), self._conn() as conn:
            rows = conn.execute("SELECT * FROM jobs ORDER BY created_at ASC").fetchall()
            return [dict(row) for row in rows]

    def list_jobs_for_session(self, session_id: str) -> list[dict]:
        with self.lock():
            with self._conn() as conn:
                rows = conn.execute(
                    "SELECT * FROM jobs WHERE job_owner_session_id = ? ORDER BY created_at ASC",
                    (session_id,),
                ).fetchall()
                return [dict(row) for row in rows]

    def page_jobs_for_session(
        self, session_id: str, *, limit: int, offset: int = 0
    ) -> tuple[list[dict], int]:
        """One page of a session's jobs, newest first, plus the session's total.

        ``limit``/``offset`` are applied in SQL; both must be non-negative ints.
        """
        if limit < 0 or offset < 0:
            raise ValueError("limit and offset must be non-negative")
        with self.lock(), self._conn() as conn:
            total = conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE job_owner_session_id = ?", (session_id,)
            ).fetchone()[0]
            rows = conn.execute(
                "SELECT * FROM jobs WHERE job_owner_session_id = ? "
                "ORDER BY created_at DESC, rowid DESC LIMIT ? OFFSET ?",
                (session_id, limit, offset),
            ).fetchall()
            return [dict(row) for row in rows], int(total)

    def get_job_for_session(self, job_id: str, session_id: str) -> dict | None:
        with self.lock():
            with self._conn() as conn:
                row = conn.execute(
                    "SELECT * FROM jobs WHERE id = ? AND job_owner_session_id = ?",
                    (job_id, session_id),
                ).fetchone()
                return dict(row) if row else None

    def list_jobs_by_status(self, statuses: list[str]) -> list[dict]:
        if not statuses:
            return []
        placeholders = ", ".join("?" * len(statuses))
        with self.lock():
            with self._conn() as conn:
                rows = conn.execute(
                    f"SELECT * FROM jobs WHERE status IN ({placeholders}) ORDER BY created_at ASC",
                    statuses,
                ).fetchall()
                return [dict(row) for row in rows]

    def claim_job(self, job_id: str, lease_seconds: float = 60.0) -> bool:
        """Acquire a short lease on a job for worker processing."""
        now = time.time()
        until = now + lease_seconds
        with self.lock(), self._conn() as conn, conn:
            row = conn.execute("SELECT locked_until FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if not row:
                return False
            locked = row["locked_until"]
            if locked and locked > now:
                return False
            conn.execute(
                "UPDATE jobs SET locked_until = ?, updated_at = ? WHERE id = ?",
                (until, now, job_id),
            )
            return True

    def release_job(self, job_id: str) -> None:
        with self.lock(), self._conn() as conn, conn:
            conn.execute(
                "UPDATE jobs SET locked_until = NULL, updated_at = ? WHERE id = ?",
                (time.time(), job_id),
            )

    def get_stage(self, idempotency_key: str) -> dict | None:
        with self.lock(), self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM job_stages WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            return dict(row) if row else None

    def begin_refund(self, job_id: str, payment_ref: str, amount_cents: int) -> bool:
        """Persist intent and reserve cash before I/O. Never resend an existing intent.

        A timeout or process exit cannot prove that the provider did not refund.
        The pending stage and liability survive until confirmed settlement.
        """
        if type(amount_cents) is not int or amount_cents <= 0:
            raise ValueError("refund amount must be positive integer cents")
        key = f"refund:{job_id}:{payment_ref}"
        payload = {
            "payment_ref": payment_ref,
            "amount_cents": amount_cents,
            "provider_idempotency_key": f"refund-{job_id}",
        }
        with self.lock(), self._conn() as conn, conn:
            if conn.execute(
                "SELECT 1 FROM job_stages WHERE job_id = ? AND stage = 'refund'", (job_id,)
            ).fetchone():
                return False
            conn.execute(
                "INSERT INTO job_stages "
                "(id, job_id, stage, idempotency_key, status, payload_json, result_json, ts) "
                "VALUES (?, ?, 'refund', ?, 'pending', ?, '{}', ?)",
                (key, job_id, key, json.dumps(payload), time.time()),
            )
            conn.execute(
                "INSERT INTO spend_reservations VALUES (?, ?, ?, ?, ?)",
                (key, job_id, REFUND_VENDOR, amount_cents, f"Unresolved refund for {job_id}"),
            )
        return True

    def hold_late_payment(self, job_id: str, payment: dict) -> None:
        """Atomically book verified terminal-job revenue and its refund liability.

        No provider request is made. The operator must arrange and reconcile
        the refund; replay and a crash cannot free this money for spending.
        Callers validate the payment against the original checkout and quote.
        """
        amount = payment["amount_cents"]
        payment_ref = payment["stripe_ref"]
        session_id = payment["checkout_session_id"]
        if type(amount) is not int or amount <= 0:
            raise ValueError("late payment amount must be positive integer cents")
        key = f"refund:{job_id}:{payment_ref}"
        payload = {
            "payment_ref": payment_ref,
            "amount_cents": amount,
            "provider_idempotency_key": f"refund-{job_id}",
        }
        with self.lock(), self._conn() as conn, conn:
            job = conn.execute("SELECT status FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if not job or job["status"] not in ("expired", "cancelled", "failed"):
                raise ValueError("late payment requires a terminal job")
            existing = conn.execute(
                "SELECT * FROM ledger WHERE kind = 'revenue' "
                "AND (job_id = ? OR stripe_ref = ? OR stripe_session_id = ?)",
                (job_id, payment_ref, session_id),
            ).fetchall()
            if any(
                row["job_id"] != job_id
                or row["stripe_ref"] != payment_ref
                or row["amount_cents"] != amount
                or row["stripe_session_id"] not in (None, session_id)
                for row in existing
            ):
                raise ValueError("late payment conflicts with booked revenue")
            refunds = conn.execute(
                "SELECT * FROM job_stages WHERE job_id = ? AND stage = 'refund'", (job_id,)
            ).fetchall()
            published = conn.execute(
                "SELECT 1 FROM job_stages WHERE job_id = ? AND stage IN ('publish', 'deliver')",
                (job_id,),
            ).fetchone()
            if existing and (published or (job["status"] == "failed" and not refunds)):
                # This is a replay of an earlier payment, not newly received
                # terminal-job money. In particular, a published brief must
                # remain accessible after a delivery error, without a refund.
                return
            if not existing:
                conn.execute(
                    "INSERT INTO ledger "
                    "(id, kind, amount_cents, memo, job_id, stripe_ref, "
                    "payment_ref, stripe_session_id, stripe_link_id, ts) "
                    "VALUES (?, 'revenue', ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        "le_" + uuid.uuid4().hex[:12],
                        amount,
                        f"Late payment for {job_id}",
                        job_id,
                        payment_ref,
                        payment_ref,
                        session_id,
                        payment.get("payment_link_id"),
                        time.time(),
                    ),
                )
            if any(row["idempotency_key"] != key for row in refunds):
                raise ValueError("late payment conflicts with an existing refund")
            if not refunds:
                conn.execute(
                    "INSERT INTO job_stages "
                    "(id, job_id, stage, idempotency_key, status, payload_json, result_json, ts) "
                    "VALUES (?, ?, 'refund', ?, 'pending', ?, '{}', ?)",
                    (key, job_id, key, json.dumps(payload), time.time()),
                )
                conn.execute(
                    "INSERT INTO spend_reservations VALUES (?, ?, ?, ?, ?)",
                    (key, job_id, REFUND_VENDOR, amount, f"Late payment refund for {job_id}"),
                )
            conn.execute(
                "UPDATE stripe_checkout SET status = 'paid', ts = ? WHERE job_id = ?",
                (time.time(), job_id),
            )
            if not refunds or refunds[0]["status"] != "completed":
                conn.execute(
                    "UPDATE jobs SET error_reason = ?, updated_at = ? WHERE id = ?",
                    (
                        f"payment received after {job['status']}; refund requires review",
                        time.time(),
                        job_id,
                    ),
                )

    def pending_refunds(self, job_id: str | None = None) -> list[dict]:
        """Unresolved refund intents, including requests interrupted by a crash."""
        with self.lock(), self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM job_stages WHERE stage = 'refund' AND status != 'completed' "
                "AND (? IS NULL OR job_id = ?) ORDER BY ts, id",
                (job_id, job_id),
            ).fetchall()
            return [
                {
                    **json.loads(row["payload_json"] or "{}"),
                    "job_id": row["job_id"],
                    "status": row["status"],
                    "idempotency_key": row["idempotency_key"],
                }
                for row in rows
            ]

    def complete_refund(self, job_id: str, payment_ref: str, refund_id: str) -> None:
        """Atomically book a confirmed refund, release its reserve and finish its stage."""
        key = f"refund:{job_id}:{payment_ref}"
        with self.lock(), self._conn() as conn, conn:
            row = conn.execute(
                "SELECT * FROM job_stages WHERE idempotency_key = ?", (key,)
            ).fetchone()
            if row is None:
                raise ValueError("refund has no durable intent")
            if row["status"] == "completed":
                return
            payload = json.loads(row["payload_json"])
            conn.execute(
                "INSERT INTO ledger "
                "(id, kind, amount_cents, memo, job_id, vendor, stripe_ref, payment_ref, ts) "
                "VALUES (?, 'expense', ?, ?, ?, ?, ?, ?, ?)",
                (
                    key,
                    payload["amount_cents"],
                    f"Confirmed refund for {job_id}",
                    job_id,
                    REFUND_VENDOR,
                    refund_id,
                    refund_id,
                    time.time(),
                ),
            )
            conn.execute("DELETE FROM spend_reservations WHERE id = ?", (key,))
            conn.execute(
                "UPDATE job_stages SET status = 'completed', result_json = ? "
                "WHERE idempotency_key = ?",
                (json.dumps({"refund_id": refund_id}), key),
            )
            conn.execute(
                "UPDATE jobs SET status = CASE WHEN status IN ('cancelled', 'expired') "
                "THEN status ELSE 'failed' END, current_stage = CASE "
                "WHEN status IN ('cancelled', 'expired') THEN current_stage ELSE 'failed' END, "
                "error_reason = 'refund confirmed', updated_at = ? WHERE id = ?",
                (time.time(), job_id),
            )
            conn.execute(
                "INSERT INTO job_metrics (job_id, refunded, ts) VALUES (?, 1, ?) "
                "ON CONFLICT(job_id) DO UPDATE SET refunded = 1, ts = excluded.ts",
                (job_id, time.time()),
            )

    def complete_stage(
        self,
        job_id: str,
        stage: str,
        idempotency_key: str,
        result: dict | None = None,
        payload: dict | None = None,
    ) -> dict:
        with self.lock():
            existing = self.get_stage(idempotency_key)
            if existing and existing["status"] == "completed":
                return json.loads(existing["result_json"] or "{}")
            stage_id = "st_" + uuid.uuid4().hex[:12]
            ts = time.time()
            with self._conn() as conn:
                with conn:
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO job_stages
                        (id, job_id, stage, idempotency_key, status, payload_json, result_json, ts)
                        VALUES (?, ?, ?, ?, 'completed', ?, ?, ?)
                    """,
                        (
                            stage_id,
                            job_id,
                            stage,
                            idempotency_key,
                            json.dumps(payload or {}),
                            json.dumps(result or {}),
                            ts,
                        ),
                    )
            return result or {}

    def reserve_job_resources(self, job_id: str, limits: dict, increments: dict) -> dict:
        """Durably debit a quote allowance before a provider request.

        Uses the same cross-process lock as the ledger. Crashes, retries and
        concurrent workers cannot reset or double-spend the allowance.
        """
        from .resource_budget import reserve

        key = f"resource_budget:{job_id}"
        with self.lock(), self._conn() as conn, conn:
            row = conn.execute(
                "SELECT result_json FROM job_stages WHERE idempotency_key = ?", (key,)
            ).fetchone()
            used = json.loads(row["result_json"]) if row else {}
            updated = reserve(limits, used, increments)
            conn.execute(
                """INSERT INTO job_stages
                (id, job_id, stage, idempotency_key, status, payload_json, result_json, ts)
                VALUES (?, ?, 'resource_budget', ?, 'completed', '{}', ?, ?)
                ON CONFLICT(idempotency_key) DO UPDATE SET
                    result_json = excluded.result_json, ts = excluded.ts""",
                ("st_" + uuid.uuid4().hex[:12], job_id, key, json.dumps(updated), time.time()),
            )
            return updated

    def job_has_revenue(self, job_id: str) -> bool:
        with self.lock():
            with self._conn() as conn:
                row = conn.execute(
                    "SELECT COUNT(*) as c FROM ledger WHERE job_id = ? AND kind = 'revenue'",
                    (job_id,),
                ).fetchone()
                return (row["c"] or 0) > 0

    def job_refund_cents(self, job_id: str) -> int:
        """Customer-refund expense total for a job (0 if none)."""
        with self.lock():
            with self._conn() as conn:
                row = conn.execute(
                    "SELECT SUM(amount_cents) as s FROM ledger "
                    "WHERE job_id = ? AND kind = 'expense' AND vendor = ?",
                    (job_id, REFUND_VENDOR),
                ).fetchone()
                return row["s"] or 0

    def job_net_paid_cents(self, job_id: str) -> int:
        """Revenue still held for the job after customer refunds.

        Used by retry: a refunded payment must not be treated as still paid.
        """
        with self.lock():
            with self._conn() as conn:
                rev = (
                    conn.execute(
                        "SELECT SUM(amount_cents) as s FROM ledger "
                        "WHERE job_id = ? AND kind = 'revenue'",
                        (job_id,),
                    ).fetchone()["s"]
                    or 0
                )
                refunded = (
                    conn.execute(
                        "SELECT SUM(amount_cents) as s FROM ledger "
                        "WHERE job_id = ? AND kind = 'expense' AND vendor = ?",
                        (job_id, REFUND_VENDOR),
                    ).fetchone()["s"]
                    or 0
                )
                pending = sum(r["amount_cents"] for r in self.pending_refunds(job_id))
                return rev - refunded - pending

    def job_has_vendor_spend(self, job_id: str, vendor: str) -> bool:
        """True when an operating (non-refund) expense already exists for vendor."""
        with self.lock():
            with self._conn() as conn:
                row = conn.execute(
                    "SELECT COUNT(*) as c FROM ledger WHERE job_id = ? AND kind = 'expense' "
                    "AND vendor = ?",
                    (job_id, vendor),
                ).fetchone()
                return (row["c"] or 0) > 0

    def stage_completed(self, job_id: str, stage: str) -> bool:
        with self.lock():
            with self._conn() as conn:
                row = conn.execute(
                    "SELECT COUNT(*) as c FROM job_stages WHERE job_id = ? AND stage = ? AND status = 'completed'",
                    (job_id, stage),
                ).fetchone()
                return (row["c"] or 0) > 0

    def increment_retry_count(self, job_id: str) -> int:
        """Atomically increment retry_count for a job and return the new value."""
        with self.lock():
            with self._conn() as conn:
                with conn:
                    conn.execute(
                        "UPDATE jobs SET retry_count = COALESCE(retry_count, 0) + 1, updated_at = ? WHERE id = ?",
                        (time.time(), job_id),
                    )
                    row = conn.execute(
                        "SELECT retry_count FROM jobs WHERE id = ?", (job_id,)
                    ).fetchone()
                    return row["retry_count"] if row else 0


def fmt(cents: int) -> str:
    return f"${cents / 100:,.2f}"
