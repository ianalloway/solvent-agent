"""A paid job blocked only by a rolling-window spend limit is held, not refunded.

The hourly payment cap and the daily budgets free up as time passes. Refunding
every paid customer who arrives after the cap is hit turned a busy hour into
lost orders (the load test refunded 140 of 160). Such a job now waits and is
retried; a block that time cannot clear is still refunded, as is a job held
longer than MAX_HOLD_SECONDS.
"""

from __future__ import annotations

import json
import sqlite3
import time

import pytest

from solvent import service
from solvent.agent import Solvent
from solvent.queue import list_claimable
from solvent.stages_fulfill import HOLD_RETRY_SECONDS, MAX_HOLD_SECONDS
from solvent.treasury import REFUND_VENDOR

from .test_approvals import JOB, home  # noqa: F401


def _policy(shop_home, **rules):
    (shop_home / ".solvent" / "spend_policy.json").write_text(json.dumps(rules))


def _order(agent, job_id):
    return agent.handle_job({"id": job_id, **JOB, "customer_email": f"{job_id}@x.test"})


def _vendor_spends(t, job_id):
    return [e for e in t.entries_for_job(job_id, kind="expense") if e.vendor != REFUND_VENDOR]


def _age_ledger(t, seconds):
    """Move every ledger entry into the past, as if time had passed."""
    with sqlite3.connect(t.path) as conn:
        conn.execute("UPDATE ledger SET ts = ts - ?", (seconds,))


@pytest.fixture
def capped(home, monkeypatch):  # noqa: F811
    """A shop that may make only 3 vendor payments an hour (one job's worth)."""
    _policy(home, max_txns_per_hour=3)
    calls = []
    real = service.fulfill
    monkeypatch.setattr(service, "fulfill", lambda job: calls.append(job["id"]) or real(job))
    agent = Solvent(seed_cents=50_000, fresh=True)
    agent.fulfil_calls = calls
    return agent


def test_a_job_over_the_hourly_cap_is_held_not_refunded(capped):
    assert _order(capped, "J1")["stage"] == "booked"  # uses the hour's 3 payments
    held = _order(capped, "J2")
    t = capped.t

    assert held["stage"] == "spend_deferred"
    assert held["rules"] == ["spend_velocity"]
    job = t.get_job("J2")
    assert job["status"] == "paid_pending_fulfill"
    assert job["current_stage"] == "spend_deferred"
    assert t.job_refund_cents("J2") == 0  # the customer keeps their order
    assert t.job_has_revenue("J2")
    # The worker leaves it alone until the retry time...
    assert "J2" not in {j["id"] for j in list_claimable(t)}
    later = time.time() + HOLD_RETRY_SECONDS + 1
    assert "J2" in {j["id"] for j in list_claimable(t, now=later)}


def test_a_held_job_completes_once_the_window_frees_without_refulfilling(capped):
    _order(capped, "J1")
    _order(capped, "J2")
    assert capped.t.get_job("J2")["status"] == "paid_pending_fulfill"
    _age_ledger(capped.t, 3_700)  # the hour has passed

    done = capped.advance_job("J2")

    assert done["stage"] == "booked"
    assert capped.t.get_job("J2")["status"] == "completed"
    assert len(_vendor_spends(capped.t, "J2")) == 3
    assert capped.t.job_refund_cents("J2") == 0
    assert capped.fulfil_calls.count("J2") == 1  # the brief was written once


def test_a_retry_while_the_window_is_still_full_holds_again(capped):
    _order(capped, "J1")
    _order(capped, "J2")
    again = capped.advance_job("J2")
    assert again["stage"] == "spend_deferred"
    assert capped.t.job_refund_cents("J2") == 0
    assert capped.fulfil_calls.count("J2") == 1


def test_a_block_time_cannot_clear_is_still_refunded(home):  # noqa: F811
    _policy(home, max_txn_cents=1)  # no single payment can ever fit
    agent = Solvent(seed_cents=50_000, fresh=True)
    _order(agent, "J1")
    assert agent.t.get_job("J1")["status"] == "failed"
    assert agent.t.job_refund_cents("J1") == JOB["budget_cents"]


def test_a_mixed_block_is_refunded(home):  # noqa: F811
    _policy(home, max_txns_per_hour=0, max_txn_cents=1)
    agent = Solvent(seed_cents=50_000, fresh=True)
    _order(agent, "J1")
    assert agent.t.get_job("J1")["status"] == "failed"
    assert agent.t.job_refund_cents("J1") == JOB["budget_cents"]


def test_a_job_held_too_long_is_refunded(capped):
    _order(capped, "J1")
    _order(capped, "J2")
    t = capped.t
    with sqlite3.connect(t.path) as conn:  # the hold began a day ago
        conn.execute(
            "UPDATE events SET ts = ? WHERE job_id = 'J2' AND stage = 'spend_deferred'",
            (time.time() - MAX_HOLD_SECONDS - 60,),
        )
    capped.advance_job("J2")
    assert t.get_job("J2")["status"] == "failed"
    assert t.job_refund_cents("J2") == JOB["budget_cents"]


def test_the_retry_interval_comes_from_the_spend_policy(home, monkeypatch):  # noqa: F811
    _policy(home, max_txns_per_hour=3, hold_retry_minutes=5)
    agent = Solvent(seed_cents=50_000, fresh=True)
    _order(agent, "J1")
    before = time.time()
    held = _order(agent, "J2")
    assert held["stage"] == "spend_deferred"
    assert before + 5 * 60 - 5 <= held["retry_at"] <= time.time() + 5 * 60 + 5


def test_max_hold_zero_refunds_at_once_as_before(home):  # noqa: F811
    _policy(home, max_txns_per_hour=3, max_hold_hours=0)
    agent = Solvent(seed_cents=50_000, fresh=True)
    _order(agent, "J1")
    _order(agent, "J2")
    assert agent.t.get_job("J2")["status"] == "failed"
    assert agent.t.job_refund_cents("J2") == JOB["budget_cents"]


@pytest.mark.parametrize(
    "rules",
    [
        {"hold_retry_minutes": 0},
        {"hold_retry_minutes": 2.5},
        {"max_hold_hours": -1},
        {"max_hold_hours": "1"},
    ],
)
def test_bad_hold_settings_make_the_policy_invalid(home, rules):  # noqa: F811
    from solvent.guardrails import load_spend_policy

    _policy(home, **rules)
    assert load_spend_policy(home / ".solvent" / "spend_policy.json").invalid_reason


# ---- what the operator sees -----------------------------------------------------


def test_a_held_job_is_reported_as_held_not_stuck(capped):
    from solvent.alerts import CRITICAL, OK, WARN, check_held_jobs, check_stuck_jobs

    _order(capped, "J1")
    _order(capped, "J2")
    t = capped.t
    # Past the 2h stuck threshold (or a shop's far shorter measured one), a held
    # job used to be reported stuck at once, with "run solvent worker" advice.
    assert check_stuck_jobs(t, now=time.time() + 3 * 3_600).severity == OK
    held = check_held_jobs(t)
    assert held.severity == WARN
    assert "1 paid job(s) held for spend capacity (spend_velocity)" in held.message
    assert "next retry" in held.message and "of 24h before refund" in held.message
    assert "Lithium" not in held.message and "@x.test" not in held.message  # pushed to phones

    near_refund = time.time() + 0.8 * 24 * 3_600
    assert check_held_jobs(t, now=near_refund).severity == CRITICAL

    _age_ledger(t, 3_700)
    capped.advance_job("J2")
    assert check_held_jobs(t).severity == OK


def test_an_unheld_stalled_job_is_still_stuck(capped):
    from solvent.alerts import WARN, check_stuck_jobs

    _order(capped, "J1")
    capped.t.upsert_job("J9", "paid_pending_fulfill", current_stage="fulfill")
    assert check_stuck_jobs(capped.t, now=time.time() + 3 * 3_600).severity in (WARN, "critical")


def test_status_counts_held_jobs_apart_from_running_ones(capped):
    from solvent.status import format_status, gather

    _order(capped, "J1")
    _order(capped, "J2")
    data = gather(capped.t)
    assert data["held_for_capacity"] == 1
    text = format_status(data)
    assert "0 running" in text
    assert "1 paid, held for spend capacity" in text


def test_a_quote_promise_counts_the_paid_jobs_held_ahead(capped):
    from solvent.capacity import report as capacity_report
    from solvent.turnaround import quotable_promise

    assert quotable_promise(capped.t)["held_ahead"] == 0
    _order(capped, "J1")
    _order(capped, "J2")  # held
    found = quotable_promise(capped.t)
    per_day = capacity_report(capped.t)["ceiling_jobs_per_day"]
    assert found["held_ahead"] == 1
    assert found["seconds"] == pytest.approx(86_400 / per_day, rel=0.01)
    # Too little history for a measured promise, but the backlog is known.
    assert found["text"].startswith("at least ")
    assert "1 paid job(s) ahead are waiting for spend capacity" in found["text"]


def test_with_history_the_backlog_is_added_to_the_measured_promise(capped, monkeypatch):
    from solvent import turnaround

    monkeypatch.setattr(turnaround, "promise_seconds", lambda rows, **kw: 600.0)
    assert turnaround.quotable_promise(capped.t)["text"] == "within 10 minutes"
    _order(capped, "J1")
    _order(capped, "J2")
    found = turnaround.quotable_promise(capped.t)
    assert found["seconds"] > 600
    assert found["text"].startswith("within ") and "1 paid job(s) ahead" in found["text"]
