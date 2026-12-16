"""
guardrails.py — the NemoClaw-style spend safety layer.

Every time SOLVENT wants to move money, the request passes through here first.
This is the "run agents safely" piece: an autonomous agent with a Stripe key is
dangerous unless its spending is bounded. These guardrails are deterministic,
auditable, and run BEFORE any Stripe call.

Rules enforced:
  0. Positive amount         — never book a zero or negative spend (kind carries the sign).
  1. Vendor allowlist        — money can only go to pre-approved vendors.
  2. Per-transaction cap      — no single spend over a ceiling.
  3. Daily spend budget       — total spend in a rolling 24h window is bounded.
  4. Per-vendor daily cap     — no single vendor can absorb the whole budget.
  5. Spend velocity           — bounded number of payments per rolling hour.
  6. Solvency rule            — never spend below a minimum cash reserve.
  7. ROI rule                 — never spend on a job whose projected margin is negative.
  8. Per-job budget envelope  — each job has a hard spend cap; once used up, it fails closed.
  9. Human approval hook      — a spend above a threshold is held for a human, never auto-paid.
 10. Terminal job            — never book spend against a cancelled or expired job.

Rules 1-3 and 6-7 bound *how much* the agent can spend; rules 4 and 5 bound
*how it is distributed*. A single compromised or misbehaving vendor cannot
drain the day's budget on its own, and a fulfilment loop that starts paying in
a tight cycle trips the velocity rule long before it empties the treasury.

In production these checks would be enforced inside NVIDIA NemoClaw's sandbox so
the model literally cannot emit an out-of-policy payment. Here we implement the
same policy in plain Python so the behaviour is visible and testable.
"""

from __future__ import annotations

import json
import logging
import math
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from .paths import config_path
from .treasury import REFUND_VENDOR

if TYPE_CHECKING:
    from .treasury import Treasury

log = logging.getLogger(__name__)

#: Spends evaluated without a job id share this one budget envelope.
UNSCOPED_JOB = "unscoped"


@dataclass
class SpendPolicy:
    """Spend policy boundaries enforced by the guardrails.

    Attributes:
        vendor_allowlist: Approved vendor names that are permitted for spend.
        max_txn_cents: Maximum amount in cents permitted for a single transaction.
        daily_budget_cents: Maximum cumulative amount in cents permitted in a rolling 24h period.
        per_vendor_daily_cents: Default per-vendor ceiling for the same 24h window.
        vendor_daily_overrides: Per-vendor ceilings that differ from the default.
        max_txns_per_hour: Maximum number of payments in a rolling hour.
        min_reserve_cents: Minimum cash reserve in cents that must be kept in the treasury.
    """

    vendor_allowlist: tuple[str, ...] = (
        "nvidia-nemotron",  # inference / compute
        "market-data-api",  # data the analyst needs
        "web-search-api",
        "pdf-render-saas",
        "email-delivery-saas",
    )
    max_txn_cents: int = 5_000  # $50 per single payment
    daily_budget_cents: int = 25_000  # $250 / 24h
    per_vendor_daily_cents: int = 10_000  # $100 / vendor / 24h
    vendor_daily_overrides: dict[str, int] = field(default_factory=dict)
    max_txns_per_hour: int = 60  # a fulfilment loop gone wrong trips here
    min_reserve_cents: int = 2_000  # keep at least $20 cash
    # Hard cap on the total spend attributed to one job. 0 disables the envelope.
    job_budget_cents: int = 15_000  # $150 / job
    # Spends strictly above this amount need a human decision. None disables it.
    approval_threshold_cents: int | None = None
    # A paid job blocked only by a rolling-window limit (hourly payments, daily
    # budgets) is held and its spend retried this often, instead of refunded...
    hold_retry_minutes: int = 15
    # ...for at most this long, then refunded. 0 turns holding off (refund at once).
    max_hold_hours: int = 24
    # Human-readable notes about overrides that loosened or disabled a limit.
    warnings: list[str] = field(default_factory=list, compare=False)
    # Set when a policy file exists but cannot be read or is invalid. Every
    # spend is then denied (fail closed) rather than run on the defaults.
    invalid_reason: str | None = field(default=None, compare=False)

    def vendor_daily_cap_cents(self, vendor: str) -> int:
        """The rolling-24h ceiling for one vendor."""
        return self.vendor_daily_overrides.get(vendor, self.per_vendor_daily_cents)


_SCALAR_LIMITS = (
    "max_txn_cents",
    "daily_budget_cents",
    "per_vendor_daily_cents",
    "max_txns_per_hour",
    "min_reserve_cents",
    "job_budget_cents",
)

ENV_JOB_BUDGET = "SOLVENT_JOB_BUDGET_CENTS"
ENV_APPROVAL_THRESHOLD = "SOLVENT_APPROVAL_THRESHOLD_CENTS"
#: Set to 1/true/yes to require a policy file: a missing one denies every spend.
ENV_REQUIRE_POLICY = "SOLVENT_REQUIRE_SPEND_POLICY"


def policy_marker_path(policy_path: Path) -> Path:
    """Marker recording that a policy file was installed next to ``policy_path``.

    Once a policy file has been seen, its later disappearance means "deleted",
    not "never configured", and the guard fails closed instead of falling
    back to the built-in defaults.
    """
    return policy_path.with_name(f".{policy_path.name}.installed")


def _mark_policy_installed(marker: Path, policy_path: Path) -> None:
    if marker.exists():
        return
    try:
        marker.write_text(
            f"{policy_path.name} is installed here. If it goes missing, every spend is "
            "denied. Delete this marker to go back to the built-in defaults.\n",
            encoding="utf-8",
        )
    except OSError as exc:  # read-only config dir: the file itself still applies
        log.warning("spend policy: could not record %s (%s)", marker.name, exc)


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _env_cents(name: str) -> int | None:
    """A non-negative integer-cents value from the environment, else None."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value >= 0 else None


def _is_finite_number(value: object) -> bool:
    """True for a real int/float that is not a bool, NaN or +/-Infinity.

    JSON accepts ``Infinity``, ``NaN`` and overflowing literals such as
    ``1e400``; ``int()`` on those raises, which used to crash every command
    that loads the policy and print a traceback instead of falling back.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return isinstance(value, int) or math.isfinite(value)


def _is_whole_cents(value: object) -> bool:
    """A finite, non-negative, integral number (``12`` or ``12.0``, not ``12.5``).

    A fractional value is almost always dollars typed into a cents field, and
    ``int()`` truncation would turn ``job_budget_cents: 0.5`` into ``0``, which
    *disables* the per-job envelope.
    """
    return (
        _is_finite_number(value) and value >= 0 and (isinstance(value, int) or value.is_integer())
    )


def load_spend_policy(path: Path | None = None) -> SpendPolicy:
    """Build the spend policy, applying `.solvent/spend_policy.json` if present.

    Unknown keys are ignored. A policy file that exists but cannot be read, is
    not a JSON object, or has an invalid value for a known key makes the policy
    *invalid*: ``invalid_reason`` is set and every spend is denied with rule
    ``policy_unavailable`` (fail closed) instead of silently using defaults.

    A missing file means "no overrides" and uses the built-in defaults, but
    only if no policy file was ever installed there. Loading a policy file
    leaves a ``.spend_policy.json.installed`` marker beside it; if the file is
    later deleted, or ``SOLVENT_REQUIRE_SPEND_POLICY`` is set, a missing file
    is invalid ("policy missing") and every spend is denied.

    Environment variables may only *tighten* the job budget and the approval
    threshold. An env value that would loosen or disable either one is ignored
    and recorded as a warning. Loosening or disabling needs an explicit
    setting in the policy file, and that is warned about too.
    """
    policy = SpendPolicy()
    default = SpendPolicy()
    override_path = path if path is not None else config_path("spend_policy.json")
    marker = policy_marker_path(override_path)
    if override_path.exists() or override_path.is_symlink():
        _mark_policy_installed(marker, override_path)
        _apply_policy_file(policy, override_path)
        if policy.invalid_reason:
            log.error("spend policy: %s; all spends will be denied", policy.invalid_reason)
    elif marker.exists() or _env_flag(ENV_REQUIRE_POLICY):
        # The operator installed a policy (or requires one) and it is gone.
        # Running on the built-in defaults would silently swap their limits
        # for ours (e.g. a $10 per-txn cap quietly becoming $50), so deny.
        why = (
            "was installed but is now missing"
            if marker.exists()
            else f"is missing and {ENV_REQUIRE_POLICY} is set"
        )
        policy.invalid_reason = (
            f"{override_path.name}: policy missing ({why}); restore it, or write {{}} "
            "to it to use the built-in defaults on purpose"
        )
        log.error("spend policy: %s; all spends will be denied", policy.invalid_reason)

    # Policy-file settings that loosen the built-in envelope are allowed, but visible.
    if policy.job_budget_cents == 0:
        policy.warnings.append(
            f"job budget DISABLED by {override_path.name} (job_budget_cents=0); "
            "per-job spend is uncapped"
        )
    elif policy.job_budget_cents > default.job_budget_cents:
        policy.warnings.append(
            f"job budget loosened by {override_path.name} to {policy.job_budget_cents}c "
            f"(default {default.job_budget_cents}c)"
        )

    job_budget = _env_cents(ENV_JOB_BUDGET)
    if job_budget is not None:
        current = policy.job_budget_cents
        tightens = job_budget > 0 and (current == 0 or job_budget <= current)
        if tightens:
            policy.job_budget_cents = job_budget
        else:
            policy.warnings.append(
                f"ignored {ENV_JOB_BUDGET}={job_budget}: env vars may only tighten the job "
                f"budget ({current}c); set job_budget_cents in the policy file to loosen it"
            )

    threshold = _env_cents(ENV_APPROVAL_THRESHOLD)
    if threshold is not None:
        current_t = policy.approval_threshold_cents
        if current_t is None or threshold <= current_t:
            policy.approval_threshold_cents = threshold
        else:
            policy.warnings.append(
                f"ignored {ENV_APPROVAL_THRESHOLD}={threshold}: env vars may only lower the "
                f"approval threshold ({current_t}c); set approval_threshold_cents in the "
                "policy file to raise it"
            )

    for warning in policy.warnings:
        log.warning("spend policy: %s", warning)
    return policy


def _apply_policy_file(policy: SpendPolicy, override_path: Path) -> SpendPolicy:
    def invalid(why: str) -> SpendPolicy:
        policy.invalid_reason = f"{override_path.name}: {why}"
        return policy

    try:
        data = json.loads(override_path.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:  # JSONDecodeError/UnicodeDecodeError are ValueErrors
        return invalid(f"unreadable ({type(exc).__name__})")
    if not isinstance(data, dict):
        return invalid("not a JSON object")

    for key in _SCALAR_LIMITS:
        if key not in data:
            continue
        value = data[key]
        if not _is_whole_cents(value):
            return invalid(f"{key} must be a non-negative whole number, got {value!r}")
        setattr(policy, key, int(value))

    if "vendor_allowlist" in data:
        allowlist = data["vendor_allowlist"]
        if not (isinstance(allowlist, list) and all(isinstance(v, str) for v in allowlist)):
            return invalid("vendor_allowlist must be a list of strings")
        policy.vendor_allowlist = tuple(allowlist)

    if "vendor_daily_overrides" in data:
        overrides = data["vendor_daily_overrides"]
        if not isinstance(overrides, dict) or not all(
            isinstance(k, str) and _is_whole_cents(v) for k, v in overrides.items()
        ):
            return invalid("vendor_daily_overrides must map vendor -> whole non-negative cents")
        policy.vendor_daily_overrides = {k: int(v) for k, v in overrides.items()}

    for key, least in (("hold_retry_minutes", 1), ("max_hold_hours", 0)):
        if key in data:
            value = data[key]
            if not _is_whole_cents(value) or int(value) < least:
                return invalid(f"{key} must be a whole number of at least {least}, got {value!r}")
            setattr(policy, key, int(value))

    if "approval_threshold_cents" in data:
        threshold = data["approval_threshold_cents"]
        if threshold is not None:
            if not _is_whole_cents(threshold):
                return invalid(
                    f"approval_threshold_cents must be a non-negative whole number, got {threshold!r}"
                )
            policy.approval_threshold_cents = int(threshold)
    return policy


ApprovalVerdict = Literal["approved", "denied", "held"]

#: Job status while a paid job's held spend waits on the operator.
AWAITING_APPROVAL = "awaiting_approval"


@dataclass(frozen=True)
class ApprovalRequest:
    """What a human approver is asked to decide on."""

    amount_cents: int
    vendor: str
    job_id: str | None
    threshold_cents: int


#: An approver gets the request and returns "approved", "denied" or "held".
Approver = Callable[[ApprovalRequest], ApprovalVerdict]


def hold_for_approval(request: ApprovalRequest) -> ApprovalVerdict:
    """Never auto-approve, keep the spend pending (the default without a treasury)."""
    return "held"


def stored_approver(treasury: Treasury) -> Approver:
    """Decisions an operator recorded with `solvent approvals`; anything else is held.

    Read-only, so a what-if evaluation (backlog, capacity, alerts) never files a
    request: the stage that parks a job does that. An approval covers one job
    and vendor, up to the amount approved.
    """

    def decide(request: ApprovalRequest) -> ApprovalVerdict:
        if request.job_id is None:
            return "held"
        row = treasury.get_spend_approval(request.job_id, request.vendor)
        if row is None:
            return "held"
        if row["status"] == "denied":
            return "denied"
        if row["status"] == "approved" and request.amount_cents <= row["amount_cents"]:
            return "approved"
        return "held"

    return decide


#: Job statuses that can never incur new spend. Cancellation and expiry are
#: terminal (``Treasury.upsert_job`` refuses to reopen a cancelled job), so any
#: charge attributed to one is money spent on work nobody will pay for.
#: ``failed`` is deliberately absent: failed jobs can be retried.
NO_SPEND_JOB_STATUSES = frozenset({"cancelled", "expired"})


#: "Any job" for :meth:`Guardrails._expenses` (``None`` means unscoped spend).
_ANY_JOB: Any = object()


class GuardrailError(Exception):
    """Raised when an outbound spend request violates the spend policy.

    ``decision`` is the denying :class:`Decision` when one is available, so
    callers can read every violated rule (``decision.violations``).
    """

    def __init__(self, message: str = "", decision: Decision | None = None) -> None:
        super().__init__(message)
        self.decision = decision

    @property
    def violations(self) -> list[Violation]:
        return list(self.decision.violations) if self.decision else []


@dataclass(frozen=True)
class Violation:
    """One spend-policy rule a proposed spend breaks."""

    rule: str
    reason: str

    def as_dict(self) -> dict:
        return {"rule": self.rule, "reason": self.reason}


@dataclass
class Decision:
    """A structured, auditable spend-policy decision.

    Modelled on policy-engine decision objects (OPA/Cedar): rather than
    collapsing to a bare bool, every evaluation records *which* rule fired and
    *why*, plus the context it was evaluated against, so the audit trail and
    dashboard can explain a block.
    """

    allowed: bool
    rule: str | None = None  # machine-readable rule id that denied
    reason: str = "approved"  # human-readable explanation
    amount_cents: int = 0
    vendor: str = ""
    spent_24h_cents: int = 0
    balance_cents: int = 0
    vendor_spent_24h_cents: int = 0
    txns_last_hour: int = 0
    job_id: str | None = None
    job_spent_cents: int = 0
    pending_approval: bool = False
    # Every rule the spend violates, in priority order. ``rule``/``reason``
    # stay the first (primary) violation for backward compatibility.
    violations: list[Violation] = field(default_factory=list)

    def __post_init__(self) -> None:
        # Decisions denied before the rule pass (bad amount type, invalid
        # policy, unreadable state) still carry their one violation.
        if not self.allowed and not self.violations and self.rule:
            self.violations = [Violation(self.rule, self.reason)]

    @property
    def rules(self) -> list[str]:
        """Rule ids of every violation, primary first."""
        return [v.rule for v in self.violations]

    @property
    def reasons(self) -> list[str]:
        """Human-readable reasons of every violation, primary first."""
        return [v.reason for v in self.violations]

    @property
    def summary(self) -> str:
        """Every violation reason joined with "; " (just ``reason`` if one)."""
        return "; ".join(self.reasons) if self.violations else self.reason

    def as_dict(self) -> dict:
        return {
            "allowed": self.allowed,
            "rule": self.rule,
            "reason": self.reason,
            "amount_cents": self.amount_cents,
            "vendor": self.vendor,
            "spent_24h_cents": self.spent_24h_cents,
            "balance_cents": self.balance_cents,
            "vendor_spent_24h_cents": self.vendor_spent_24h_cents,
            "txns_last_hour": self.txns_last_hour,
            "job_id": self.job_id,
            "job_spent_cents": self.job_spent_cents,
            "pending_approval": self.pending_approval,
            "rules": self.rules,
            "violations": [v.as_dict() for v in self.violations],
        }


class Guardrails:
    """Enforces deterministic spend safety policies on all transaction requests."""

    def __init__(
        self,
        treasury: Treasury | Any,
        policy: SpendPolicy | None = None,
        approver: Approver | None = None,
    ) -> None:
        """Initialize the guardrails with a treasury instance and a spend policy.

        Args:
            treasury: The Treasury instance or mock tracking the agent's ledger.
            policy: The SpendPolicy rules to enforce. Defaults to the built-in
                policy with any `.solvent/spend_policy.json` overrides applied.
            approver: Called for spends above ``approval_threshold_cents``.
                Defaults to the operator's recorded decisions
                (:func:`stored_approver`) for a real treasury, else to
                :func:`hold_for_approval`, which never approves.
        """
        from .treasury import Treasury

        self.t = treasury
        self.policy: SpendPolicy = policy or load_spend_policy()
        if approver is None:
            approver = (
                stored_approver(treasury) if isinstance(treasury, Treasury) else hold_for_approval
            )
        self.approver: Approver = approver

    def _policy_entries(self):
        # Reservations are liabilities even before a provider returns usage.
        reserved = getattr(self.t, "reserved_spends", lambda: [])()
        return [*self.t.entries, *reserved]

    def _sql_ledger(self) -> bool:
        """Whether counters can be computed in SQL (a real Treasury) or must scan.

        Ledger-only stand-ins (the simulator, test doubles) expose ``entries``
        only; they keep the original scan, which defines the semantics.
        """
        from .treasury import Treasury

        return isinstance(self.t, Treasury)

    def _expenses(
        self,
        *,
        since: float | None = None,
        vendor: str | None = None,
        exclude_vendor: str | None = None,
        job_id: Any = _ANY_JOB,
        count: bool = False,
    ) -> int:
        """Sum (or count) expenses plus pending reservations matching every filter.

        On a real Treasury the ledger part is one SQL aggregate instead of loading
        every entry: a spend check used to scan the whole ledger four times under
        the treasury lock (about 2s at 100k entries).
        """

        def keep(e) -> bool:
            return (
                e.kind == "expense"
                and (since is None or e.ts >= since)
                and (vendor is None or e.vendor == vendor)
                and (exclude_vendor is None or e.vendor != exclude_vendor)
                and (job_id is _ANY_JOB or e.job_id == job_id)
            )

        def total(entries) -> int:
            matched = [e for e in entries if keep(e)]
            return len(matched) if count else sum(e.amount_cents for e in matched)

        if not self._sql_ledger():
            return total(self._policy_entries())
        from .treasury import _UNSET

        ledger = self.t.expense_aggregate(
            since=since,
            vendor=vendor,
            exclude_vendor=exclude_vendor,
            job_id=_UNSET if job_id is _ANY_JOB else job_id,
            count=count,
        )
        return ledger + total(self.t.reserved_spends())

    def reserve(self, amount: int, vendor: str, memo: str, *, job_id=None, margin=None) -> str:
        """Authorize and durably reserve a request's maximum cost atomically."""
        with self.t.lock():
            decision = self.evaluate(amount, vendor, margin, job_id=job_id)
            if not decision.allowed:
                if job_id is not None:
                    self.t.upsert_metrics(
                        job_id, block_rule=decision.rule, block_reason=decision.reason
                    )
                raise GuardrailError(decision.summary, decision)
            return self.t.reserve_spend(amount, vendor, memo, job_id)

    def _job_spent(self, job_id: str | None) -> int:
        """All operating spend ever attributed to one job (refunds excluded).

        A spend with no job id is not exempt: every unscoped spend shares one
        bucket, so ``job_id=None`` totals all expenses that carry no job id.
        """
        return self._expenses(job_id=job_id, exclude_vendor=REFUND_VENDOR)

    def _job_status(self, job_id: str | None) -> str | None:
        """The job's lifecycle status, or None for unscoped/unknown jobs.

        Read inside :meth:`evaluate`'s fail-closed block, so a job store that
        cannot be read denies the spend instead of skipping this rule.
        """
        if job_id is None:
            return None
        get_job = getattr(self.t, "get_job", None)
        if get_job is None:  # ledger-only stand-ins (e.g. the simulator)
            return None
        row = get_job(job_id)
        status = row.get("status") if isinstance(row, dict) else None
        return status if isinstance(status, str) else None

    def _spent_last_24h(self, vendor: str | None = None) -> int:
        """Sum of expenses in the last 24 hours, optionally for one vendor only.

        Money refunded to a customer is an outflow but not operating spend, so
        it is left out of the total: a run of refunds must not exhaust the
        budget the agent needs to fulfil the work it *has* been paid for. The
        cash reserve rule still accounts for it, because it reads the balance.

        Args:
            vendor: Restrict the total to this vendor. ``None`` totals every
                vendor payment.

        Returns:
            The total spend in cents.
        """
        cutoff = time.time() - 86_400
        if vendor is not None:
            return self._expenses(since=cutoff, vendor=vendor)
        return self._expenses(since=cutoff, exclude_vendor=REFUND_VENDOR)

    def _txns_last_hour(self) -> int:
        """How many payments the agent has made in the last rolling hour."""
        cutoff = time.time() - 3_600
        return self._expenses(since=cutoff, exclude_vendor=REFUND_VENDOR, count=True)

    def vendor_exposure(self) -> list[dict[str, Any]]:
        """Per-vendor spend against its 24h cap, worst headroom first.

        The operator-facing view of rule 4: who the agent has been paying, and
        how much room each vendor has left before the cap stops it.
        """
        spent_by_vendor = {v: self._spent_last_24h(v) for v in self.policy.vendor_allowlist}
        rows = []
        for vendor, spent in spent_by_vendor.items():
            cap = self.policy.vendor_daily_cap_cents(vendor)
            rows.append(
                {
                    "vendor": vendor,
                    "spent_24h_cents": spent,
                    "cap_cents": cap,
                    "headroom_cents": max(cap - spent, 0),
                    "used_pct": round(100 * spent / cap, 1) if cap else 0.0,
                }
            )
        rows.sort(key=lambda r: (-r["used_pct"], r["vendor"]))
        return rows

    def evaluate(
        self,
        amount_cents: int,
        vendor: str,
        projected_job_margin_cents: int | None = None,
        job_id: str | None = None,
    ) -> Decision:
        """Evaluate a proposed spend against every policy rule.

        Every hard rule is checked in priority order. The first violation is
        the decision's primary ``rule``/``reason``; ``violations`` lists all of
        them (``rules``/``reasons`` give just the ids/texts). The approval hook
        is consulted only when no hard rule is violated. The treasury is read once so the decision reflects a single
        consistent snapshot. Returns a :class:`Decision` either way (never
        raises); use :meth:`check_spend` for the raising variant.
        """
        base: dict[str, Any] = {"job_id": job_id, "vendor": vendor}
        # Amounts are integer cents. A float or string here is almost always a
        # dollar figure (4.99) that would sail under every cents cap.
        if isinstance(amount_cents, bool) or not isinstance(amount_cents, int):
            return Decision(
                False,
                "amount_type",
                f"amount must be integer cents, got {amount_cents!r}",
                **base,
            )
        base["amount_cents"] = amount_cents
        if self.policy.invalid_reason:
            return Decision(
                False,
                "policy_unavailable",
                f"spend policy invalid ({self.policy.invalid_reason}); refusing to spend",
                **base,
            )
        # State (balance) and counters (ledger history) must both be readable;
        # a missing or broken store denies instead of counting as zero spend.
        try:
            if self.t is None:
                raise RuntimeError("no treasury")
            spent_24h = self._spent_last_24h()
            vendor_spent_24h = self._spent_last_24h(vendor)
            txns_last_hour = self._txns_last_hour()
            balance = self.t.balance_cents()
            job_spent = self._job_spent(job_id)
            job_status = self._job_status(job_id)
            for v in (spent_24h, vendor_spent_24h, txns_last_hour, balance, job_spent):
                if isinstance(v, bool) or not isinstance(v, int):
                    raise TypeError(f"non-integer counter {v!r}")
            reserved = getattr(self.t, "reserved_spends", lambda: [])()
            balance -= sum(e.amount_cents for e in reserved)
        except Exception as exc:  # fail closed on any state/counter failure
            return Decision(
                False,
                "state_unavailable",
                f"treasury state or spend counters unavailable ({type(exc).__name__}); "
                "refusing to spend",
                **base,
            )
        ctx: dict[str, Any] = {
            "job_id": job_id,
            "job_spent_cents": job_spent,
            "amount_cents": amount_cents,
            "vendor": vendor,
            "spent_24h_cents": spent_24h,
            "balance_cents": balance,
            "vendor_spent_24h_cents": vendor_spent_24h,
            "txns_last_hour": txns_last_hour,
        }

        # Every hard rule is checked and every violation is recorded, in
        # priority order, so an operator fixing a block sees all of them at
        # once instead of clearing one rule only to hit the next. The first
        # violation stays the primary ``rule``/``reason`` for compatibility.
        violations: list[Violation] = []

        def violate(rule: str, reason: str) -> None:
            violations.append(Violation(rule, reason))

        # Amount is always positive; kind carries the sign on the ledger. A
        # zero/negative "spend" would silently *credit* the treasury if booked,
        # so reject it before any other rule can approve it.
        if amount_cents <= 0:
            violate("positive_amount", f"amount must be positive, got {amount_cents}c")

        if job_status in NO_SPEND_JOB_STATUSES:
            violate(
                "job_terminal",
                f"job '{job_id}' is {job_status}; refusing to book spend against it",
            )

        if vendor not in self.policy.vendor_allowlist:
            violate("vendor_allowlist", f"vendor '{vendor}' not on allowlist")

        if amount_cents > self.policy.max_txn_cents:
            violate(
                "max_txn_cap",
                f"txn {amount_cents}c exceeds per-transaction cap {self.policy.max_txn_cents}c",
            )

        if spent_24h + amount_cents > self.policy.daily_budget_cents:
            violate("daily_budget", "would exceed 24h spend budget")

        vendor_cap = self.policy.vendor_daily_cap_cents(vendor)
        if vendor_spent_24h + amount_cents > vendor_cap:
            violate(
                "vendor_daily_budget",
                f"would exceed 24h budget of {vendor_cap}c for vendor '{vendor}'",
            )

        if txns_last_hour >= self.policy.max_txns_per_hour:
            violate(
                "spend_velocity",
                f"{txns_last_hour} payments in the last hour reaches the cap "
                f"of {self.policy.max_txns_per_hour}/h",
            )

        if balance - amount_cents < self.policy.min_reserve_cents:
            violate("min_reserve", "would breach minimum cash reserve")

        if projected_job_margin_cents is not None and projected_job_margin_cents <= 0:
            violate("roi", "job projected to be unprofitable; refusing to spend")

        budget = self.policy.job_budget_cents
        if budget > 0 and job_spent + amount_cents > budget:
            violate(
                "job_budget",
                f"job '{job_id if job_id is not None else UNSCOPED_JOB}' budget exhausted: "
                f"{job_spent}c spent + {amount_cents}c would exceed its {budget}c envelope",
            )

        if violations:
            # A hard-rule denial never reaches the human approver: approval
            # cannot override these rules, so there is nothing to ask about.
            first = violations[0]
            return Decision(False, first.rule, first.reason, violations=violations, **ctx)

        threshold = self.policy.approval_threshold_cents
        if threshold is not None and amount_cents > threshold:
            request = ApprovalRequest(amount_cents, vendor, job_id, threshold)
            try:
                verdict = self.approver(request)
            except Exception:  # a broken approver must fail closed
                verdict = "held"
            if verdict == "denied":
                reason = f"spend of {amount_cents}c denied by human approver"
                return Decision(
                    False,
                    "approval_denied",
                    reason,
                    violations=[Violation("approval_denied", reason)],
                    **ctx,
                )
            if verdict != "approved":
                reason = (
                    f"spend of {amount_cents}c is above the {threshold}c approval "
                    "threshold; held pending human approval"
                )
                return Decision(
                    False,
                    "approval_pending",
                    reason,
                    pending_approval=True,
                    violations=[Violation("approval_pending", reason)],
                    **ctx,
                )

        return Decision(True, None, "approved", **ctx)

    def check_spend(
        self,
        amount_cents: int,
        vendor: str,
        projected_job_margin_cents: int | None = None,
        job_id: str | None = None,
    ) -> None:
        """Raise GuardrailError if the spend violates policy. Returns None if OK.

        Args:
            amount_cents: The proposed transaction amount in cents.
            vendor: The vendor name requested for payment.
            projected_job_margin_cents: The projected profit margin of the job in cents.

        Raises:
            GuardrailError: If any of the spend policies are violated.
        """
        decision = self.evaluate(amount_cents, vendor, projected_job_margin_cents, job_id=job_id)
        if not decision.allowed:
            raise GuardrailError(decision.summary, decision)

    def approve(
        self,
        amount_cents: int,
        vendor: str,
        projected_job_margin_cents: int | None = None,
        job_id: str | None = None,
    ) -> bool:
        """Screen an outbound payment and return True if approved, False if blocked.

        Args:
            amount_cents: The transaction amount in cents.
            vendor: The vendor name.
            projected_job_margin_cents: The projected profit margin of the job in cents.

        Returns:
            True if the payment is approved, False otherwise.
        """
        return self.evaluate(
            amount_cents, vendor, projected_job_margin_cents, job_id=job_id
        ).allowed
