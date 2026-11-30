"""Retrying a job that is still waiting on payment, and quote-time spend declines.

``retry_job`` on an ``awaiting_payment`` job resumes from the payment check.
Against live Stripe that check must only pass on a verified payment: an
operator retrying an unpaid order must never get it fulfilled for free.
"""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from unittest import mock

import pytest

from solvent.guardrails import Guardrails, SpendPolicy
from solvent.pricing import PricingPolicy, quote
from solvent.stages import StageRunner
from solvent.stripe_client import StripeClient
from solvent.treasury import Treasury

SESSION = "cs_test_retry"


class _LiveStripe(StripeClient):
    """Live confirmation rules (webhook cache only), no Stripe API or key."""

    def __init__(self):
        super().__init__()
        self.live = True
        self.webhook_secret = "whsec_retry"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("SOLVENT_HOME", str(tmp_path))
    monkeypatch.setenv("SOLVENT_DELIVERY_SECRET", "x" * 32)
    monkeypatch.delenv("SOLVENT_ALLOW_POLL", raising=False)
    monkeypatch.delenv("STRIPE_API_KEY", raising=False)
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    monkeypatch.setattr("solvent.delivery.OUTBOX_DIR", tmp_path / "outbox")
    return tmp_path


def _runner(tmp_path, *, policy: SpendPolicy | None = None, seed: int = 50_000) -> StageRunner:
    t = Treasury(path=tmp_path / "retry.db")
    t.seed(seed)
    events: list[dict] = []
    runner = StageRunner(
        treasury=t,
        guard=Guardrails(t, policy or SpendPolicy()),
        stripe=_LiveStripe(),
        pricing=PricingPolicy(),
        on_event=events.append,
    )
    runner.events = events  # type: ignore[attr-defined]
    return runner


def _job(job_id: str, budget: int = 5_000) -> dict:
    return {
        "id": job_id,
        "topic": "Retry while awaiting payment",
        "budget_cents": budget,
        "customer_email": "buyer@example.com",
        "est_tokens": 500,
        "market_data_calls": 1,
        "web_search_calls": 1,
    }


def _awaiting(runner: StageRunner, job: dict, *, with_quote: bool = True) -> int:
    """Put ``job`` in awaiting_payment on an open live checkout; return the price."""
    q = quote(job, runner.pricing)
    fields = dict(
        topic=job["topic"],
        budget_cents=job["budget_cents"],
        customer_email=job["customer_email"],
        job_payload_json=job,
        checkout_session_id=SESSION,
        checkout_url="https://checkout.example.invalid/x",
    )
    if with_quote:
        fields["quote_json"] = json.dumps(asdict(q))
    runner.t.upsert_job(job["id"], "awaiting_payment", **fields)
    runner.t.upsert_checkout(job["id"], SESSION, "https://checkout.example.invalid/x", "open")
    return q.price_cents


def _fulfil(tmp_path, job_id: str) -> dict:
    path = Path(tmp_path) / f"{job_id}.md"
    path.write_text("# deliverable")
    return {
        "deliverable_path": str(path),
        "tokens": 100,
        "resources_used": [],
        "actual_cost_cents": 0,
        "fulfillment_seconds": 0.1,
        "tool_ctx": type(
            "C", (), {"total_calls": 0, "market_data_calls": 0, "web_search_calls": 0}
        )(),
        "usage": {"total_tokens": 100},
    }


def _revenue(runner: StageRunner, job_id: str) -> list[int]:
    return [e.amount_cents for e in runner.t.entries if e.kind == "revenue" and e.job_id == job_id]


def _pay(runner: StageRunner, job_id: str, amount: int) -> None:
    """Apply a verified checkout.session.completed event, as the webhook does."""
    runner.stripe.apply_webhook_event(
        {
            "id": f"evt_{job_id}",
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": SESSION,
                    "payment_status": "paid",
                    "payment_intent": f"pi_{job_id}",
                    "amount_total": amount,
                    "currency": "usd",
                    "customer_email": "buyer@example.com",
                    "metadata": {"job_id": job_id},
                    "client_reference_id": job_id,
                }
            },
        },
        treasury=runner.t,
    )


def test_retrying_an_unpaid_live_checkout_never_fulfils(env):
    runner = _runner(env)
    _awaiting(runner, _job("R-unpaid"))

    with mock.patch("solvent.service.fulfill") as fulfil:
        result = runner.retry_job("R-unpaid")

    assert result["stage"] == "payment_pending"
    fulfil.assert_not_called()
    assert _revenue(runner, "R-unpaid") == []
    assert runner.t.get_job("R-unpaid")["status"] == "awaiting_payment"


def test_retrying_after_a_verified_payment_books_it_once(env):
    runner = _runner(env)
    price = _awaiting(runner, _job("R-paid"))
    _pay(runner, "R-paid", price)

    with (
        mock.patch("solvent.service.fulfill", return_value=_fulfil(env, "R-paid")),
        mock.patch("solvent.delivery.send_brief_email", return_value={"simulated": True}),
    ):
        result = runner.retry_job("R-paid")

    assert result["stage"] == "booked"
    assert _revenue(runner, "R-paid") == [price]
    # A delivered job is no longer retryable, so it cannot be booked twice.
    with pytest.raises(ValueError, match="cannot be retried"):
        runner.retry_job("R-paid")
    assert _revenue(runner, "R-paid") == [price]


def test_a_retry_with_no_stored_quote_re_quotes_and_declines_cleanly(env):
    runner = _runner(env)
    job = _job("R-cheap", budget=1)  # below any price the margin gate clears
    _awaiting(runner, {**job, "budget_cents": 5_000}, with_quote=False)
    runner.t.upsert_job("R-cheap", "awaiting_payment", budget_cents=1, job_payload_json=job)

    with mock.patch("solvent.service.fulfill") as fulfil:
        result = runner.retry_job("R-cheap")

    assert result["stage"] == "declined"
    assert result["reason"] == "quote failed during retry"
    fulfil.assert_not_called()


def test_quote_is_declined_when_fulfilment_would_blow_the_daily_budget(env):
    runner = _runner(env, policy=SpendPolicy(daily_budget_cents=1))

    result = runner.run_job(_job("R-budget"))

    assert result["stage"] == "declined"
    assert "24h spend budget" in result["reason"]
    assert runner.t.get_job("R-budget")["status"] == "failed"


def test_quote_is_declined_when_fulfilment_would_breach_the_reserve(env):
    runner = _runner(env, policy=SpendPolicy(min_reserve_cents=10_000_000))

    result = runner.run_job(_job("R-reserve"))

    assert result["stage"] == "declined"
    assert "minimum cash reserve" in result["reason"]
    assert runner.t.get_job("R-reserve")["status"] == "failed"
