"""Fulfilment and booking: run the brief, book resource charges, publish, deliver.

A mixin of :class:`solvent.stages.StageRunner`, split out of ``stages.py``
without behaviour changes; it still logs as ``solvent.stages``. Methods rely
on the runner's ``t``, ``guard``, ``stripe``, ``pricing`` and ``_emit``.
"""

from __future__ import annotations

import logging
import time
import json

from . import delivery, service, spending, tools
from .guardrails import AWAITING_APPROVAL, GuardrailError
from .resource_budget import ResourceBudget, ResourceContract, using_budget
from .stages_payment import _base_url
from .treasury import REFUND_VENDOR


#: Spend rules that a wait can satisfy: each counts spend over a rolling window.
#: A paid job blocked only by these is held for capacity instead of refunded.
WINDOW_RULES = frozenset({"spend_velocity", "daily_budget", "vendor_daily_budget"})
#: Defaults for how long a held job waits between spend retries, and in total
#: before it is refunded; ``hold_retry_minutes`` / ``max_hold_hours`` in
#: ``spend_policy.json`` override them.
HOLD_RETRY_SECONDS = 15 * 60
MAX_HOLD_SECONDS = 24 * 3600


class _FulfillStagesMixin:
    def _stage_fulfill_and_book(self, job: dict, q, paid: dict) -> dict:
        if self.t.is_legacy_nano_job(job["id"]) or paid.get("rail") == "nano":
            return self._retired_payment(job["id"])
        # Cancellation shares this lock, so a cancelled job cannot start a
        # provider request after a stale worker has already selected it.
        with self.t.fulfillment_lock(job["id"]):
            row = self.t.get_job(job["id"]) or {}
            if row.get("status") in ("cancelled", "expired"):
                return self._emit(stage="booked", job_id=job["id"], status=row["status"])
            if self.t.pending_refunds(job["id"]):
                return self._refund_pending(job["id"])
            if row.get("status") == "refund_pending":
                return self._refund_pending(job["id"])
            if row.get("status") == "completed" or self.t.job_refund_cents(job["id"]):
                return self._emit(stage="booked", job_id=job["id"], status=row.get("status"))
            if row.get("status") == AWAITING_APPROVAL:
                return self._emit(stage=AWAITING_APPROVAL, job_id=job["id"])
            return self._fulfill_and_book_locked(job, q, paid)

    def _hold_for_capacity(self, job_id: str, exc: Exception) -> dict | None:
        """Hold a paid job whose spend only hit a rolling-window limit; else None.

        The hourly payment cap and the daily budgets free up as time passes, so
        refunding a paid customer for hitting one turns a busy hour into lost
        orders. The job goes back to ``paid_pending_fulfill`` with a
        ``not_before`` time and the worker retries it then (its fulfilment is
        cached; only the spend is retried). A block that waiting cannot clear,
        anything already published or delivered, or a hold older than
        ``MAX_HOLD_SECONDS`` takes the refund path as before.
        """
        decision = getattr(exc, "decision", None)
        if not isinstance(exc, GuardrailError) or decision is None or decision.allowed:
            return None
        rules = set(decision.rules or [decision.rule])
        if not rules or not rules <= WINDOW_RULES:
            return None
        if self.t.get_stage(f"publish:{job_id}") or self.t.get_stage(f"deliver:{job_id}"):
            return None
        now = time.time()
        held_since = min(
            (e["ts"] for e in self.t.list_events(job_id) if e.get("stage") == "spend_deferred"),
            default=now,
        )
        policy = self.guard.policy
        max_hold = getattr(policy, "max_hold_hours", MAX_HOLD_SECONDS // 3600) * 3600
        if now - held_since >= max_hold:
            return None
        retry_at = now + getattr(policy, "hold_retry_minutes", HOLD_RETRY_SECONDS // 60) * 60
        self.t.upsert_job(
            job_id,
            "paid_pending_fulfill",
            current_stage="spend_deferred",
            not_before=retry_at,
            error_reason=f"held for spend capacity: {decision.summary}",
        )
        return self._emit(
            stage="spend_deferred",
            job_id=job_id,
            rules=sorted(rules),
            reason=decision.summary,
            retry_at=retry_at,
            held_since=held_since,
        )

    def _refund_pending(self, job_id: str, reason: str = "refund outcome requires review") -> dict:
        with self.t.lock():
            row = self.t.get_job(job_id) or {}
            status = row.get("status")
            # A resolver may have committed after the caller observed pending.
            # Never overwrite that terminal state with a stale hold.
            if not self.t.pending_refunds(job_id) and self.t.job_refund_cents(job_id):
                return self._emit(
                    stage="booked",
                    job_id=job_id,
                    status=status if status in ("cancelled", "expired") else "failed",
                )
            if status not in ("cancelled", "expired"):
                status = "refund_pending"
                self.t.upsert_job(job_id, status, current_stage="refund", error_reason=reason)
        return self._emit(stage="refund_pending", job_id=job_id, status=status, reason=reason)

    def _unpaid(self, job_id: str, vendor: str, expected: int) -> tuple[int, int, int]:
        """``(booked, expected, still owed)`` for one vendor's resource charge on a job."""
        # Live adapters already booked their charges. Account only for the
        # remainder (offline/simulated resources), never use the existence of
        # one charge to skip an entire vendor.
        charges = self.t.entries_for_job(job_id, kind="expense", vendor=vendor)
        booked = sum(e.amount_cents for e in charges)
        # Quote resource usage is a conservative allowance. Live adapters settle
        # actual/ambiguous charges themselves; do not pay the unused quote
        # allowance a second time.
        if any(e.id.startswith("rs_") for e in charges):
            expected = booked
        return booked, expected, max(0, expected - booked)

    def _park_for_approval(
        self, job_id: str, resources: dict, vendor: str, amount: int, memo: str, decision
    ) -> dict:
        """Hold a paid job, fulfilment cached, until the operator decides.

        Every spend still owed above the threshold is requested at once, so one
        approval lets the whole job finish. Approval resumes the job at its spend
        stage; a denial makes the spend fail, which takes the refund path.
        """
        threshold = self.guard.policy.approval_threshold_cents or 0
        for other, owed in resources.items():
            _, _, other_amount = self._unpaid(job_id, other, owed)
            if other_amount > threshold:
                self.t.request_spend_approval(job_id, other, other_amount)
        pending = sum(
            row["amount_cents"]
            for row in self.t.list_spend_approvals("pending")
            if row["job_id"] == job_id
        )
        self.t.upsert_job(job_id, AWAITING_APPROVAL, current_stage="spend_approval")
        return self._emit(
            stage="spend_held",
            job_id=job_id,
            vendor=vendor,
            amount=amount,
            pending_cents=pending,
            memo=memo,
            rule=decision.rule,
            reason=decision.reason,
        )

    def _fulfill_and_book_locked(self, job: dict, q, paid: dict) -> dict:
        job_id = job["id"]
        payment_intent_id = paid.get("stripe_ref")
        paid_amount = paid.get("amount_cents", getattr(q, "price_cents", 0))
        self.t.upsert_job(job_id, "in_progress", current_stage="fulfill")

        try:
            if any(e.job_id == job_id for e in self.t.reserved_spends()):
                raise GuardrailError("unresolved provider charges; review required")
            fulfill_key = f"fulfill:{job_id}"
            fulfill_stage = self.t.get_stage(fulfill_key)
            if fulfill_stage and fulfill_stage["status"] == "completed":
                result = json.loads(fulfill_stage["result_json"] or "{}")
                if "resources_used" not in result:
                    raise GuardrailError(
                        "cached fulfillment lacks resource accounting; review required"
                    )
            else:
                if not q.resource_contract:
                    raise ValueError(
                        "legacy quote lacks a resource contract; requote before fulfilment"
                    )
                contract = ResourceContract(**q.resource_contract)
                budget = ResourceBudget(
                    contract,
                    persist=lambda limits, increments: self.t.reserve_job_resources(
                        job_id, limits, increments
                    ),
                )
                margin = getattr(q, "margin_cents", q.price_cents - q.est_cost_cents)
                with using_budget(budget), spending.scope(self.guard, job_id, margin):
                    result = service.fulfill(job)
                self.t.complete_stage(
                    job_id,
                    "fulfill",
                    fulfill_key,
                    {
                        "deliverable_path": result["deliverable_path"],
                        "tokens": result["tokens"],
                        "pdf_path": result.get("pdf_path"),
                        "resources_used": result.get("resources_used", []),
                        "actual_cost_cents": result.get("actual_cost_cents", 0),
                        "fulfillment_seconds": result.get("fulfillment_seconds", 0),
                        "tool_calls": getattr(result.get("tool_ctx"), "total_calls", 0),
                    },
                )
                _tctx = result.get("tool_ctx")
                if _tctx is not None and getattr(_tctx, "budget_exhausted", False):
                    self._emit(
                        stage="tool_budget_exhausted",
                        job_id=job_id,
                        tool_calls=_tctx.total_calls,
                        limit=tools.MAX_TOOL_CALLS,
                    )
            self._emit(
                stage="fulfilled",
                job_id=job_id,
                deliverable=result["deliverable_path"],
                tokens=result.get("tokens", 0),
            )

            score = result.get("quality")
            if score is not None:
                self.t.upsert_metrics(
                    job_id,
                    quality_score=score.score,
                    quality_grade=score.grade,
                    quality_flags=",".join(score.failures),
                )
                self._emit(
                    stage="quality_checked",
                    job_id=job_id,
                    score=score.score,
                    grade=score.grade,
                    failures=score.failures,
                    attempts=result.get("quality_attempts", 1),
                )

            job_margin = getattr(q, "margin_cents", q.price_cents - q.est_cost_cents)
            resources = {}
            for vendor, amount, memo in result.get("resources_used", []):
                if type(amount) is not int or amount < 0:
                    raise GuardrailError("invalid resource charge")
                resources[vendor] = resources.get(vendor, 0) + amount
            for vendor, expected in resources.items():
                if expected <= 0:
                    continue
                memo = f"Resources for {job_id}: {vendor}"
                spend_key = f"spend:{job_id}:{vendor}"
                with self.t.lock():
                    booked, expected, amount = self._unpaid(job_id, vendor, expected)
                    if amount:
                        decision = self.guard.evaluate(
                            amount, vendor, projected_job_margin_cents=job_margin, job_id=job_id
                        )
                        if not decision.allowed and decision.pending_approval:
                            return self._park_for_approval(
                                job_id, resources, vendor, amount, memo, decision
                            )
                        if not decision.allowed:
                            self.t.upsert_metrics(
                                job_id, block_rule=decision.rule, block_reason=decision.reason
                            )
                            self._emit(
                                stage="spend_blocked",
                                job_id=job_id,
                                vendor=vendor,
                                amount=amount,
                                memo=memo,
                                rule=decision.rule,
                                reason=decision.reason,
                                rules=decision.rules,
                                violations=[v.as_dict() for v in decision.violations],
                            )
                            raise GuardrailError(
                                f"spend to {vendor} of {amount}c rejected by guardrails: "
                                f"{decision.summary}",
                                decision,
                            )
                        pay = self.stripe.pay_vendor(vendor, amount, memo, job_id=job_id)
                        self.t.spend(
                            amount, memo, job_id=job_id, vendor=vendor, stripe_ref=pay["id"]
                        )
                        self._emit(
                            stage="spend", job_id=job_id, vendor=vendor, amount=amount, memo=memo
                        )
                    self.t.complete_stage(
                        job_id,
                        "spend",
                        spend_key,
                        {"vendor": vendor, "amount": max(booked, expected)},
                    )

            # Include conservative charges for failed/unknown live attempts,
            # which may not appear in the successful completion's usage report.
            result["actual_cost_cents"] = self.t.expense_aggregate(
                job_id=job_id, exclude_vendor=REFUND_VENDOR
            )
            cogs = service.reconcile_cogs(q, result)
            self.t.upsert_metrics(
                job_id,
                **{
                    k: v
                    for k, v in cogs.items()
                    if k
                    in (
                        "est_cost_cents",
                        "actual_cost_cents",
                        "est_margin_pct",
                        "actual_margin_pct",
                        "margin_drift_cents",
                        "fulfillment_seconds",
                        "tool_calls",
                    )
                },
            )
            self.t.upsert_metrics(job_id, refunded=0)
            self._emit(stage="cogs_reconciled", job_id=job_id, **cogs)
            if any(e.job_id == job_id for e in self.t.reserved_spends()):
                raise GuardrailError("unresolved provider charges; review required")
            # Once published, delivery errors require review, never an automatic
            # refund: the customer may already have retrieved the hosted brief.
            self.t.complete_stage(job_id, "publish", f"publish:{job_id}", {})
            deliver_key = f"deliver:{job_id}"
            deliver_stage = self.t.get_stage(deliver_key)
            if not (deliver_stage and deliver_stage["status"] == "completed"):
                hosted = delivery.hosted_brief_url(_base_url(), job_id)
                from pathlib import Path

                delivery.send_brief_email(
                    job.get("customer_email", "client@example.com"),
                    job_id,
                    Path(result["deliverable_path"]),
                    hosted,
                    pdf_path=Path(result["pdf_path"]) if result.get("pdf_path") else None,
                )
                self.t.complete_stage(job_id, "deliver", deliver_key, {"hosted_url": hosted})
                self.t.upsert_job(
                    job_id,
                    "in_progress",
                    deliverable_url=hosted,
                    current_stage="deliver",
                )
                self._emit(stage="delivered", job_id=job_id, url=hosted)

            self.t.upsert_job(job_id, "completed", current_stage="booked")
            pnl = self.t.job_pnl_cents(job_id)
            booked_event = self._emit(
                stage="booked",
                job_id=job_id,
                job_pnl=pnl,
                balance=self.t.balance_cents(),
                status="completed",
                actual_margin_pct=cogs["actual_margin_pct"],
            )
            try:
                from .receipt import build_receipt

                _job_row = self.t.get_job(job_id) or {}
                _full_job = {**_job_row, **job}
                receipt_text = build_receipt(_full_job, pnl, self.t.balance_cents())
                self._emit(stage="receipt_ready", job_id=job_id, receipt=receipt_text)
            except Exception:
                logging.getLogger("solvent.stages").warning(
                    "receipt failed for %s", job_id, exc_info=True
                )
            return booked_event
        except Exception as e:
            held = self._hold_for_capacity(job_id, e)
            if held is not None:
                return held
            reason = str(e)
            refund_key = f"refund:{job_id}:{payment_intent_id}"
            refund_booked = False
            published = self.t.get_stage(f"publish:{job_id}")
            delivered = self.t.get_stage(f"deliver:{job_id}")
            if published or delivered:
                self._emit(stage="delivery_review_required", job_id=job_id, reason=reason)
            if payment_intent_id and not (published or delivered):
                try:
                    # Fast path: already refunded (stage or ledger).
                    with self.t.lock():
                        refund_stage = self.t.get_stage(refund_key)
                        already = bool(refund_stage and refund_stage["status"] == "completed")
                        if already or self.t.job_refund_cents(job_id) > 0:
                            if not already:
                                self.t.complete_stage(
                                    job_id,
                                    "refund",
                                    refund_key,
                                    {"refund_id": "existing"},
                                )
                            refund_booked = True

                    if not refund_booked:
                        if not self.t.begin_refund(job_id, payment_intent_id, paid_amount):
                            return self._refund_pending(job_id)
                        # Stripe I/O outside the treasury lock; re-check before booking.
                        # Nano (and other non-Stripe) refs are not PaymentIntents —
                        # Stripe.refund with a block hash raises in live mode.
                        if str(payment_intent_id).startswith("pi_"):
                            refund = self.stripe.refund_payment(
                                payment_intent_id, paid_amount, job_id=job_id
                            )
                            if (
                                refund.get("status") != "succeeded"
                                or refund.get("amount_cents") != paid_amount
                                or refund.get("stripe_ref") != payment_intent_id
                                or not refund.get("id")
                            ):
                                raise ValueError("refund response does not confirm the full refund")
                            refund_id = refund["id"]
                        else:
                            refund_id = "ref_ledger_" + str(payment_intent_id)[:24]
                        self.t.complete_refund(job_id, payment_intent_id, refund_id)
                        refund_booked = True

                    self._emit(
                        stage="refunded",
                        job_id=job_id,
                        amount=paid_amount,
                        reason=reason,
                    )
                except Exception as refund_err:
                    reason = f"{reason}; refund outcome unresolved: {refund_err}"
                    return self._refund_pending(job_id, reason)
            if refund_booked:
                self.t.upsert_metrics(job_id, refunded=1)
            self.t.upsert_job(job_id, "failed", error_reason=reason, current_stage="failed")
            pnl = self.t.job_pnl_cents(job_id)
            booked_event = self._emit(
                stage="booked",
                job_id=job_id,
                job_pnl=pnl,
                balance=self.t.balance_cents(),
                status="failed",
            )
            if refund_booked:
                try:
                    from .receipt import build_refund_receipt

                    _job_row = self.t.get_job(job_id) or {}
                    _full_job = {**_job_row, **job, "error_reason": reason}
                    refund_receipt_text = build_refund_receipt(_full_job, paid_amount)
                    self._emit(
                        stage="refund_receipt_ready",
                        job_id=job_id,
                        receipt=refund_receipt_text,
                    )
                except Exception:
                    logging.getLogger("solvent.stages").warning(
                        "refund receipt failed for %s", job_id, exc_info=True
                    )
            return booked_event
