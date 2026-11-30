"""Checkout and payment confirmation stages, and webhook-paid jobs.

A mixin of :class:`solvent.stages.StageRunner`, split out of ``stages.py``
without behaviour changes. Methods rely on the runner's ``t``, ``guard``,
``stripe``, ``pricing`` and ``_emit``.
"""

from __future__ import annotations

import json
import os

from . import delivery
from .pricing import quote


def _base_url() -> str:
    return os.environ.get("SOLVENT_BASE_URL", "http://127.0.0.1:8787").rstrip("/")


class _PaymentStagesMixin:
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
