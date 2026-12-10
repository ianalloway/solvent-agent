"""Restore drill: a backup of a working shop runs, unchanged, as a new shop.

A real HTTP app takes orders and signed Stripe payments into a SOLVENT home with
on-disk treasury and webhook databases. `solvent backup` archives it, `--restore`
unpacks it into a new directory, and serve plus a separate worker process run
against the copy. The copy must hold the same money, jobs and webhook history,
keep working (a pending order is paid and delivered), and still refuse a payment
event it already processed before the backup.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from solvent import backup, server, treasury
from solvent.treasury import Treasury
from solvent.webhook_log import WebhookLog

from .test_e2e_serve_worker import TOKEN, _LiveStripe, _paid_event, _sign, _status, _worker

try:
    from fastapi.testclient import TestClient
except ImportError:  # pragma: no cover
    pytest.skip("FastAPI test client is not installed", allow_module_level=True)


def _use_home(monkeypatch, home: Path) -> None:
    """Point every process-wide path at ``home``, as SOLVENT_HOME does at startup."""
    monkeypatch.setenv("SOLVENT_HOME", str(home))
    monkeypatch.setattr(treasury, "DB_PATH", home / "data" / "solvent.db")
    monkeypatch.setattr("solvent.delivery.OUTBOX_DIR", home / "data" / "outbox")


@pytest.fixture
def shop(tmp_path, monkeypatch):
    monkeypatch.setenv("SOLVENT_DASHBOARD_TOKEN", TOKEN)
    monkeypatch.setenv("SOLVENT_DELIVERY_SECRET", "e2e-delivery-secret-" * 2)
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_e2e_secret")
    for key in ("NVIDIA_API_KEY", "STRIPE_API_KEY", "SOLVENT_ASYNC"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(server, "StripeClient", _LiveStripe)
    monkeypatch.setattr("solvent.agent.StripeClient", _LiveStripe)
    _use_home(monkeypatch, tmp_path / "home")
    return tmp_path


def _order(client, n: int) -> dict:
    """A distinct order (the intake screen declines repeats of the same request)."""
    response = client.post(
        "/jobs",
        json={
            "topic": f"Grid-scale battery storage outlook, region {n}",
            "budget_cents": 4900,
            "customer_email": f"buyer{n}@example.com",
        },
    )
    assert response.status_code == 200, response.text
    order = response.json()
    assert order["status"] == "awaiting_payment", order
    return order


def _pay(client, order) -> bytes:
    payload = _paid_event(order["job_id"], order["session_id"], order["amount_cents"])
    response = client.post(
        "/webhooks/stripe", content=payload, headers={"Stripe-Signature": _sign(payload)}
    )
    assert response.status_code == 200, response.text
    return payload


def _books(db: Path) -> dict:
    with sqlite3.connect(db) as conn:
        return {
            "ledger": sorted(conn.execute("SELECT id, kind, amount_cents, job_id FROM ledger")),
            "jobs": sorted(conn.execute("SELECT id, status FROM jobs")),
        }


def _webhooks(home: Path) -> list:
    return sorted(
        (r["event_id"], r["status"])
        for r in WebhookLog(home / ".solvent" / "webhooks.db").list_recent(500)
    )


def test_a_restored_backup_runs_as_the_same_shop(shop, monkeypatch):
    original = shop / "home"
    client = TestClient(server.create_app(fresh=True))
    paid = [_order(client, n) for n in range(3)]
    replayable = [_pay(client, order) for order in paid]
    pending = _order(client, 3)
    _worker(original)
    assert all(_status(client, o["job_id"]) == "completed" for o in paid)
    assert _status(client, pending["job_id"]) == "awaiting_payment"
    before = _books(original / "data" / "solvent.db")
    balance = Treasury(original / "data" / "solvent.db").balance_cents()
    hooks = _webhooks(original)
    assert len(hooks) == 3

    archive = Path(backup.create(shop / "archives")["path"])
    assert backup.verify(archive)["ok"]
    restored = shop / "restored"
    backup.restore(archive, restored)

    # The copy, opened as a new shop: same books, same webhook history.
    _use_home(monkeypatch, restored)
    copy = TestClient(server.create_app(fresh=False))
    db = restored / "data" / "solvent.db"
    assert _books(db) == before
    assert Treasury(db).balance_cents() == balance
    assert Treasury(db).ledger_totals_drift() == {}
    assert _webhooks(restored) == hooks

    # A payment processed before the backup is still refused as a duplicate.
    revenue = sum(amount for _, kind, amount, _ in before["ledger"] if kind == "revenue")
    again = copy.post(
        "/webhooks/stripe",
        content=replayable[0],
        headers={"Stripe-Signature": _sign(replayable[0])},
    )
    assert again.status_code == 200 and again.json().get("duplicate") is True

    # And the copy keeps working: the pending order is paid, delivered, booked once.
    _pay(copy, pending)
    _worker(restored)
    _worker(restored)
    assert _status(copy, pending["job_id"]) == "completed"
    after = _books(db)
    new_revenue = sum(amount for _, kind, amount, _ in after["ledger"] if kind == "revenue")
    assert new_revenue == revenue + pending["amount_cents"]
    assert Treasury(db).ledger_totals_drift() == {}
    # ...without touching the original.
    assert _books(original / "data" / "solvent.db") == before
