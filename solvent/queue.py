"""SQLite-backed job queue helpers."""

from __future__ import annotations

import time

from .treasury import Treasury

WORKER_STATUSES = (
    "awaiting_payment",
    "in_progress",
    "paid_pending_fulfill",
    "pending_quote",
)

#: Open jobs someone is waiting on: the customer to pay, the worker, or the operator.
STUCK_STATUSES = ("awaiting_payment", "in_progress", "paid_pending_fulfill", "awaiting_approval")


def list_claimable(treasury: Treasury, now: float | None = None) -> list[dict]:
    """Jobs the worker can advance now; a job held until ``not_before`` waits."""
    now = time.time() if now is None else now
    return [
        job
        for job in treasury.list_jobs_by_status(list(WORKER_STATUSES))
        if not treasury.is_legacy_nano_job(job["id"]) and (job.get("not_before") or 0) <= now
    ]


def resume_incomplete_jobs(treasury: Treasury) -> list[str]:
    """Find jobs with revenue but no completed fulfill stage."""
    resumed: list[str] = []
    for candidate in treasury.list_jobs():
        jid = candidate["id"]
        # Re-read under the lock: cancellation may have happened after the scan.
        with treasury.lock():
            job = treasury.get_job(jid)
            if not job or treasury.is_legacy_nano_job(jid):
                continue
            status = job.get("status", "")
            if status in (
                "completed",
                "failed",
                "cancelled",
                "expired",
                "refund_pending",
            ) or treasury.pending_refunds(jid):
                continue
            if treasury.job_has_revenue(jid) and not treasury.stage_completed(jid, "fulfill"):
                treasury.upsert_job(jid, "paid_pending_fulfill")
                resumed.append(jid)
            elif (
                status == "in_progress"
                and not treasury.stage_completed(jid, "fulfill")
                or status == "awaiting_payment"
                and treasury.get_checkout(jid)
            ):
                resumed.append(jid)
    return resumed
