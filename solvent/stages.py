"""Idempotent job stage handlers for the SOLVENT money loop."""

from __future__ import annotations

import logging
import json
import time
from collections.abc import Callable
from dataclasses import asdict
from typing import Any

from . import delivery
from .guardrails import AWAITING_APPROVAL, Guardrails
from .intake import decline_reason, screen_job
from .products import UnknownProduct, apply_product
from .observability import log_event
from .pricing import PricingPolicy, quote
from .security import SOLVENTSecurityError, sanitise_job
from .stages_fulfill import _FulfillStagesMixin
from .stages_payment import _base_url, _PaymentStagesMixin  # noqa: F401 — _base_url re-exported
from .stripe_client import StripeClient
from .treasury import Treasury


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


class StageRunner(_PaymentStagesMixin, _FulfillStagesMixin):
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

    def advance_job(self, job_id: str, *, fulfil: bool = True) -> dict:
        """Resume a job from its current DB state.

        ``fulfil=False`` stops once the payment is confirmed and booked, leaving
        the job ``paid_pending_fulfill`` for a later call (or the worker) to
        fulfil: the Stripe webhook books payment within the request and
        fulfils after replying.
        """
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
            if paid.get("stage") == "payment_pending" or not fulfil:
                return paid
            return self._stage_fulfill_and_book(job, quote_obj, paid)
        if status in ("in_progress", "paid_pending_fulfill"):
            if not fulfil:
                return {"stage": status, "job_id": job_id}
            from .pricing import Quote

            quote_obj = Quote(**{k: q_data[k] for k in q_data if k in Quote.__dataclass_fields__})
            paid = {"stripe_ref": None, "amount_cents": q_data.get("price_cents")}
            for e in self.t.entries_for_job(job_id, kind="revenue")[:1]:
                paid["stripe_ref"] = e.stripe_ref
                paid["amount_cents"] = e.amount_cents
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
            for e in self.t.entries_for_job(job_id, kind="revenue")[:1]:
                paid["stripe_ref"] = e.stripe_ref
                paid["amount_cents"] = e.amount_cents
            # Clear previous failed stage records so fulfill runs fresh
            return self._stage_fulfill_and_book(job, quote_obj, paid)

        # Failed before payment — restart from quote
        return self.run_job(job)
