"""End to end: `serve` takes the order and the payment, a separate `worker` process runs.

The two services share only a SOLVENT home (the SQLite treasury and the webhook
payment cache). These tests run the real HTTP app in-process and the real
``python -m solvent worker --once`` as a subprocess against the same home, so a
change that only works when both live in one process fails here.
"""

import hashlib
import hmac
import json
import os
import subprocess
import sys
import time

import pytest

try:
    from fastapi.testclient import TestClient
except ImportError:
    pytest.skip("FastAPI test client is not installed", allow_module_level=True)

from solvent import server, treasury
from solvent.stripe_client import StripeClient
from solvent.treasury import Treasury
from solvent.webhook_log import WebhookLog

SECRET = "whsec_e2e_secret"
TOKEN = "d" * 32
DELIVERY_SECRET = "e2e-delivery-secret-" * 2


class _LiveStripe(StripeClient):
    """Live checkout and webhook mode, with Stripe's API replaced by a stub."""

    def __init__(self):
        super().__init__()
        self.live = True
        self.webhook_secret = SECRET

    def create_checkout_session(self, job_id, amount_cents, customer_email, name, *a, **kw):
        session = f"cs_test_e2e_{job_id}"
        return {
            "id": session,
            "url": f"https://checkout.example.invalid/{session}",
            "amount_cents": amount_cents,
            "simulated": False,
            "job_id": job_id,
        }


def _sign(payload: bytes) -> str:
    ts = int(time.time())
    mac = hmac.new(SECRET.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={ts},v1={mac}"


def _paid_event(job_id: str, session: str, amount: int) -> bytes:
    return json.dumps(
        {
            "id": f"evt_e2e_{job_id}",
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": session,
                    "payment_status": "paid",
                    "payment_intent": f"pi_e2e_{job_id}",
                    "amount_total": amount,
                    "currency": "usd",
                    "customer_email": "buyer@example.com",
                    "metadata": {"job_id": job_id},
                    "client_reference_id": job_id,
                }
            },
        }
    ).encode()


@pytest.fixture
def home(tmp_path, monkeypatch):
    env = {
        "SOLVENT_HOME": str(tmp_path),
        "SOLVENT_DASHBOARD_TOKEN": TOKEN,
        "SOLVENT_DELIVERY_SECRET": DELIVERY_SECRET,
        "STRIPE_WEBHOOK_SECRET": SECRET,
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    for key in ("NVIDIA_API_KEY", "STRIPE_API_KEY", "SOLVENT_LLM_BASE_URL", "SOLVENT_ASYNC"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(treasury, "DB_PATH", tmp_path / "data" / "solvent.db")
    monkeypatch.setattr("solvent.delivery.OUTBOX_DIR", tmp_path / "data" / "outbox")
    monkeypatch.setattr(server, "WebhookLog", lambda: WebhookLog(":memory:"))
    # serve verifies webhooks with its own client; the agent quotes and checks out with another.
    monkeypatch.setattr(server, "StripeClient", _LiveStripe)
    monkeypatch.setattr("solvent.agent.StripeClient", _LiveStripe)
    return tmp_path


def _worker(home) -> None:
    """One pass of the real worker, in its own process, against ``home``."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("STRIPE_", "NVIDIA_"))}
    env.update(SOLVENT_HOME=str(home), PYTHONPATH=os.getcwd())
    done = subprocess.run(
        [sys.executable, "-m", "solvent", "worker", "--once"],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr[-2000:]


def _ledger(home, job_id: str) -> dict[str, list[int]]:
    t = Treasury(home / "data" / "solvent.db")
    out: dict[str, list[int]] = {}
    for e in t.entries:
        if e.job_id == job_id:
            out.setdefault(e.kind, []).append(e.amount_cents)
    return out


def _status(client, job_id: str) -> str:
    """What an anonymous customer sees for their job."""
    return client.get(f"/jobs/{job_id}").json()["job"]["status"]


def _order(client) -> dict:
    response = client.post(
        "/jobs",
        json={
            "topic": "Grid-scale battery storage outlook",
            "budget_cents": 4900,
            "customer_email": "buyer@example.com",
        },
    )
    assert response.status_code == 200, response.text
    order = response.json()
    assert order["status"] == "awaiting_payment"
    assert order["simulated"] is False
    return order


def test_an_unpaid_order_is_never_fulfilled_by_a_worker(home):
    client = TestClient(server.create_app(fresh=True))
    order = _order(client)

    # The worker runs with no Stripe key at all (simulated rail). It must not
    # read that as "paid": only a verified webhook in the shared cache counts.
    _worker(home)

    assert _status(client, order["job_id"]) == "awaiting_payment"
    assert "revenue" not in _ledger(home, order["job_id"])


def test_a_paid_order_is_delivered_once_across_serve_and_worker(home):
    client = TestClient(server.create_app(fresh=True))
    order = _order(client)
    job_id, price = order["job_id"], order["amount_cents"]

    payload = _paid_event(job_id, order["session_id"], price)
    hook = client.post(
        "/webhooks/stripe", content=payload, headers={"Stripe-Signature": _sign(payload)}
    )
    assert hook.status_code == 200, hook.text

    # A worker pass afterwards finds nothing left to do and books nothing twice.
    _worker(home)
    _worker(home)

    assert _status(client, job_id) == "completed"
    ledger = _ledger(home, job_id)
    assert ledger["revenue"] == [price]
    assert sum(ledger.get("expense", [])) < price

    full = client.get(f"/jobs/{job_id}", headers={"X-Solvent-Dashboard-Token": TOKEN}).json()
    assert full["job"]["status"] == "completed"


def test_the_worker_finishes_a_payment_that_serve_recorded_but_did_not_fulfil(home, monkeypatch):
    client = TestClient(server.create_app(fresh=True))
    order = _order(client)
    job_id, price = order["job_id"], order["amount_cents"]

    # `serve` verifies and caches the payment, then dies before advancing the job.
    runner = client.app.state.agent._runner
    monkeypatch.setattr(runner, "handle_webhook_payment", lambda payment, **kw: None)
    payload = _paid_event(job_id, order["session_id"], price)
    hook = client.post(
        "/webhooks/stripe", content=payload, headers={"Stripe-Signature": _sign(payload)}
    )
    assert hook.status_code == 200, hook.text
    assert _status(client, job_id) == "awaiting_payment"

    # The separate worker picks the paid job up from the shared home.
    _worker(home)

    assert _status(client, job_id) == "completed"
    assert _ledger(home, job_id)["revenue"] == [price]
