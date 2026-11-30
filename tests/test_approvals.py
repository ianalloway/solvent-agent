"""Held spends wait for the operator; approvals and denials, from the CLI and chat."""

import json
import time
from unittest.mock import patch

import pytest

from solvent import approvals, push
from solvent.agent import Solvent
from solvent.alerts import CRITICAL, OK, WARN, check_approvals
from solvent.guardrails import (
    AWAITING_APPROVAL,
    ApprovalRequest,
    Guardrails,
    SpendPolicy,
    hold_for_approval,
    stored_approver,
)
from solvent.queue import list_claimable

JOB = {"topic": "Lithium supply outlook", "budget_cents": 4900}


@pytest.fixture
def home(tmp_path, monkeypatch):
    from solvent import treasury as treasury_mod

    monkeypatch.setenv("SOLVENT_HOME", str(tmp_path))
    monkeypatch.setenv("SOLVENT_WORKSPACE", str(tmp_path / "workspace"))
    monkeypatch.setenv("SOLVENT_FORCE_STRIPE_SIMULATE", "1")
    monkeypatch.setenv("SOLVENT_DELIVERY_SECRET", "x" * 40)
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    for name in (push.HOOKS_URL_ENV, push.HOOKS_TOKEN_ENV, push.EVENTS_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(treasury_mod, "DB_PATH", tmp_path / "solvent.db")
    (tmp_path / ".solvent").mkdir()
    return tmp_path


def _policy(home, **rules):
    (home / ".solvent" / "spend_policy.json").write_text(json.dumps(rules))


@pytest.fixture
def agent(home):
    _policy(home, approval_threshold_cents=1)
    return Solvent(seed_cents=50_000, fresh=True)


def _order(agent, job_id, **extra):
    return agent.handle_job({"id": job_id, **JOB, "customer_email": f"{job_id}@x.test", **extra})


def _vendor_spends(t, job_id):
    return sorted(
        (e.vendor, e.amount_cents) for e in t.entries if e.kind == "expense" and e.job_id == job_id
    )


# --- a held spend parks the paid job -------------------------------------------


def test_a_held_spend_parks_the_job_without_a_refund(agent):
    event = _order(agent, "J1")
    t = agent.t
    assert event["stage"] == "spend_held" and event["pending_cents"] > 0
    assert t.get_job("J1")["status"] == AWAITING_APPROVAL
    assert t.job_refund_cents("J1") == 0 and _vendor_spends(t, "J1") == []
    assert "J1" not in {job["id"] for job in list_claimable(t)}
    (row,) = approvals.pending(t)
    assert row["kind"] == "spend" and row["amount_cents"] == event["pending_cents"]
    assert len(row["vendors"]) == len(t.list_spend_approvals("pending")) > 1


def test_a_parked_job_does_not_resume_on_its_own(agent):
    _order(agent, "J1")
    assert agent.advance_job("J1")["stage"] == AWAITING_APPROVAL
    assert _vendor_spends(agent.t, "J1") == []


def test_one_approval_finishes_the_whole_job_without_refulfilling(agent, monkeypatch):
    from solvent import service

    calls = []
    real = service.fulfill
    monkeypatch.setattr(service, "fulfill", lambda job: calls.append(job["id"]) or real(job))
    held = _order(agent, "J1")
    done = approvals.approve(agent.t, "J1", operator="test")
    assert done == {
        "job_id": "J1",
        "kind": "spend",
        "decision": "approved",
        "amount_cents": held["pending_cents"],
    }
    assert agent.t.get_job("J1")["status"] == "paid_pending_fulfill"
    assert agent.advance_job("J1")["stage"] == "booked"
    assert agent.t.get_job("J1")["status"] == "completed"
    assert sum(amount for _, amount in _vendor_spends(agent.t, "J1")) == held["pending_cents"]
    assert calls == ["J1"]
    assert approvals.pending(agent.t) == []


def test_a_denial_refunds_the_customer(agent):
    _order(agent, "J1")
    approvals.deny(agent.t, "J1", reason="too pricey", operator="test")
    agent.advance_job("J1")
    t = agent.t
    assert t.get_job("J1")["status"] == "failed"
    assert t.job_refund_cents("J1") == 4900
    assert {row["status"] for row in t.list_spend_approvals()} == {"denied"}
    (event,) = [e for e in t.list_events("J1") if e["stage"] == "spend_denied"]
    assert json.loads(event["payload_json"])["reason"] == "too pricey"


@pytest.mark.parametrize(
    "job_id,message",
    [("J404", "not found"), ("../x", "not a job id"), ("J-done", "is not waiting on you")],
)
def test_bad_decisions_are_refused(agent, job_id, message, home):
    _policy(home)
    Solvent(seed_cents=0).handle_job({"id": "J-done", **JOB, "customer_email": "d@x.test"})
    for decide in (approvals.approve, approvals.deny):
        with pytest.raises(approvals.ApprovalError, match=message):
            decide(agent.t, job_id)


# --- the approver --------------------------------------------------------------


def test_stored_approver_reads_decisions_and_covers_up_to_the_amount(agent):
    t, decide = agent.t, stored_approver(agent.t)
    request = ApprovalRequest(20, "vendor-a", "J1", 1)
    assert decide(request) == "held"
    t.request_spend_approval("J1", "vendor-a", 20)
    assert decide(request) == "held"
    t.decide_spend_approvals("J1", "approved", "test")
    assert decide(request) == "approved"
    assert decide(ApprovalRequest(21, "vendor-a", "J1", 1)) == "held"
    t.request_spend_approval("J1", "vendor-a", 21)
    assert t.get_spend_approval("J1", "vendor-a")["status"] == "pending"
    t.decide_spend_approvals("J1", "denied", "test")
    assert decide(ApprovalRequest(5, "vendor-a", "J1", 1)) == "denied"
    assert decide(ApprovalRequest(5, "vendor-a", None, 1)) == "held"


def test_what_if_evaluations_never_file_requests(agent):
    guard = Guardrails(agent.t, SpendPolicy(approval_threshold_cents=1))
    decision = guard.evaluate(5, "nvidia-nemotron", job_id="J9")
    assert decision.pending_approval and agent.t.list_spend_approvals() == []


def test_default_approver_depends_on_the_treasury(agent):
    assert Guardrails(agent.t).approver is not hold_for_approval
    assert Guardrails(object(), SpendPolicy()).approver is hold_for_approval


# --- intake holds ----------------------------------------------------------------


@pytest.fixture
def held_order(home):
    (home / ".solvent" / "intake_policy.json").write_text('{"max_budget_cents": 2000}')
    agent = Solvent(seed_cents=50_000, fresh=True)
    assert _order(agent, "J-big")["stage"] == "declined"
    return agent


def test_oversized_orders_wait_and_can_be_approved(held_order):
    t = held_order.t
    (row,) = approvals.pending(t)
    assert row == {**row, "kind": "intake", "job_id": "J-big", "amount_cents": 4900}
    assert approvals.approve(t, "J-big")["kind"] == "intake"
    assert t.get_job("J-big")["status"] == "pending_quote"
    held_order.advance_job("J-big")
    assert t.get_job("J-big")["status"] == "completed"


def test_oversized_orders_can_be_rejected(held_order):
    approvals.deny(held_order.t, "J-big", reason="not for us")
    assert held_order.t.get_job("J-big")["status"] == "cancelled"
    assert approvals.pending(held_order.t) == []


def test_routine_intake_declines_are_not_waiting_on_anyone(home):
    agent = Solvent(seed_cents=50_000, fresh=True)
    _order(agent, "J1")
    assert _order(agent, "J2", customer_email="J1@x.test")["stage"] == "declined"
    assert approvals.pending(agent.t) == []


# --- chat ------------------------------------------------------------------------


def test_chat_lists_and_decides(agent):
    from solvent.gateway import Gateway

    _order(agent, "J1")
    gw = Gateway(agent=agent)
    listing = gw.handle_inbound("dashboard", "op", "/approvals")
    assert listing.startswith("J1: vendor spend $") and "Reply /approve <job>" in listing
    assert "Lithium" not in listing and "@x.test" not in listing
    assert gw.handle_inbound("dashboard", "op", "/approve") == "Usage: /approve <job id>"
    assert gw.handle_inbound("dashboard", "op", "/approve J1").startswith("Approved the $")
    assert gw.handle_inbound("dashboard", "op", "/approve J1") == (
        "job J1 is not waiting on you (status paid_pending_fulfill)"
    )
    assert gw.handle_inbound("dashboard", "op", "/approvals") == "Nothing is waiting on you."
    (event,) = [e for e in agent.t.list_events("J1") if e["stage"] == "spend_approved"]
    assert json.loads(event["payload_json"])["operator"] == "dashboard:op"


@pytest.mark.parametrize("command", ["/approvals", "/approve J1", "/deny J1 nope"])
def test_chat_approvals_are_operator_only(agent, monkeypatch, command):
    from solvent.gateway import Gateway

    monkeypatch.setenv("SOLVENT_OPERATOR_IDS", "100")
    _order(agent, "J1")
    gw = Gateway(agent=agent)
    with patch("solvent.pairing.is_allowed", return_value=True):
        reply = gw.handle_inbound("telegram", "200", command, chat_id="200", chat_type="private")
        assert reply == "That command is operator-only."
        assert agent.t.get_job("J1")["status"] == AWAITING_APPROVAL
        ok = gw.handle_inbound("telegram", "100", "/approvals", chat_id="100", chat_type="private")
    assert ok.startswith("J1: vendor spend")


# --- alerts, pushes and the CLI -----------------------------------------------------


def test_unanswered_approvals_escalate(agent):
    assert check_approvals(agent.t).severity == OK
    _order(agent, "J1")
    now = time.time()
    assert check_approvals(agent.t, now=now).severity == OK
    assert check_approvals(agent.t, now=now + 2 * 3600).severity == WARN
    alert = check_approvals(agent.t, now=now + 13 * 3600)
    assert alert.severity == CRITICAL and "J1" in alert.message


def test_old_intake_holds_only_warn(held_order):
    assert check_approvals(held_order.t, now=time.time() + 48 * 3600).severity == WARN


def test_holds_are_pushed_with_a_reply_hint(home, monkeypatch):
    monkeypatch.setenv(push.HOOKS_URL_ENV, "http://127.0.0.1:9/hooks")
    monkeypatch.setenv(push.HOOKS_TOKEN_ENV, "t")
    (home / ".solvent" / "intake_policy.json").write_text('{"max_budget_cents": 10000}')
    _policy(home, approval_threshold_cents=1)
    agent = Solvent(seed_cents=50_000, fresh=True)
    _order(agent, "J1")
    _order(agent, "J-big", budget_cents=20_000)
    _order(agent, "J1-dup", customer_email="J1@x.test")
    texts = [r["text"] for r in agent.t.due_pushes(time.time() + 1, 20)]
    assert any(
        "paid job J1 is waiting for you to approve" in x and "reply /approve J1 or /deny J1" in x
        for x in texts
    )
    assert "SOLVENT: order J-big ($200.00) is above the automatic limit" in " ".join(texts)
    assert not any("J1-dup" in x for x in texts)


def test_cli(agent, capsys):
    _order(agent, "J1")
    approvals.main([])
    assert capsys.readouterr().out.startswith("J1: vendor spend $")
    approvals.main(["--json"])
    assert json.loads(capsys.readouterr().out)[0]["job_id"] == "J1"
    approvals.main(["deny", "J1", "--reason", "no"])
    assert capsys.readouterr().out.startswith("Denied the vendor spend for J1.")
    with pytest.raises(SystemExit) as exc:
        approvals.main(["approve", "J1"])
    assert exc.value.code == 1 and "not waiting on you" in capsys.readouterr().err


def test_awaiting_approval_counts_as_open_and_stuck(agent):
    from solvent.doctor import run_checks
    from solvent.status import _STATUS_LABELS

    _order(agent, "J1")
    assert next(c for c in run_checks() if c["name"] == "stuck_jobs")["detail"] == "1 stuck"
    assert _STATUS_LABELS[AWAITING_APPROVAL] == "awaiting approval"
