"""approvals.py — everything waiting on the operator, and the decisions on it.

Two kinds of work wait on a human:

* a paid job whose vendor spend is above ``approval_threshold_cents``. It is
  parked as ``awaiting_approval`` with its fulfilment cached. Approving lets the
  worker pay the vendor and deliver; denying lets it refund the customer through
  the usual failed-spend path;
* an order the intake screen held above the automatic ceiling (`review.py`).

``approve`` and ``deny`` act on either, from ``solvent approvals`` or from the
operator-only chat commands ``/approvals``, ``/approve`` and ``/deny``. Replies
name job ids, amounts and vendor tags only, never customer text, because they
can travel back through an OpenClaw skill into another agent.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from typing import Any

from . import review
from .guardrails import AWAITING_APPROVAL
from .treasury import Treasury, fmt

#: The intake rule that means "needs an operator" (the others are routine filters).
REVIEW_RULE = "oversized_order"
_JOB_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


class ApprovalError(ValueError):
    pass


def pending(t: Treasury) -> list[dict[str, Any]]:
    """Held spends on paid jobs and oversized orders, oldest first."""
    spends: dict[str, dict[str, Any]] = {}
    for row in t.list_spend_approvals("pending"):
        if (t.get_job(row["job_id"]) or {}).get("status") != AWAITING_APPROVAL:
            continue
        entry = spends.setdefault(
            row["job_id"],
            {
                "kind": "spend",
                "job_id": row["job_id"],
                "amount_cents": 0,
                "vendors": [],
                "since": row["requested_at"],
            },
        )
        entry["amount_cents"] += row["amount_cents"]
        entry["vendors"].append(row["vendor"])
        entry["since"] = min(entry["since"], row["requested_at"])
    orders = [
        {
            "kind": "intake",
            "job_id": held["job_id"],
            "amount_cents": held["budget_cents"],
            "rule": held["rule"],
            "since": held["ts"] or 0,
        }
        for held in review.pending(t)
        if held["rule"] == REVIEW_RULE
    ]
    return sorted([*spends.values(), *orders], key=lambda row: row["since"])


def _require_id(job_id: str) -> None:
    if not _JOB_ID.fullmatch(job_id or ""):
        raise ApprovalError(f"not a job id: {job_id[:64]!r}")


def _decide_spend(t: Treasury, job_id: str, decision: str, operator: str, reason: str) -> int:
    # Same order as fulfilment and cancellation: the job's lock, then the treasury's.
    with t.fulfillment_lock(job_id), t.lock():
        if (t.get_job(job_id) or {}).get("status") != AWAITING_APPROVAL:
            raise ApprovalError(f"job {job_id} is no longer waiting on approval")
        amount = sum(
            row["amount_cents"]
            for row in t.list_spend_approvals("pending")
            if row["job_id"] == job_id
        )
        t.decide_spend_approvals(job_id, decision, operator)
        # Back in the worker's queue: an approval pays and delivers, a denial refunds.
        t.upsert_job(job_id, "paid_pending_fulfill", current_stage=f"spend_{decision}")
        stage = "spend_approved" if decision == "approved" else "spend_denied"
        t.record_event(
            job_id,
            stage,
            {
                "stage": stage,
                "job_id": job_id,
                "operator": operator,
                "amount_cents": amount,
                "reason": reason,
                "ts": time.time(),
            },
        )
    return amount


def approve(t: Treasury, job_id: str, *, operator: str = "operator") -> dict[str, Any]:
    """Approve a held spend (the job resumes) or an intake hold (the job is quoted)."""
    _require_id(job_id)
    row = t.get_job(job_id)
    if not row:
        raise ApprovalError(f"job {job_id} not found")
    if row.get("status") == AWAITING_APPROVAL:
        amount = _decide_spend(t, job_id, "approved", operator, "")
        return {"job_id": job_id, "kind": "spend", "decision": "approved", "amount_cents": amount}
    try:
        review.approve(t, job_id, operator=operator)
    except ValueError:
        raise ApprovalError(
            f"job {job_id} is not waiting on you (status {row.get('status')})"
        ) from None
    return {
        "job_id": job_id,
        "kind": "intake",
        "decision": "approved",
        "amount_cents": row.get("budget_cents") or 0,
    }


def deny(t: Treasury, job_id: str, *, reason: str = "", operator: str = "operator") -> dict:
    """Deny a held spend (the customer is refunded) or reject an intake hold."""
    _require_id(job_id)
    row = t.get_job(job_id)
    if not row:
        raise ApprovalError(f"job {job_id} not found")
    note = reason.strip() or "no reason given"
    if row.get("status") == AWAITING_APPROVAL:
        amount = _decide_spend(t, job_id, "denied", operator, note)
        return {"job_id": job_id, "kind": "spend", "decision": "denied", "amount_cents": amount}
    try:
        review.reject(t, job_id, reason=note, operator=operator)
    except ValueError:
        raise ApprovalError(
            f"job {job_id} is not waiting on you (status {row.get('status')})"
        ) from None
    return {
        "job_id": job_id,
        "kind": "intake",
        "decision": "denied",
        "amount_cents": row.get("budget_cents") or 0,
    }


def _age(since: float, now: float) -> str:
    minutes = max(0, int((now - since) / 60))
    return f"{minutes}m" if minutes < 120 else f"{minutes // 60}h"


def describe(row: dict[str, Any], now: float | None = None) -> str:
    """One line for a pending item: ids, amounts and vendor tags only."""
    age = _age(row["since"], time.time() if now is None else now)
    if row["kind"] == "spend":
        vendors = ", ".join(row["vendors"])
        return (
            f"{row['job_id']}: vendor spend {fmt(row['amount_cents'])} ({vendors}), waiting {age}"
        )
    return f"{row['job_id']}: order {fmt(row['amount_cents'])} above the automatic limit, waiting {age}"


def confirmation(done: dict[str, Any]) -> str:
    job_id, amount = done["job_id"], fmt(done["amount_cents"])
    if done["kind"] == "spend" and done["decision"] == "approved":
        return f"Approved the {amount} vendor spend for {job_id}. The worker pays it and delivers the brief on its next pass."
    if done["kind"] == "spend":
        return f"Denied the vendor spend for {job_id}. The worker refunds the customer on its next pass."
    if done["decision"] == "approved":
        return f"Approved order {job_id} ({amount}). The worker quotes it and opens its checkout on its next pass."
    return f"Rejected order {job_id}."


def chat(command: str, arg: str, t: Treasury, *, operator: str) -> str:
    """Answer ``/approvals``, ``/approve <job>`` or ``/deny <job> [reason]``."""
    if command == "/approvals":
        rows = pending(t)
        if not rows:
            return "Nothing is waiting on you."
        return "\n".join(
            [*(describe(row) for row in rows), "Reply /approve <job> or /deny <job> [reason]."]
        )
    parts = arg.split(maxsplit=1)
    if not parts:
        return f"Usage: {command} <job id>" + (" [reason]" if command == "/deny" else "")
    job_id, rest = parts[0], parts[1] if len(parts) > 1 else ""
    try:
        if command == "/approve":
            done = approve(t, job_id, operator=operator)
        else:
            done = deny(t, job_id, reason=rest, operator=operator)
    except ApprovalError as exc:
        return str(exc)
    return confirmation(done)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="solvent approvals",
        description="Held vendor spends and oversized orders waiting on you.",
    )
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("list", help="show what is waiting (default)")
    approve_p = sub.add_parser("approve", help="approve a held spend or order")
    approve_p.add_argument("job_id")
    deny_p = sub.add_parser("deny", help="deny it: a paid job is refunded")
    deny_p.add_argument("job_id")
    deny_p.add_argument("--reason", default="")
    args = parser.parse_args(argv)

    t = Treasury()
    try:
        if args.cmd == "approve":
            done = approve(t, args.job_id, operator="cli")
            print(json.dumps(done) if args.json else confirmation(done))
        elif args.cmd == "deny":
            done = deny(t, args.job_id, reason=args.reason, operator="cli")
            print(json.dumps(done) if args.json else confirmation(done))
        else:
            rows = pending(t)
            if args.json:
                print(json.dumps(rows, indent=2))
            else:
                print("\n".join(describe(row) for row in rows) or "Nothing is waiting on you.")
    except ApprovalError as exc:
        print(f"solvent approvals: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
