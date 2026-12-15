"""The Stripe webhook books the payment, replies, and only then fulfils.

Fulfilment takes seconds. It used to run inside the webhook request, on the
event loop, so Stripe waited (and retries slow webhooks) and every other request
queued behind it. Now the request books the payment and replies; the brief is
written in a background task after the reply, which the worker backs up.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from .test_stripe_webhook_booking import _event, _open_checkout, _post, _revenue, _sign, client  # noqa: F401


def _job(test_client, job_id):
    return test_client.app.state.agent.t.get_job(job_id)


async def _asgi_post(app, payload: bytes, signature: str, timeline: list) -> int:
    """Drive the ASGI app directly, recording when the response body went out."""
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            await asyncio.sleep(3600)  # no more request body; never disconnect
        sent = True
        return {"type": "http.request", "body": payload, "more_body": False}

    status = {}

    async def send(message):
        if message["type"] == "http.response.start":
            status["code"] = message["status"]
        if message["type"] == "http.response.body" and not message.get("more_body"):
            timeline.append("reply sent")

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/webhooks/stripe",
        "raw_path": b"/webhooks/stripe",
        "query_string": b"",
        "headers": [
            (b"content-type", b"application/json"),
            (b"stripe-signature", signature.encode()),
            (b"content-length", str(len(payload)).encode()),
        ],
        "client": ("127.0.0.1", 9999),
        "server": ("testserver", 80),
    }
    await app(scope, receive, send)
    return status["code"]


def test_the_reply_goes_out_before_fulfilment_starts(client, monkeypatch):  # noqa: F811
    from solvent import service

    price = _open_checkout(client, "fa-order")
    timeline: list[str] = []
    real = service.fulfill
    monkeypatch.setattr(service, "fulfill", lambda job: timeline.append("fulfil") or real(job))

    payload = _event("evt_fast", "fa-order", price)
    code = asyncio.run(_asgi_post(client.app, payload, _sign(payload), timeline))

    assert code == 200
    assert timeline[:2] == ["reply sent", "fulfil"]
    assert _revenue(client, "fa-order") == [price]
    assert _job(client, "fa-order")["status"] == "completed"


def test_a_failed_fulfilment_never_fails_the_webhook(client, monkeypatch):  # noqa: F811
    from solvent import service

    price = _open_checkout(client, "fa-crash")

    def crash(job):
        raise RuntimeError("model provider down")

    monkeypatch.setattr(service, "fulfill", crash)
    response = _post(client, _event("evt_crash", "fa-crash", price))

    assert response.status_code == 200  # Stripe must not retry a booked payment
    assert _revenue(client, "fa-crash") == [price]
    assert _job(client, "fa-crash")["status"] != "awaiting_payment"


def test_a_job_the_worker_holds_is_left_to_the_worker(client):  # noqa: F811
    price = _open_checkout(client, "fa-held")
    t = client.app.state.agent.t
    calls = []
    real = client.app.state.agent._runner.advance_job

    def spy(job_id, **kw):
        calls.append(kw.get("fulfil", True))
        return real(job_id, **kw)

    client.app.state.agent._runner.advance_job = spy
    assert t.claim_job("fa-held")  # the worker is on it

    assert _post(client, _event("evt_held", "fa-held", price)).status_code == 200
    assert _revenue(client, "fa-held") == [price]
    assert _job(client, "fa-held")["status"] == "paid_pending_fulfill"
    assert True not in calls  # the server booked the payment but did not fulfil

    t.release_job("fa-held")
    real("fa-held")  # the worker's pass
    assert _job(client, "fa-held")["status"] == "completed"
    assert _revenue(client, "fa-held") == [price]


@pytest.mark.parametrize("delivery", ["again", "async_succeeded"])
def test_a_repeat_after_fulfilment_books_nothing_and_fulfils_nothing(client, delivery):  # noqa: F811
    price = _open_checkout(client, "fa-repeat")
    assert _post(client, _event("evt_first", "fa-repeat", price)).status_code == 200
    assert _job(client, "fa-repeat")["status"] == "completed"

    event = json.loads(_event("evt_second", "fa-repeat", price))
    if delivery == "async_succeeded":
        event["type"] = "checkout.session.async_payment_succeeded"
    assert _post(client, json.dumps(event).encode()).status_code == 200
    assert _revenue(client, "fa-repeat") == [price]
    assert _job(client, "fa-repeat")["status"] == "completed"
