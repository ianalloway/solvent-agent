"""
stripe_client.py — SOLVENT's two-sided money interface (the Stripe Skills layer).

EARN side: when a customer commissions a report, SOLVENT creates a real Stripe
Payment Link (test mode) and sends it to the customer to pay.

SPEND side: when SOLVENT needs a resource (Nemotron inference, market data, a
SaaS subscription), it pays the vendor via Stripe Issuing (test mode) when
available, or records a simulated transaction for demos.

Safety: STRIPE_API_KEY must be a TEST key (sk_test_...). The client refuses to
run against a live key. With no key at all it uses a built-in simulator so the
agent runs end-to-end for a demo.
"""

from __future__ import annotations

import json
import logging
import os
import time
import uuid

from . import _filelock
from .money import require_cents
from .paths import config_path
from .security import (
    WebhookAuthError,
    check_event_replay,
    validate_catalog_schema,
    validate_email,
    validate_stripe_key,
    verify_webhook_signature,
)

try:
    import stripe  # type: ignore

    _HAS_STRIPE = True
except Exception:
    stripe = None  # type: ignore
    _HAS_STRIPE = False

logger = logging.getLogger(__name__)


def _event_to_dict(event) -> dict:
    """Plain-dict view of a Stripe event.

    Newer stripe-python releases return a ``StripeObject`` that is not a dict
    (``event.get`` raises), older ones return a dict subclass.
    """
    if type(event) is dict:
        return event
    for name in ("to_dict_recursive", "to_dict"):
        fn = getattr(event, name, None)
        if callable(fn):
            return fn()
    return dict(event)


PRODUCT_NAME = "SOLVENT Research Brief"
DEFAULT_POLL_INTERVAL = 2.0
DEFAULT_POLL_TIMEOUT = 120.0


class StripeClient:
    def __init__(self):
        self.key = os.environ.get("STRIPE_API_KEY", "")
        self.live = False
        if os.environ.get("SOLVENT_FORCE_STRIPE_SIMULATE", "").strip() in (
            "1",
            "true",
            "yes",
        ):
            self.key = ""
        self.webhook_secret = os.environ.get("STRIPE_WEBHOOK_SECRET", "").strip()
        self.poll_timeout = float(
            os.environ.get("STRIPE_PAYMENT_POLL_TIMEOUT", DEFAULT_POLL_TIMEOUT)
        )
        self.poll_interval = float(
            os.environ.get("STRIPE_PAYMENT_POLL_INTERVAL", DEFAULT_POLL_INTERVAL)
        )
        self._catalog: dict | None = None
        self._webhook_payments: dict[str, dict] = {}
        self._issuing_available: bool | None = None
        if self.key:
            # AUTH — validate key prefix; live keys refused unconditionally
            try:
                validate_stripe_key(self.key)
            except Exception as exc:
                raise RuntimeError(str(exc)) from exc
            if not _HAS_STRIPE:
                raise RuntimeError(
                    "STRIPE_API_KEY set but the `stripe` package is not installed. "
                    "Run: pip install stripe"
                )
            stripe.api_key = self.key
            self.live = True
        self._load_webhook_cache()

    # ---- catalog ----------------------------------------------------
    def _load_catalog(self) -> dict:
        if self._catalog is not None:
            return self._catalog
        catalog_path = config_path("stripe_catalog.json")
        if catalog_path.is_file():
            try:
                raw = json.loads(catalog_path.read_text(encoding="utf-8"))
                # DATA PROTECTION — strip unknown / malformed keys before trusting
                self._catalog = validate_catalog_schema(raw)
            except (json.JSONDecodeError, OSError):
                self._catalog = {}
        else:
            self._catalog = {}
        return self._catalog

    def _save_catalog(self) -> None:
        if self._catalog is None:
            return
        catalog_path = config_path("stripe_catalog.json")
        catalog_path.parent.mkdir(parents=True, exist_ok=True)
        catalog_path.write_text(json.dumps(self._catalog, indent=2) + "\n", encoding="utf-8")

    def _get_or_create_product(self) -> str:
        catalog = self._load_catalog()
        if catalog.get("product_id"):
            return catalog["product_id"]
        product = stripe.Product.create(name=PRODUCT_NAME, metadata={"agent": "SOLVENT"})
        catalog["product_id"] = product.id
        catalog.setdefault("prices", {})
        self._save_catalog()
        return product.id

    def _get_or_create_price(self, amount_cents: int) -> str:
        catalog = self._load_catalog()
        key = str(require_cents(amount_cents))
        prices = catalog.setdefault("prices", {})
        if prices.get(key):
            return prices[key]
        product_id = self._get_or_create_product()
        price = stripe.Price.create(
            currency="usd",
            unit_amount=amount_cents,
            product=product_id,
        )
        prices[key] = price.id
        self._save_catalog()
        return price.id

    # ---- webhook cache ----------------------------------------------
    def _load_webhook_cache(self) -> None:
        self._refresh_webhook_cache()

    def _refresh_webhook_cache(self) -> None:
        """Read the current committed snapshot, including corrections and removals.

        The server and worker each hold a client. A cache hit must still refresh:
        a different client may have corrected that payment since the last read.
        An unreadable snapshot preserves the last known in-memory payments.
        """
        cache_path = config_path("stripe_payments.json")
        try:
            data = json.loads(cache_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return
        if isinstance(data, dict) and all(isinstance(value, dict) for value in data.values()):
            self._webhook_payments = data

    def _cached_webhook_payment(self, key: str) -> dict | None:
        self._refresh_webhook_cache()
        return self._webhook_payments.get(key)

    def _save_webhook_cache(self, updates: dict[str, dict]) -> None:
        """Serialize the complete read/update/replace transaction across clients.

        Only the supplied keys are written. Merging a client's entire snapshot
        would resurrect removed entries or overwrite another client's correction.
        The stable sidecar lock, rather than the replaceable JSON inode, protects
        writers in both separate processes and separate threads.
        """
        cache_path = config_path("stripe_payments.json")
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = cache_path.with_name(cache_path.name + ".lock")
        with lock_path.open("a") as handle:
            _filelock.acquire(handle, timeout=60.0)
            try:
                try:
                    data = json.loads(cache_path.read_text(encoding="utf-8"))
                except FileNotFoundError:
                    data = {}
                # Fail closed on damaged storage instead of replacing unknown
                # verified payments with a partial in-memory cache.
                if not isinstance(data, dict) or not all(
                    isinstance(value, dict) for value in data.values()
                ):
                    raise ValueError("invalid Stripe payment cache")
                data.update(updates)
                temp = cache_path.with_name(f"{cache_path.name}.{uuid.uuid4().hex}.tmp")
                try:
                    with temp.open("w", encoding="utf-8") as output:
                        output.write(json.dumps(data, indent=2) + "\n")
                        output.flush()
                        os.fsync(output.fileno())
                    os.replace(temp, cache_path)
                finally:
                    temp.unlink(missing_ok=True)
                self._webhook_payments = data
            finally:
                _filelock.release(handle)

    def _cache_webhook_payment(self, plink_id: str, payment: dict) -> None:
        self._save_webhook_cache({plink_id: dict(payment)})

    def verify_webhook(self, payload: bytes, sig_header: str) -> dict:
        """Authenticate a raw webhook request and return the parsed event.

        AUTH: fails closed.  The HMAC-SHA256 signature is checked against
        ``STRIPE_WEBHOOK_SECRET`` *before* the payload is parsed, logged or
        stored.  There is no unsigned mode: if no webhook secret is configured
        every request is rejected.

        Raises:
            WebhookAuthError: missing secret/signature, bad or stale signature,
                or a verified body that is not a JSON event object with an id.
        """
        if not self.webhook_secret:
            raise WebhookAuthError("webhook secret not configured")
        verify_webhook_signature(payload, sig_header, self.webhook_secret)
        if self.live and _HAS_STRIPE:
            event = _event_to_dict(
                stripe.Webhook.construct_event(payload, sig_header, self.webhook_secret)
            )
        else:
            try:
                event = json.loads(payload)
            except (ValueError, UnicodeDecodeError) as exc:
                raise WebhookAuthError("webhook body is not valid JSON") from exc
        event_id = event.get("id") if isinstance(event, dict) else None
        if not isinstance(event_id, str) or not event_id or len(event_id) > 255:
            raise WebhookAuthError("webhook event has no valid id")
        return event

    def process_webhook(self, payload: bytes, sig_header: str, treasury=None) -> dict | None:
        """Validate checkout payment events and cache verified payment.

        AUTH: signature is verified with HMAC-SHA256 before any data is read.
        ACCOUNT TAKEOVER: duplicate event IDs are rejected (replay protection).
        """
        if not self.live or not self.webhook_secret:
            return None

        event = self.verify_webhook(payload, sig_header)
        check_event_replay(event.get("id", ""))
        return self.apply_webhook_event(event, treasury=treasury)

    def apply_webhook_event(self, event, treasury=None) -> dict | None:
        """Apply an event that has ALREADY been authenticated.

        Internal entry point: it does no signature check, so it must only be
        given events from :meth:`verify_webhook` or from the webhook log's
        verified rows (operator replay).  Never expose it to request input.
        """
        event_type = event.get("type")
        if event_type not in (
            "checkout.session.completed",
            "checkout.session.async_payment_succeeded",
            "checkout.session.async_payment_failed",
        ):
            return None
        # Signed by Stripe, but still shaped defensively: an exception here is a
        # 5xx, and Stripe retries a 5xx for days.
        data = event.get("data")
        session = data.get("object") if isinstance(data, dict) else None
        if not isinstance(session, dict):
            return None
        job_id = None
        metadata = session.get("metadata") or {}
        if isinstance(metadata, dict):
            job_id = metadata.get("job_id")
        if not job_id:
            job_id = session.get("client_reference_id")
        if not isinstance(job_id, str):
            job_id = None  # our checkouts only ever carry string job ids
        if job_id and treasury is not None and treasury.is_legacy_nano_job(job_id):
            return None
        if event_type == "checkout.session.async_payment_failed":
            self._record_unpaid_checkout(session, job_id, treasury, failed=True)
            return None
        if session.get("payment_status") != "paid":
            if event_type == "checkout.session.completed":
                self._record_unpaid_checkout(session, job_id, treasury, failed=False)
            return None
        payment = self._session_to_payment(session)
        payment["job_id"] = job_id

        plink_id = session.get("payment_link")
        if plink_id:
            self._cache_webhook_payment(plink_id, payment)
        session_id = payment.get("checkout_session_id")
        if session_id:
            # Checkout Sessions are the primary earn path; cache by cs_ id so
            # confirm_payment(link={"id": session_id}) hits without a job key.
            self._cache_webhook_payment(session_id, payment)
        if job_id:
            self._cache_webhook_payment(f"job:{job_id}", payment)
            # Booking owns checkout state: cached events have not yet passed
            # the amount/currency/session checks against the accepted quote.
        return payment

    def _record_unpaid_checkout(self, session, job_id, treasury, *, failed: bool) -> None:
        """Track delayed settlement without downgrading paid or terminal jobs."""
        if not job_id or treasury is None:
            return
        with treasury.lock():
            if treasury.is_legacy_nano_job(job_id):
                return
            row = treasury.get_job(job_id) or {}
            checkout = treasury.get_checkout(job_id) or {}
            if (
                row.get("status") != "awaiting_payment"
                or treasury.job_has_revenue(job_id)
                or checkout.get("status") not in ("open", "processing")
                or checkout.get("session_id") != session.get("id")
                or row.get("checkout_session_id") != session.get("id")
            ):
                return
            status = "failed" if failed else "processing"
            treasury.upsert_checkout(
                job_id, checkout["session_id"], checkout.get("checkout_url", ""), status
            )
            if failed:
                treasury.upsert_job(
                    job_id,
                    "failed",
                    current_stage="payment_failed",
                    error_reason="Stripe delayed payment failed",
                )
            treasury.record_event(
                job_id,
                "payment_failed" if failed else "payment_processing",
                {
                    "job_id": job_id,
                    "checkout_session_id": session.get("id"),
                },
            )

    def get_cached_payment(self, job_id: str) -> dict | None:
        cached = self._cached_webhook_payment(f"job:{job_id}")
        if cached and cached.get("paid"):
            return cached
        return None

    # ---- EARN -------------------------------------------------------
    def create_checkout_session(
        self,
        job_id: str,
        amount_cents: int,
        customer_email: str,
        name: str,
        success_url: str,
        cancel_url: str,
    ) -> dict:
        """Create a Stripe Checkout Session (primary) or simulate one."""
        amount_cents = require_cents(amount_cents)
        try:
            customer_email = validate_email(customer_email)
        except Exception:
            customer_email = "client@example.com"
        if self.live:
            session = stripe.checkout.Session.create(
                mode="payment",
                line_items=[
                    {
                        "price_data": {
                            "currency": "usd",
                            "unit_amount": amount_cents,
                            "product_data": {"name": name[:500]},
                        },
                        "quantity": 1,
                    }
                ],
                metadata={
                    "job_id": job_id,
                    "customer_email": customer_email,
                    "agent": "SOLVENT",
                },
                client_reference_id=job_id,
                success_url=success_url,
                cancel_url=cancel_url,
                idempotency_key=f"checkout-{job_id}",
            )
            return {
                "id": session.id,
                "url": session.url,
                "amount_cents": amount_cents,
                "simulated": False,
                "job_id": job_id,
            }
        ref = "cs_sim_" + uuid.uuid4().hex[:12]
        return {
            "id": ref,
            "url": f"https://checkout.stripe.test/{ref}",
            "amount_cents": amount_cents,
            "simulated": True,
            "job_id": job_id,
        }

    def expire_checkout_session(self, session_id: str) -> dict:
        """Close a checkout session so an abandoned link cannot be paid later.

        Only an explicit expired response confirms closure. A paid session or
        API failure leaves the local checkout retryable for webhook recovery.
        """
        if session_id and session_id.startswith("cs_sim_"):
            return {"id": session_id, "status": "expired", "simulated": True}
        if not session_id or not self.live:
            return {"id": session_id, "status": "error", "error": "Stripe expiry unavailable"}
        try:
            session = stripe.checkout.Session.expire(session_id)
            if (
                self._session_value(session, "id") != session_id
                or self._session_value(session, "status") != "expired"
            ):
                return {"id": session_id, "status": "error", "error": "Stripe expiry not confirmed"}
            return {"id": session_id, "status": "expired"}
        except Exception as exc:
            return {"id": session_id, "status": "error", "error": str(exc)}

    def create_payment_link(self, name: str, amount_cents: int, customer_email: str) -> dict:
        """Create a real Stripe Payment Link (test mode) or simulate one."""
        # ACCOUNT TAKEOVER — validate email before it reaches Stripe or the ledger
        try:
            customer_email = validate_email(customer_email)
        except Exception:
            customer_email = "client@example.com"  # safe fallback for demo
        if self.live:
            price_id = self._get_or_create_price(amount_cents)
            link = stripe.PaymentLink.create(
                line_items=[{"price": price_id, "quantity": 1}],
                metadata={
                    "customer_email": customer_email,
                    "agent": "SOLVENT",
                    "brief": name[:500],
                },
            )
            return {
                "id": link.id,
                "url": link.url,
                "amount_cents": amount_cents,
                "simulated": False,
            }
        ref = "plink_sim_" + uuid.uuid4().hex[:12]
        return {
            "id": ref,
            "url": f"https://pay.stripe.test/{ref}",
            "amount_cents": amount_cents,
            "simulated": True,
        }

    def _session_value(self, session, key: str, default=None):
        if isinstance(session, dict):
            return session.get(key, default)
        return getattr(session, key, default)

    def _session_to_payment(self, session) -> dict:
        pi_id = self._session_value(session, "payment_intent")
        if hasattr(pi_id, "id"):
            pi_id = pi_id.id
        amount = self._session_value(session, "amount_total")
        currency = self._session_value(session, "currency", "usd")
        if not isinstance(currency, str):
            currency = "usd"
        return {
            "paid": True,
            "stripe_ref": pi_id,
            "checkout_session_id": self._session_value(session, "id"),
            "payment_link_id": self._session_value(session, "payment_link"),
            "amount_cents": amount,
            "currency": currency,
            "ts": time.time(),
        }

    def _invalid_payment(self, link: dict, reason: str) -> dict:
        return {
            "paid": False,
            "reason": reason,
            "payment_link_id": link["id"],
            "amount_cents": link["amount_cents"],
            "ts": time.time(),
        }

    def _validate_confirmed_payment(self, payment: dict, link: dict) -> str | None:
        # Primary earn path creates Checkout Sessions (``cs_…``); Payment Links
        # (``plink_…``) remain supported. Match the link id against either field.
        link_id = str(link.get("id") or "")
        session_id = payment.get("checkout_session_id")
        plink_id = payment.get("payment_link_id")
        if link_id.startswith("cs_"):
            if session_id != link_id:
                return "checkout session mismatch"
        elif link_id.startswith("plink_"):
            if plink_id != link_id:
                return "payment link mismatch"
        elif plink_id != link_id and session_id != link_id:
            return "payment link mismatch"
        if payment.get("currency", "usd") != "usd":
            return "payment currency mismatch"
        amount = payment.get("amount_cents")
        if not isinstance(amount, int) or amount < link["amount_cents"]:
            return "payment amount below expected quote"
        stripe_ref = payment.get("stripe_ref")
        if not isinstance(stripe_ref, str) or not stripe_ref.startswith("pi_"):
            return "invalid payment intent identifier"
        if not isinstance(session_id, str) or not session_id.startswith("cs_"):
            return "invalid checkout session identifier"
        return None

    def _accept_payment(self, payment: dict, link: dict) -> dict:
        reason = self._validate_confirmed_payment(payment, link)
        if reason:
            return self._invalid_payment(link, reason)
        return payment

    def accept_cached_payment(self, payment: dict, link: dict) -> dict:
        """Validate a webhook-cached payment against the expected checkout link.

        Production ``serve`` books from the webhook cache without polling; this
        applies the same amount/currency/identity checks as sync confirm.
        """
        return self._accept_payment(payment, link)

    def _poll_checkout_session(self, plink_id: str, link: dict) -> dict:
        deadline = time.time() + self.poll_timeout
        while time.time() < deadline:
            if self.webhook_secret:
                cached = self._cached_webhook_payment(plink_id)
                if cached and cached.get("paid"):
                    return self._accept_payment(cached, link)
            if str(plink_id).startswith("cs_"):
                # Session-only checkouts: retrieve the session directly.
                session = stripe.checkout.Session.retrieve(plink_id)
                if getattr(session, "payment_status", None) == "paid":
                    payment = self._session_to_payment(session)
                    if not payment.get("amount_cents"):
                        payment["amount_cents"] = link["amount_cents"]
                    return self._accept_payment(payment, link)
            else:
                sessions = stripe.checkout.Session.list(payment_link=plink_id, limit=5)
                for session in sessions.data:
                    if session.payment_status == "paid":
                        payment = self._session_to_payment(session)
                        if not payment.get("amount_cents"):
                            payment["amount_cents"] = link["amount_cents"]
                        return self._accept_payment(payment, link)
            time.sleep(self.poll_interval)
        return {
            "paid": False,
            "reason": f"payment not received within {int(self.poll_timeout)}s",
            "payment_link_id": plink_id,
            "amount_cents": link["amount_cents"],
            "ts": time.time(),
        }

    def confirm_payment(self, link: dict, job_id: str | None = None) -> dict:
        """Verify payment before fulfilment.

        Simulate mode: instant confirm (demo / offline).
        Live mode: webhook cache first, then optional poll if SOLVENT_ALLOW_POLL=1.
        """
        if not self.live or link.get("simulated"):
            sim_suffix = uuid.uuid4().hex[:12]
            return {
                "paid": True,
                "stripe_ref": f"pi_sim_{sim_suffix}",
                "checkout_session_id": link.get("id", f"cs_sim_{sim_suffix}"),
                "payment_link_id": link.get("payment_link_id")
                or (link["id"] if str(link.get("id", "")).startswith("plink_") else None),
                "amount_cents": link["amount_cents"],
                "simulated": True,
                "job_id": job_id or link.get("job_id"),
                "ts": time.time(),
            }
        if self.webhook_secret:
            cached: dict | None = self._cached_webhook_payment(link["id"])
            if cached and cached.get("paid"):
                return self._accept_payment(cached, link)
        if job_id:
            cached = self.get_cached_payment(job_id)
            if cached:
                return self._accept_payment(cached, link)
        if os.environ.get("SOLVENT_ALLOW_POLL", "").strip() != "1":
            return {
                "paid": False,
                "reason": "awaiting webhook confirmation (set SOLVENT_ALLOW_POLL=1 to poll)",
                "payment_link_id": link["id"],
                "amount_cents": link["amount_cents"],
                "job_id": job_id or link.get("job_id"),
                "ts": time.time(),
            }
        return self._poll_checkout_session(link["id"], link)

    # ---- SPEND (Issuing) --------------------------------------------
    def _issuing_enabled(self) -> bool:
        if not self.live:
            return False
        if self._issuing_available is not None:
            return self._issuing_available
        try:
            stripe.issuing.Cardholder.list(limit=1)
            self._issuing_available = True
        except Exception:
            self._issuing_available = False
        return self._issuing_available

    def _get_or_create_cardholder(self) -> str:
        catalog = self._load_catalog()
        if catalog.get("cardholder_id"):
            return catalog["cardholder_id"]
        holder = stripe.issuing.Cardholder.create(
            name="SOLVENT Agent",
            email="agent@solvent.local",
            type="company",
            billing={
                "address": {
                    "line1": "123 Agent Way",
                    "city": "San Francisco",
                    "state": "CA",
                    "postal_code": "94103",
                    "country": "US",
                }
            },
            metadata={"agent": "SOLVENT"},
        )
        catalog["cardholder_id"] = holder.id
        self._save_catalog()
        return holder.id

    def pay_vendor(
        self, vendor: str, amount_cents: int, memo: str, job_id: str | None = None
    ) -> dict:
        """Outbound payment for a resource the agent provisions for itself."""
        if self.live and self._issuing_enabled():
            try:
                cardholder_id = self._get_or_create_cardholder()
                card = stripe.issuing.Card.create(
                    cardholder=cardholder_id,
                    currency="usd",
                    type="virtual",
                    spending_controls={
                        "spending_limits": [
                            {"amount": amount_cents, "interval": "all_time"},
                            {"amount": amount_cents, "interval": "per_authorization"},
                        ],
                    },
                    metadata={
                        "vendor": vendor,
                        "memo": memo[:500],
                        "agent": "SOLVENT",
                        "job_id": job_id or "",
                    },
                )
                return {
                    "id": card.id,
                    "vendor": vendor,
                    "amount_cents": amount_cents,
                    "memo": memo,
                    "simulated": False,
                    "issuing": True,
                    "card_last4": getattr(card, "last4", None),
                    "job_id": job_id,
                    "ts": time.time(),
                }
            except Exception as exc:
                # Issuing is available, so a failed card means the vendor was
                # not paid. Never fall through to a simulated record the
                # ledger would book as real spend.
                raise RuntimeError(f"Stripe Issuing card for {vendor} failed: {exc}") from exc
        ref = "pay_sim_" + uuid.uuid4().hex[:12]
        return {
            "id": ref,
            "vendor": vendor,
            "amount_cents": amount_cents,
            "memo": memo,
            "simulated": True,
            "issuing": False,
            "job_id": job_id,
            "ts": time.time(),
        }

    # ---- REFUND -----------------------------------------------------
    def refund_payment(
        self, payment_intent_id: str, amount_cents: int, job_id: str | None = None
    ) -> dict:
        """Refund a verified PaymentIntent (test mode or simulated)."""
        if self.live:
            if not payment_intent_id or not str(payment_intent_id).startswith("pi_"):
                raise ValueError(
                    f"refund requires a PaymentIntent id (pi_...), got: {payment_intent_id!r}"
                )
            kwargs = {
                "payment_intent": payment_intent_id,
                "amount": amount_cents,
            }
            if job_id:
                refund = stripe.Refund.create(idempotency_key=f"refund-{job_id}", **kwargs)
            else:
                refund = stripe.Refund.create(**kwargs)
            return {
                "id": refund.id,
                "stripe_ref": refund.payment_intent,
                "amount_cents": refund.amount,
                "status": refund.status,
                "simulated": False,
                "ts": time.time(),
            }
        ref = "ref_sim_" + uuid.uuid4().hex[:12]
        return {
            "id": ref,
            "stripe_ref": payment_intent_id,
            "amount_cents": amount_cents,
            "status": "succeeded",
            "simulated": True,
            "ts": time.time(),
        }
