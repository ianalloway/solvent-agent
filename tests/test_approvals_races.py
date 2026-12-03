"""Held-spend decisions under repetition and concurrency.

An approval resumes a paid job (the vendor is paid, the brief delivered) and a
denial refunds the customer. Either must happen at most once per job, however
the decisions arrive: twice, both at once, or after the job moved on.
"""

from __future__ import annotations

import threading

import pytest

from solvent import approvals
from solvent.guardrails import AWAITING_APPROVAL
from solvent.treasury import REFUND_VENDOR

from .test_approvals import JOB, _order, _vendor_spends, agent, home  # noqa: F401


def _paid_vendors(t, job_id):
    """Vendor spends, excluding the customer refund (booked as an expense too)."""
    return [(v, a) for v, a in _vendor_spends(t, job_id) if v != REFUND_VENDOR]


def _revenue(t, job_id):
    return sum(e.amount_cents for e in t.entries if e.kind == "revenue" and e.job_id == job_id)


@pytest.mark.parametrize(
    "first,second",
    [("approve", "approve"), ("approve", "deny"), ("deny", "deny"), ("deny", "approve")],
)
def test_a_second_decision_is_refused(agent, first, second):  # noqa: F811
    _order(agent, "J1")
    getattr(approvals, first)(agent.t, "J1", operator="test")
    with pytest.raises(approvals.ApprovalError, match="no longer waiting|not waiting"):
        getattr(approvals, second)(agent.t, "J1", operator="test")
    decided = {row["status"] for row in agent.t.list_spend_approvals()}
    assert decided == {"approved" if first == "approve" else "denied"}


def test_simultaneous_approve_and_deny_take_exactly_one_effect(agent):  # noqa: F811
    for attempt in range(10):
        job_id = f"J{attempt}"
        _order(agent, job_id)
        assert agent.t.get_job(job_id)["status"] == AWAITING_APPROVAL
        start = threading.Barrier(4)
        outcomes: list[str] = []

        def decide(kind: str, job_id: str = job_id) -> None:
            start.wait()
            try:
                getattr(approvals, kind)(agent.t, job_id, operator=kind)
                outcomes.append(kind)
            except approvals.ApprovalError:
                outcomes.append("refused")

        threads = [
            threading.Thread(target=decide, args=(kind,))
            for kind in ("approve", "deny", "approve", "deny")
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        winners = [o for o in outcomes if o != "refused"]
        assert len(winners) == 1, outcomes
        statuses = {
            row["status"] for row in agent.t.list_spend_approvals() if row["job_id"] == job_id
        }
        assert statuses == {"approved" if winners[0] == "approve" else "denied"}

        # The worker acts on the one decision, and only once however often it runs.
        for _ in range(3):
            agent.advance_job(job_id)
        t = agent.t
        if winners[0] == "approve":
            assert t.get_job(job_id)["status"] == "completed"
            assert t.job_refund_cents(job_id) == 0
            assert _paid_vendors(t, job_id) != []
        else:
            assert t.get_job(job_id)["status"] == "failed"
            assert t.job_refund_cents(job_id) == _revenue(t, job_id) == JOB["budget_cents"]
            assert _paid_vendors(t, job_id) == []  # a denied spend is never paid


def test_a_refunded_job_cannot_be_approved_into_a_free_delivery(agent):  # noqa: F811
    _order(agent, "J1")
    approvals.deny(agent.t, "J1", operator="test")
    agent.advance_job("J1")
    assert agent.t.job_refund_cents("J1") == JOB["budget_cents"]
    for decide in (approvals.approve, approvals.deny):
        with pytest.raises(approvals.ApprovalError):
            decide(agent.t, "J1", operator="test")
    with pytest.raises(ValueError):
        agent._runner.retry_job("J1")  # refunded: no free re-fulfilment either
    assert _paid_vendors(agent.t, "J1") == []
    assert agent.t.job_refund_cents("J1") == JOB["budget_cents"]


def test_a_spend_that_grew_past_its_approval_asks_again(agent):  # noqa: F811
    _order(agent, "J1")
    (vendor, *_), amount = (
        [r["vendor"] for r in agent.t.list_spend_approvals()],
        agent.t.list_spend_approvals()[0]["amount_cents"],
    )
    approvals.approve(agent.t, "J1", operator="test")
    agent.t.request_spend_approval("J1", vendor, amount + 1)
    row = agent.t.get_spend_approval("J1", vendor)
    assert row["status"] == "pending" and row["amount_cents"] == amount + 1
    # ...but a smaller or equal request leaves the decision standing.
    approvals_rows = agent.t.list_spend_approvals()
    other = next(r for r in approvals_rows if r["vendor"] != vendor)
    agent.t.request_spend_approval("J1", other["vendor"], other["amount_cents"])
    assert agent.t.get_spend_approval("J1", other["vendor"])["status"] == "approved"
