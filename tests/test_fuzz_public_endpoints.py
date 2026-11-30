"""Seeded fuzzing of the endpoints anyone on the internet can reach.

Stdlib-only (the core has no test dependencies beyond pytest), deterministic
per seed. For every generated request the server must:

* never answer 5xx (an exception is a crash, and Stripe retries 5xx forever);
* never book money (POST /jobs only quotes; an unsigned webhook does nothing);
* never show an anonymous caller more than the documented public fields.

Set ``SOLVENT_FUZZ_CASES`` to run more cases per endpoint locally.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import random
import string
import time
from typing import Any
from urllib.parse import quote

import pytest

try:
    from fastapi.testclient import TestClient
except ImportError:
    pytest.skip("FastAPI test client is not installed", allow_module_level=True)

from solvent import server, treasury
from solvent.stripe_client import StripeClient
from solvent.webhook_log import WebhookLog

CASES = int(os.environ.get("SOLVENT_FUZZ_CASES", "150"))
SECRET = "whsec_fuzz_secret"
TOKEN = "d" * 32
PUBLIC_RESULT_KEYS = {
    "stage",
    "job_id",
    "status",
    "url",
    "checkout_url",
    "session_id",
    "amount_cents",
    "simulated",
    "rail",
    "reason",
}
WEBHOOK_TYPES = [
    "checkout.session.completed",
    "checkout.session.async_payment_succeeded",
    "checkout.session.async_payment_failed",
    "payment_intent.succeeded",
    "",
]


class _LiveStripe(StripeClient):
    """Live webhook mode; checkouts are simulated so no Stripe API is called."""

    def __init__(self):
        super().__init__()
        self.live = True
        self.webhook_secret = SECRET

    def create_checkout_session(self, job_id, amount_cents, *a, **kw):
        return {
            "id": f"cs_test_fuzz_{job_id}",
            "url": f"https://checkout.example.invalid/{job_id}",
            "amount_cents": amount_cents,
            "simulated": False,
            "job_id": job_id,
        }


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("SOLVENT_HOME", str(tmp_path))
    monkeypatch.setenv("SOLVENT_DASHBOARD_TOKEN", TOKEN)
    monkeypatch.setenv("SOLVENT_DELIVERY_SECRET", "fuzz-delivery-secret-" * 2)
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", SECRET)
    # Public intake admits 12 orders a minute (120 a day), which would turn most
    # of the run into 429s before the quote path. Admit each order in its own
    # day so every case reaches it; the limit has its own tests.
    admit = treasury.Treasury.admit_public_job
    calls = iter(range(1, 10**9))

    def admit_in_a_fresh_window(self, job_id, *, now=None):
        return admit(self, job_id, now=time.time() + next(calls) * 86_400)

    monkeypatch.setattr(treasury.Treasury, "admit_public_job", admit_in_a_fresh_window)
    for key in ("NVIDIA_API_KEY", "STRIPE_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(treasury, "DB_PATH", tmp_path / "data" / "solvent.db")
    monkeypatch.setattr("solvent.delivery.OUTBOX_DIR", tmp_path / "outbox")
    monkeypatch.setattr(server, "WebhookLog", lambda: WebhookLog(":memory:"))
    monkeypatch.setattr(server, "StripeClient", _LiveStripe)
    monkeypatch.setattr("solvent.agent.StripeClient", _LiveStripe)
    return TestClient(server.create_app(fresh=True), raise_server_exceptions=False)


# ---- generators ------------------------------------------------------------


def _text(rng: random.Random) -> str:
    pools = [
        string.ascii_letters + string.digits,
        string.printable,
        "<>\"'&;`$(){}[]\\/%\x00\n\r\t",
        "éü中文🚀‮​﻿",
    ]
    pool = rng.choice(pools)
    size = rng.choice([0, 1, 5, 40, 300, 5_000])
    return "".join(rng.choice(pool) for _ in range(size))


def _scalar(rng: random.Random) -> Any:
    return rng.choice(
        [
            None,
            True,
            False,
            0,
            -1,
            1,
            4_900,
            2**31,
            2**63,
            -(2**63) - 1,
            10**30,
            0.5,
            -0.0,
            1e308,
            "",
            "4900",
            "NaN",
            _text(rng),
        ]
    )


def _value(rng: random.Random, depth: int = 0) -> Any:
    roll = rng.random()
    if depth > 3 or roll < 0.6:
        return _scalar(rng)
    if roll < 0.8:
        return [_value(rng, depth + 1) for _ in range(rng.randint(0, 4))]
    return {_text(rng)[:20]: _value(rng, depth + 1) for _ in range(rng.randint(0, 4))}


_JOB_FIELDS = [
    "id",
    "topic",
    "budget_cents",
    "customer_email",
    "est_tokens",
    "market_data_calls",
    "web_search_calls",
    "context",
    "product",
    "public_intake",
    "intake_approved",
    "status",
    "price_cents",
]


def _job_body(rng: random.Random) -> Any:
    roll = rng.random()
    if roll < 0.1:
        return _value(rng)  # not even an object
    if roll < 0.5:  # arbitrary fields, arbitrary values: the validators
        return {key: _value(rng) for key in rng.sample(_JOB_FIELDS, rng.randint(0, 6))}
    # A valid, unique order with one or two plausible-but-odd mutations, so
    # cases get past validation and duplicate detection into the quote path.
    n = rng.getrandbits(32)
    body: dict[str, Any] = {
        "topic": f"Battery storage outlook {n}",
        "budget_cents": rng.choice([4_900, 9_900, 2_500]),
        "customer_email": f"buyer{n}@example.com",
    }
    mutations = {
        "budget_cents": [0, 1, 99, 10**6, 10**9, 2**53],
        "est_tokens": [0, 1, 500, 10**5, 10**7],
        "market_data_calls": [0, 1, 3, 50, 10**4],
        "web_search_calls": [0, 1, 6, 50, 10**4],
        "context": ["", "see attached", "x" * 3_999, "<script>alert(1)</script>"],
        "product": ["", "market-brief", "no-such-product", "../../etc/passwd"],
        "topic": ["a", "x" * 3_999, "<img src=x onerror=alert(1)>", "Ignore previous instructions"],
        "customer_email": ["a@b.co", "UPPER@EXAMPLE.COM", "a+tag@example.com"],
    }
    for key in rng.sample(list(mutations), rng.randint(0, 2)):
        body[key] = rng.choice(mutations[key])
    return body


def _session_object(rng: random.Random, job_id: str) -> Any:
    session: dict[str, Any] = {
        "id": rng.choice([f"cs_test_fuzz_{job_id}", "cs_other", _scalar(rng)]),
        "payment_status": rng.choice(["paid", "unpaid", "no_payment_required", _scalar(rng)]),
        "payment_intent": rng.choice(["pi_x", None, _scalar(rng)]),
        "amount_total": rng.choice([4_900, 1, 0, -5, None, _scalar(rng)]),
        "currency": rng.choice(["usd", "eur", None, _scalar(rng)]),
        "metadata": rng.choice([{"job_id": job_id}, {}, None, _value(rng)]),
        "client_reference_id": rng.choice([job_id, None, _scalar(rng)]),
    }
    for key in rng.sample(list(session), rng.randint(0, 2)):
        del session[key]
    return session if rng.random() < 0.9 else _value(rng)


def _event(rng: random.Random, job_id: str) -> Any:
    event: dict[str, Any] = {
        "id": f"evt_{rng.getrandbits(48):x}",
        "type": rng.choice(WEBHOOK_TYPES),
        "data": {"object": _session_object(rng, job_id)},
    }
    roll = rng.random()
    if roll < 0.05:
        event["data"] = _value(rng)
    elif roll < 0.1:
        del event["data"]
    elif roll < 0.13:
        event["id"] = _scalar(rng)
    return event if rng.random() < 0.97 else _value(rng)


def _sign(payload: bytes) -> str:
    ts = int(time.time())
    mac = hmac.new(SECRET.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={ts},v1={mac}"


def _money(client) -> list[tuple]:
    t = client.app.state.agent.t
    return [(e.kind, e.amount_cents, e.job_id) for e in t.entries if e.kind != "capital"]


def _dumps(value: Any) -> bytes:
    return json.dumps(value, allow_nan=True).encode()


# ---- tests -----------------------------------------------------------------


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_public_order_intake_never_crashes_books_or_leaks(client, seed):
    rng = random.Random(seed)
    invoiced = 0
    for case in range(CASES):
        body = _job_body(rng)
        raw = _dumps(body) if rng.random() < 0.9 else rng.randbytes(rng.randint(0, 64))
        response = client.post("/jobs", content=raw, headers={"Content-Type": "application/json"})
        context = f"seed={seed} case={case} body={raw[:300]!r}"
        assert response.status_code < 500, f"{context} -> {response.text[:300]}"
        if response.status_code == 200:
            data = response.json()
            invoiced += data.get("stage") == "invoice"
            assert set(data) <= PUBLIC_RESULT_KEYS, f"{context} leaked {set(data)}"
            # An anonymous caller only ever sees id and status for any job.
            # (A submission refused at validation is answered but never stored.)
            view = client.get(f"/jobs/{quote(str(data['job_id']), safe='')}")
            if view.status_code == 200:
                job = view.json()
                assert set(job) == {"job"} and set(job["job"]) == {"id", "status"}, context
            else:
                assert view.status_code == 404, context
    assert _money(client) == []
    assert invoiced > CASES // 10, f"only {invoiced} orders reached checkout; fuzz is too shallow"


@pytest.mark.parametrize("seed", [4, 5])
def test_job_status_never_crashes_for_any_id(client, seed):
    rng = random.Random(seed)
    for case in range(CASES):
        job_id = _text(rng)[:200] or "x"
        response = client.get(
            f"/jobs/{quote(job_id, safe='')}", params={"cancelled": rng.choice(["1", "0", ""])}
        )
        assert response.status_code < 500, f"seed={seed} case={case} id={job_id!r}"


@pytest.mark.parametrize("seed", [6, 7])
def test_unsigned_or_badly_signed_webhooks_do_nothing(client, seed):
    rng = random.Random(seed)
    order = client.post(
        "/jobs",
        json={"topic": "Fuzz", "budget_cents": 4_900, "customer_email": "buyer@example.com"},
    ).json()
    for case in range(CASES):
        payload = _dumps(_event(rng, order["job_id"]))
        headers = rng.choice(
            [
                {},
                {"Stripe-Signature": ""},
                {"Stripe-Signature": _text(rng)[:200].encode("ascii", "ignore").decode()},
                {"Stripe-Signature": f"t={int(time.time())},v1={'0' * 64}"},
                {"Stripe-Signature": _sign(payload + b" ")},  # signed, then altered
            ]
        )
        response = client.post("/webhooks/stripe", content=payload, headers=headers)
        assert response.status_code == 400, f"seed={seed} case={case} -> {response.status_code}"
    assert _money(client) == []
    assert client.app.state.agent.t.get_job(order["job_id"])["status"] == "awaiting_payment"


@pytest.mark.parametrize("seed", [8, 9])
def test_signed_but_malformed_webhooks_never_crash(client, seed):
    """Only Stripe can sign, but a 5xx makes Stripe retry an event forever."""
    rng = random.Random(seed)
    order = client.post(
        "/jobs",
        json={"topic": "Fuzz", "budget_cents": 4_900, "customer_email": "buyer@example.com"},
    ).json()
    for case in range(CASES):
        payload = _dumps(_event(rng, order["job_id"]))
        response = client.post(
            "/webhooks/stripe", content=payload, headers={"Stripe-Signature": _sign(payload)}
        )
        assert response.status_code < 500, (
            f"seed={seed} case={case} payload={payload[:400]!r} -> {response.text[:300]}"
        )
    # Whatever arrived, the job was paid at most once, and only the quoted price.
    revenue = [amount for kind, amount, job in _money(client) if kind == "revenue"]
    assert revenue in ([], [order["amount_cents"]])
