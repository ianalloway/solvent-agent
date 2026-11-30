"""Idempotent job stage handlers for the SOLVENT money loop."""

from __future__ import annotations

import logging
import json
import os
import time
from collections.abc import Callable
from dataclasses import asdict
from typing import Any

from . import delivery, service, spending, tools
from .guardrails import AWAITING_APPROVAL, GuardrailError, Guardrails
from .intake import decline_reason, screen_job
from .products import UnknownProduct, apply_product
from .observability import log_event
from .pricing import PricingPolicy, quote
from .resource_budget import ResourceBudget, ResourceContract, using_budget
from .security import SOLVENTSecurityError, sanitise_job
from .stripe_client import StripeClient
from .treasury import REFUND_VENDOR, Treasury


def _base_url() -> str:
    return os.environ.get("SOLVENT_BASE_URL", "http://127.0.0.1:8787").rstrip("/")


def _job_id_of(submitted: Any, validated: dict | None) -> str:
    """The best job id available for an event, even when validation failed."""
    for candidate in (validated, submitted):
        if isinstance(candidate, dict):
            job_id = candidate.get("id")
            if isinstance(job_id, str) and delivery.is_safe_job_id(job_id):
                return job_id
    return "unknown"


def _coerce_job(job: Any) -> tuple[dict | None, str | None, str | None]:
    """Field validation with no side effects.

    Returns ``(coerced_job, error, recorded_reason)``; ``recorded_reason`` is
    what the worker path stores on the job row for that error, or ``None`` when
    the error has never been recorded.
    """
    if not isinstance(job, dict):
        return None, "job must be a dictionary", None
    job_id = job.get("id")
    if not job_id or not isinstance(job_id, str) or not delivery.is_safe_job_id(job_id):
        return None, "missing or invalid job ID", None
    try:
        job = dict(job)
        sanitise_job(job)
    except SOLVENTSecurityError as exc:
        logging.getLogger(__name__).warning("job failed security checks: %s", exc)
        # Client-facing reason stays generic; details stay in the server log.
        return None, "security violation", "security violation"

    # A job may name a product instead of pricing itself; the product fills in
    # the scope and list price, and everything below validates it as normal.
    try:
        job = apply_product(job)
    except UnknownProduct as exc:
        logging.getLogger(__name__).info("job named unknown product: %s", exc)
        return None, "unknown product", "unknown product"

    topic = job.get("topic")
    if not topic or not isinstance(topic, str) or not topic.strip():
        return None, "missing or blank topic", "missing or blank topic"

    budget_cents = job.get("budget_cents")
    if budget_cents is None:
        return None, "missing budget_cents", "missing budget_cents"
    try:
        budget_cents = int(float(budget_cents))
    except (ValueError, TypeError):
        return None, "budget_cents must be a valid numeric value", "budget_cents must be numeric"
    if budget_cents < 0 or budget_cents > 1_000_000:
        return None, "invalid budget", "invalid budget"
    job["budget_cents"] = budget_cents

    for param, default_val in [
        ("est_tokens", 8_000),
        ("market_data_calls", 2),
        ("web_search_calls", 6),
    ]:
        val = job.get(param)
        if val is None:
            val = default_val
        try:
            val = int(float(val))
        except (ValueError, TypeError):
            return None, f"{param} must be a valid numeric value", None
        if val < 0:
            return None, f"{param} cannot be negative", None
        if param == "est_tokens" and val > 100_000:
            return None, "est_tokens exceeds maximum limit", None
        if param in ("market_data_calls", "web_search_calls") and val > 50:
            return None, f"{param} exceeds maximum limit", None
        job[param] = val

    job.setdefault("customer_email", "client@example.com")
    return job, None, None


def coerce_job(job: Any) -> tuple[dict | None, str | None]:
    """Validate and normalise a submitted job without writing anything."""
    coerced, err, _recorded = _coerce_job(job)
    return coerced, err


def screen_and_record(job: dict, treasury: Treasury) -> tuple[dict | None, str | None]:
    """Run the intake screen on a coerced job and record the outcome on its row."""
    job_id = job["id"]
    # Commercial screen: duplicates, bursts, oversized orders, unreachable
    # customers. Runs before pricing, so a screened-out job costs nothing.
    screen = screen_job(job, treasury)
    if not screen.allowed:
        reason = decline_reason(screen)
        treasury.upsert_job(
            job_id,
            "failed",
            topic=job["topic"],
            budget_cents=job["budget_cents"],
            customer_email=job["customer_email"],
            error_reason=reason,
        )
        treasury.upsert_metrics(job_id, decline_reason=reason)
        return None, reason

    treasury.upsert_job(
        job_id,
        "pending_quote",
        topic=job["topic"],
        budget_cents=job["budget_cents"],
        customer_email=job["customer_email"],
        est_tokens=job["est_tokens"],
        market_data_calls=job["market_data_calls"],
        web_search_calls=job["web_search_calls"],
        job_payload_json=job,
        job_owner_session_id=job.get("job_owner_session_id"),
    )
    return job, None


def validate_and_coerce_job(job: dict, treasury: Treasury) -> tuple[dict | None, str | None]:
    """Return (coerced_job, error_reason), recording failures on the job row."""
    coerced, err, recorded = _coerce_job(job)
    if err:
        if recorded is not None:
            treasury.upsert_job(job["id"], "failed", error_reason=recorded)
        return None, err
    assert coerced is not None
    return screen_and_record(coerced, treasury)


class StageRunner:
    """Runs idempotent stages for a single job."""

    def __init__(
        self,
        treasury: Treasury,
        guard: Guardrails,
        stripe: StripeClient,
        pricing: PricingPolicy | None = None,
        on_event: Callable | None = None,
        *,
        sync_payment: bool = True,
        render_dashboard: bool = True,
    ):
        self.t = treasury
        self.guard = guard
        self.stripe = stripe
        self.pricing = pricing or PricingPolicy()
        self.on_event = on_event
        self.sync_payment = sync_payment
        self.render_dashboard = render_dashboard

    def _emit(self, **event):
        if "ts" not in event:
            event["ts"] = time.time()
        if event.get("stage") == "booked":
            # Every early terminal return uses the same dashboard event schema.
            event.setdefault("job_pnl", self.t.job_pnl_cents(event["job_id"]))
            event.setdefault("balance", self.t.balance_cents())
        if self.on_event:
            self.on_event(event)
        try:
            from .gateway import handle_job_event

            handle_job_event(event)
        except Exception:
            logging.getLogger(__name__).warning(
                "job notification failed for %s", event.get("job_id"), exc_info=True
            )
        try:
            from .push import publish_job_event

            publish_job_event(self.t, event)
        except Exception:
            logging.getLogger(__name__).warning(
                "operator push failed for %s", event.get("job_id"), exc_info=True
            )
        log_event(
            self.t,
            job_id=event.get("job_id", ""),
            stage=event.get("stage", ""),
            stripe_ref=event.get("payment_intent") or event.get("stripe_ref"),
            margin_est=event.get("margin_pct"),
            margin_actual=event.get("actual_margin_pct"),
            simulated=event.get("simulated"),
            **{
                k: v
                for k, v in event.items()
                if k
                not in (
                    "job_id",
                    "stage",
                    "simulated",
                    "payment_intent",
                    "stripe_ref",
                    "margin_pct",
                    "actual_margin_pct",
                )
            },
        )
        if self.render_dashboard:
            try:
                from . import dashboard

                dashboard.render(self.t.snapshot(), [])
            except Exception:
                logging.getLogger(__name__).debug("dashboard render failed", exc_info=True)
        return event

    def _retired_payment(self, job_id: str) -> dict:
        # Do not mutate financial records or advertise a stale payment URI.
        return {
            "stage": "payment_pending",
            "job_id": job_id,
            "rail": "nano",
            "reason": "Nano payment rail has been removed; reconcile this historical job manually",
        }

    def run_job(self, job: dict) -> dict:
        if isinstance(job, dict) and isinstance(job.get("id"), str):
            if self.t.is_legacy_nano_job(job["id"]):
                return self._retired_payment(job["id"])
            if (self.t.get_job(job["id"]) or {}).get("status") == "cancelled":
                return self._emit(stage="booked", job_id=job["id"], status="cancelled")
            if (
                self.t.pending_refunds(job["id"])
                or (self.t.get_job(job["id"]) or {}).get("status") == "refund_pending"
            ):
                return self._refund_pending(job["id"])
        validated, err = validate_and_coerce_job(job, self.t)
        if err:
            # Validation and intake failures still belong to the job that was
            # submitted, so the decline is traceable in its own event log.
            return self._emit(stage="declined", job_id=_job_id_of(job, validated), reason=err)
        assert validated is not None

        q = self._stage_quote(validated)
        if q.get("stage") == "declined" or not q.get("accept"):
            return q

        quote_obj = q.get("_quote") or quote(validated, self.pricing)
        checkout = self._stage_checkout(validated, q)
        if checkout.get("stage") == "payment_pending" or checkout.get("status") == "cancelled":
            return checkout

        paid = self._stage_paid(validated, checkout, quote_obj)
        if paid.get("stage") == "payment_pending":
            return paid

        return self._stage_fulfill_and_book(validated, quote_obj, paid)

    def advance_job(self, job_id: str) -> dict:
        """Resume a job from its current DB state."""
        if self.t.is_legacy_nano_job(job_id):
            return self._retired_payment(job_id)
        if self.t.pending_refunds(job_id):
            return self._refund_pending(job_id)
        row = self.t.get_job(job_id)
        if not row:
            return self._emit(stage="declined", job_id=job_id, reason="job not found")
        status = row.get("status", "")
        # Closed jobs must never fall through to run_job() and reopen payment.
        # Cancellation is terminal even when payment or a stale worker arrives.
        if status == "refund_pending":
            return self._refund_pending(job_id)
        if status in ("completed", "failed", "expired", "cancelled"):
            return self._emit(
                stage="booked",
                job_id=job_id,
                status=status,
                job_pnl=self.t.job_pnl_cents(job_id),
                balance=self.t.balance_cents(),
            )
        # Parked on a held spend: only an operator decision moves it on.
        if status == AWAITING_APPROVAL:
            return self._emit(stage=AWAITING_APPROVAL, job_id=job_id)
        payload = row.get("job_payload_json")
        if isinstance(payload, str):
            job = json.loads(payload)
        else:
            job = {
                "id": job_id,
                "topic": row.get("topic"),
                "budget_cents": row.get("budget_cents"),
                "customer_email": row.get("customer_email"),
                "est_tokens": row.get("est_tokens"),
                "market_data_calls": row.get("market_data_calls"),
                "web_search_calls": row.get("web_search_calls"),
            }
        if status == "pending_quote" or not row.get("quote_json"):
            return self.run_job(job)
        q_data = json.loads(row["quote_json"])
        if status == "awaiting_payment":
            checkout = {
                "session_id": row.get("checkout_session_id"),
                "url": row.get("checkout_url"),
                "amount_cents": q_data.get("price_cents"),
            }
            stored = self.t.get_checkout(job_id) or {}
            checkout["rail"] = stored.get("rail") or "stripe"
            from .pricing import Quote

            quote_obj = Quote(**{k: q_data[k] for k in q_data if k in Quote.__dataclass_fields__})
            paid = self._stage_paid(job, checkout, quote_obj)
            if paid.get("stage") == "payment_pending":
                return paid
            return self._stage_fulfill_and_book(job, quote_obj, paid)
        if status in ("in_progress", "paid_pending_fulfill"):
            from .pricing import Quote

            quote_obj = Quote(**{k: q_data[k] for k in q_data if k in Quote.__dataclass_fields__})
            paid = {"stripe_ref": None, "amount_cents": q_data.get("price_cents")}
            rev = self.t.entries
            for e in rev:
                if e.job_id == job_id and e.kind == "revenue":
                    paid["stripe_ref"] = e.stripe_ref
                    paid["amount_cents"] = e.amount_cents
                    break
            return self._stage_fulfill_and_book(job, quote_obj, paid)
        return self.run_job(job)

    def _stage_quote(self, job: dict) -> dict:
        job_id = job["id"]
        if (self.t.get_job(job_id) or {}).get("status") == "cancelled":
            return self._emit(stage="booked", job_id=job_id, status="cancelled")
        key = f"quote:{job_id}"
        cached = self.t.get_stage(key)
        if cached and cached["status"] == "completed":
            data = json.loads(cached["result_json"] or "{}")
            emitted = self._emit(stage="quote", job_id=job_id, **data)
            row = self.t.get_job(job_id)
            if data.get("accept") and row and row.get("quote_json"):
                from .pricing import Quote

                return {**emitted, "_quote": Quote(**json.loads(row["quote_json"]))}
            return emitted

        q = quote(job, self.pricing)
        result = {
            "price": q.price_cents,
            "est_cost": q.est_cost_cents,
            "margin_pct": q.margin_pct,
            "accept": q.accept,
            "reason": q.reason,
        }
        if q.counter_offer:
            result["counter_offer"] = q.counter_offer
        self.t.complete_stage(job_id, "quote", key, result, payload={"job_id": job_id})
        self.t.upsert_job(
            job_id,
            "pending_quote" if q.accept else "failed",
            quote_json=json.dumps(asdict(q)),
        )
        self._emit(stage="quote", job_id=job_id, title=job["topic"], **result)
        if not q.accept:
            self.t.upsert_job(job_id, "failed", error_reason=q.reason)
            self.t.upsert_metrics(job_id, decline_reason=q.reason, est_cost_cents=q.est_cost_cents)
            declined = self._emit(stage="declined", job_id=job_id, reason=q.reason)
            # A decline is a negotiating position, not a dead end: tell the
            # customer the price (or the scope) the agent *would* say yes to.
            if q.counter_offer:
                self._emit(stage="counter_offer", job_id=job_id, **q.counter_offer)
            return declined

        with self.t.lock():
            if (
                self.guard._spent_last_24h() + q.est_cost_cents
                > self.guard.policy.daily_budget_cents
            ):
                reason = "fulfilment cost would exceed 24h spend budget limit"
                self.t.upsert_job(job_id, "failed", error_reason=reason)
                return self._emit(stage="declined", job_id=job_id, reason=reason)
            projected = self.t.balance_cents() + q.price_cents - q.est_cost_cents
            if projected < self.guard.policy.min_reserve_cents:
                reason = "fulfilment would breach minimum cash reserve limit"
                self.t.upsert_job(job_id, "failed", error_reason=reason)
                return self._emit(stage="declined", job_id=job_id, reason=reason)
        return {**result, "accept": True, "_quote": q}

    def _stage_checkout(self, job: dict, q_result: dict) -> dict:
        job_id = job["id"]
        if self.t.is_legacy_nano_job(job_id):
            return self._retired_payment(job_id)
        if (self.t.get_job(job_id) or {}).get("status") == "cancelled":
            return self._emit(stage="booked", job_id=job_id, status="cancelled")
        q = q_result.get("_quote") or quote(job, self.pricing)
        key = f"checkout:{job_id}"
        cached = self.t.get_stage(key)
        if cached and cached["status"] == "completed":
            return json.loads(cached["result_json"] or "{}")

        self.t.upsert_job(job_id, "awaiting_payment", current_stage="checkout")

        base = _base_url()
        success = delivery.hosted_brief_url(base, job_id)
        cancel = f"{base}/jobs/{job_id}?cancelled=1"

        session = self.stripe.create_checkout_session(
            job_id=job_id,
            amount_cents=q.price_cents,
            customer_email=job.get("customer_email", "client@example.com"),
            name=f"Research brief: {job['topic'][:60]}",
            success_url=success + "&paid=1",
            cancel_url=cancel,
        )
        result = {
            "session_id": session["id"],
            "url": session["url"],
            "amount_cents": q.price_cents,
            "rail": "stripe",
            "simulated": session.get("simulated", False),
        }
        self.t.complete_stage(job_id, "checkout", key, result)
        self.t.upsert_checkout(job_id, session["id"], session["url"], "open", rail="stripe")
        self.t.upsert_job(
            job_id,
            "awaiting_payment",
            checkout_session_id=session["id"],
            checkout_url=session["url"],
            current_stage="awaiting_payment",
        )
        self._emit(
            stage="invoice",
            job_id=job_id,
            url=session["url"],
            amount=q.price_cents,
            rail="stripe",
            simulated=result["simulated"],
        )
        return result

    def _persist_paid_state(self, job_id: str, checkout: dict, key: str, result: dict) -> None:
        """Repair payment projections from committed revenue, under the treasury lock."""
        rail = result["rail"]
        session_id = (
            result.get("checkout_session_id")
            or checkout.get("session_id")
            or checkout.get("id", "")
        )
        self.t.complete_stage(job_id, "paid", key, result)
        self.t.upsert_checkout(job_id, session_id, checkout.get("url", ""), "paid", rail=rail)
        # Publish the new job state last. An interruption before this point can
        # be repaired by the revenue fast path without charging again.
        current = self.t.get_job(job_id) or {}
        if current.get("status") not in (
            "expired",
            "failed",
            "completed",
            "in_progress",
            "cancelled",
            "refund_pending",
        ):
            self.t.upsert_job(job_id, "paid_pending_fulfill", current_stage="paid")

    def _stage_paid(self, job: dict, checkout: dict, q) -> dict:
        job_id = job["id"]
        if self.t.is_legacy_nano_job(job_id) or checkout.get("rail") == "nano":
            return self._retired_payment(job_id)
        session_id = checkout.get("session_id") or checkout.get("id", "")
        key = f"paid:{job_id}:{session_id}"
        rail = checkout.get("rail")
        if not rail:
            stored = self.t.get_checkout(job_id) or {}
            rail = stored.get("rail") or "stripe"

        with self.t.lock():
            if self.t.job_has_revenue(job_id):
                for entry in self.t.entries:
                    if entry.job_id == job_id and entry.kind == "revenue":
                        result = {
                            "paid": True,
                            "rail": rail,
                            "stripe_ref": entry.stripe_ref,
                            "payment_ref": entry.resolved_payment_ref(),
                            "checkout_session_id": entry.stripe_session_id or session_id,
                            "amount_cents": entry.amount_cents,
                        }
                        self._persist_paid_state(job_id, checkout, key, result)
                        return result

        link = {
            "id": session_id,
            "url": checkout.get("url"),
            "amount_cents": checkout.get("amount_cents", getattr(q, "price_cents", 0)),
            "simulated": checkout.get("simulated", False),
            "job_id": job_id,
        }
        if self.sync_payment:
            payment = self.stripe.confirm_payment(link, job_id=job_id)
        else:
            payment = self.stripe.get_cached_payment(job_id) or {
                "paid": False,
                "reason": "awaiting webhook",
            }
            # Production serve uses the webhook cache; apply the same
            # amount/currency/PI/session checks as sync confirm/poll.
            if payment.get("paid"):
                payment = self.stripe.accept_cached_payment(payment, link)

        if not payment.get("paid"):
            reason = payment.get("reason", "payment not received")
            with self.t.lock():
                row = self.t.get_job(job_id) or {}
                if row.get("status") == "awaiting_payment" and not self.t.job_has_revenue(job_id):
                    self.t.upsert_job(job_id, "awaiting_payment", error_reason=reason)
            return self._emit(
                stage="payment_pending",
                job_id=job_id,
                reason=reason,
                url=checkout.get("url"),
                rail=rail,
            )

        payment_ref = payment.get("payment_ref") or payment.get("stripe_ref")
        with self.t.lock():
            # Terminal jobs never fulfill. Quarantine a verified late Stripe
            # payment instead of silently discarding the customer's money.
            job_row = self.t.get_job(job_id) or {}
            if job_row.get("status") in ("expired", "cancelled", "failed", "completed"):
                if rail == "stripe" and job_row.get("status") != "completed":
                    self._hold_terminal_payment(job_id, payment)
                return self._emit(
                    stage="payment_pending",
                    job_id=job_id,
                    reason=f"job is {job_row.get('status')}; fulfillment prohibited",
                    url=checkout.get("url"),
                    rail=rail,
                    status=job_row.get("status"),
                )
            # Re-check under the lock: a concurrent webhook/worker may have
            # booked this payment between the fast-path check above and here.
            if self.t.job_has_revenue(job_id):
                for e in self.t.entries:
                    if e.job_id == job_id and e.kind == "revenue":
                        result = {
                            "paid": True,
                            "rail": rail,
                            "stripe_ref": e.stripe_ref,
                            "payment_ref": e.payment_ref or e.stripe_ref,
                            "checkout_session_id": e.stripe_session_id or session_id,
                            "amount_cents": e.amount_cents,
                        }
                        self._persist_paid_state(job_id, checkout, key, result)
                        return result
            self.t.earn(
                payment["amount_cents"],
                f"Payment for {job_id}",
                job_id=job_id,
                stripe_ref=payment.get("stripe_ref") or payment_ref,
                payment_ref=payment_ref,
                stripe_session_id=payment.get("checkout_session_id") or session_id,
                stripe_link_id=payment.get("payment_link_id"),
            )
            result = {
                "paid": True,
                "rail": rail,
                "stripe_ref": payment.get("stripe_ref") or payment_ref,
                "payment_ref": payment_ref,
                "checkout_session_id": payment.get("checkout_session_id") or session_id,
                "amount_cents": payment["amount_cents"],
            }
            self._persist_paid_state(job_id, checkout, key, result)
        self._emit(
            stage="paid",
            job_id=job_id,
            amount=payment["amount_cents"],
            payment_intent=payment_ref,
            payment_ref=payment_ref,
            checkout_session=payment.get("checkout_session_id") or session_id,
            rail=rail,
        )
        return result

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
        charges = [
            e
            for e in self.t.entries
            if e.kind == "expense" and e.job_id == job_id and e.vendor == vendor
        ]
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
            result["actual_cost_cents"] = sum(
                e.amount_cents
                for e in self.t.entries
                if e.kind == "expense" and e.job_id == job_id and e.vendor != REFUND_VENDOR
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
                logging.getLogger(__name__).warning("receipt failed for %s", job_id, exc_info=True)
            return booked_event
        except Exception as e:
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
                    logging.getLogger(__name__).warning(
                        "refund receipt failed for %s", job_id, exc_info=True
                    )
            return booked_event

    def _hold_terminal_payment(self, job_id: str, payment: dict) -> dict:
        self.t.hold_late_payment(job_id, payment)
        status = (self.t.get_job(job_id) or {}).get("status")
        pending = bool(self.t.pending_refunds(job_id))
        return self._emit(
            stage="refund_pending" if pending else "booked",
            job_id=job_id,
            status=status,
            reason=(
                f"payment received after {status}; refund requires review"
                if pending
                else "refund already confirmed"
                if self.t.job_refund_cents(job_id)
                else "payment already booked; retain the existing recovery path"
            ),
            job_pnl=self.t.job_pnl_cents(job_id),
            balance=self.t.balance_cents(),
        )

    def handle_webhook_payment(self, payment: dict) -> dict | None:
        """Apply a verified payment, or quarantine a late terminal-job payment."""
        job_id = payment.get("job_id")
        if not job_id:
            return None
        if self.t.is_legacy_nano_job(job_id):
            return self._retired_payment(job_id)
        with self.t.lock():
            row = self.t.get_job(job_id)
            if not row:
                return None
            if row.get("status") in ("expired", "cancelled", "failed"):
                # Validate before booking even when fulfillment is prohibited.
                # Preserve the original session on expiry for this comparison.
                checkout = self.t.get_checkout(job_id) or {}
                q_data = json.loads(row.get("quote_json") or "{}")
                session_id = row.get("checkout_session_id") or checkout.get("session_id")
                amount = q_data.get("price_cents")
                if not session_id or type(amount) is not int or amount <= 0:
                    return None
                verified = self.stripe.accept_cached_payment(
                    payment,
                    {
                        "id": session_id,
                        "amount_cents": amount,
                        "job_id": job_id,
                    },
                )
                if not verified.get("paid"):
                    return self._emit(
                        stage="payment_pending",
                        job_id=job_id,
                        reason=verified.get("reason"),
                        status=row["status"],
                    )
                return self._hold_terminal_payment(job_id, verified)
        return self.advance_job(job_id)

    def retry_job(self, job_id: str) -> dict:
        """Retry a failed or payment_pending job, restarting from the appropriate stage.

        Rules:
        - Only ``failed`` or ``payment_pending`` (awaiting_payment) jobs may be retried.
        - Increments ``retry_count``; raises ValueError if the cap of 3 is exceeded.
        - ``payment_pending`` jobs resume from ``_stage_checkout`` (reuses the existing link).
        - ``failed`` pre-payment jobs restart from the quote stage.
        - ``failed`` post-payment jobs re-run ``_stage_fulfill_and_book`` only (no re-charge).
        - ``failed`` jobs whose payment was refunded refuse retry (no free re-fulfill).
        """
        MAX_RETRIES = 3

        if self.t.is_legacy_nano_job(job_id):
            raise ValueError(self._retired_payment(job_id)["reason"])

        if self.t.pending_refunds(job_id):
            raise ValueError(f"Job {job_id!r} has an unresolved refund; reconcile before retrying")

        row = self.t.get_job(job_id)
        if not row:
            raise ValueError(f"Job {job_id!r} not found")

        status = row.get("status", "")
        if status not in ("failed", "awaiting_payment"):
            raise ValueError(
                f"Job {job_id!r} cannot be retried: status is {status!r} "
                "(only 'failed' or 'awaiting_payment'/'payment_pending' jobs are retryable)"
            )

        # Refuse before burning a retry slot: refunded payments must not unlock
        # free re-fulfillment (revenue row alone is not enough).
        if status == "failed":
            net_paid = self.t.job_net_paid_cents(job_id)
            if self.t.job_has_revenue(job_id) and net_paid <= 0:
                raise ValueError(
                    f"Job {job_id!r} was refunded; collect a new payment "
                    "(or open a new job) before retrying fulfillment"
                )

        new_count = self.t.increment_retry_count(job_id)
        if new_count > MAX_RETRIES:
            raise ValueError(f"Job {job_id!r} has exceeded the maximum retry limit ({MAX_RETRIES})")

        self._emit(
            stage="retry_started",
            job_id=job_id,
            retry_count=new_count,
            previous_status=status,
        )

        # Reconstruct the job payload
        payload = row.get("job_payload_json")
        if isinstance(payload, str):
            job = json.loads(payload)
        else:
            job = {
                "id": job_id,
                "topic": row.get("topic"),
                "budget_cents": row.get("budget_cents"),
                "customer_email": row.get("customer_email"),
                "est_tokens": row.get("est_tokens"),
                "market_data_calls": row.get("market_data_calls"),
                "web_search_calls": row.get("web_search_calls"),
            }

        # --- payment_pending: resume from checkout (reuse existing payment link) ---
        if status == "awaiting_payment":
            checkout = {
                "session_id": row.get("checkout_session_id"),
                "url": row.get("checkout_url"),
                "amount_cents": row.get("budget_cents"),
            }
            q_data = json.loads(row["quote_json"]) if row.get("quote_json") else {}
            if q_data:
                checkout["amount_cents"] = q_data.get("price_cents", checkout["amount_cents"])
            stored = self.t.get_checkout(job_id) or {}
            checkout["rail"] = stored.get("rail") or "stripe"
            from .pricing import Quote

            quote_obj: Quote | None = None
            if q_data and all(k in q_data for k in Quote.__dataclass_fields__):
                quote_obj = Quote(
                    **{k: q_data[k] for k in q_data if k in Quote.__dataclass_fields__}
                )
            else:
                quote_obj = self._stage_quote(job).get("_quote")
                if quote_obj is None:
                    return self._emit(
                        stage="declined",
                        job_id=job_id,
                        reason="quote failed during retry",
                    )
            paid = self._stage_paid(job, checkout, quote_obj)
            if paid.get("stage") == "payment_pending":
                return paid
            return self._stage_fulfill_and_book(job, quote_obj, paid)

        # --- failed job: determine which stage failed ---
        # Net of customer refunds (refunded jobs are refused above).
        if self.t.job_net_paid_cents(job_id) > 0:
            # Payment still held — only re-run fulfillment (no re-charge)
            q_data = json.loads(row["quote_json"]) if row.get("quote_json") else {}
            from .pricing import Quote

            if q_data and all(k in q_data for k in Quote.__dataclass_fields__):
                quote_obj = Quote(
                    **{k: q_data[k] for k in q_data if k in Quote.__dataclass_fields__}
                )
            else:
                from .pricing import quote as _quote

                quote_obj = _quote(job, self.pricing)
            paid = {"stripe_ref": None, "amount_cents": q_data.get("price_cents", 0)}
            for e in self.t.entries:
                if e.job_id == job_id and e.kind == "revenue":
                    paid["stripe_ref"] = e.stripe_ref
                    paid["amount_cents"] = e.amount_cents
                    break
            # Clear previous failed stage records so fulfill runs fresh
            return self._stage_fulfill_and_book(job, quote_obj, paid)

        # Failed before payment — restart from quote
        return self.run_job(job)
