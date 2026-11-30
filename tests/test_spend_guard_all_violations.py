"""Regression: a denied spend reports *every* rule it breaks, not just the first.

The guard used to return on the first violated rule, so an operator who fixed
that limit only found the next one on the following attempt. ``rule`` and
``reason`` stay the primary (first) violation for backward compatibility.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from solvent.guardrails import Decision, GuardrailError, Guardrails, SpendPolicy


@pytest.fixture
def guard():
    treasury = MagicMock()
    treasury.balance_cents.return_value = 100_000
    treasury.entries = []
    return Guardrails(treasury, SpendPolicy())


def test_denial_lists_every_violated_rule_in_priority_order(guard):
    # Off-allowlist vendor, over the $50 per-txn cap, over the $150 job envelope,
    # over the $100 vendor day cap and on an unprofitable job: five rules at once.
    decision = guard.evaluate(20_000, "shady-vendor", projected_job_margin_cents=-1, job_id="J1")

    assert not decision.allowed
    assert decision.rules == [
        "vendor_allowlist",
        "max_txn_cap",
        "vendor_daily_budget",
        "roi",
        "job_budget",
    ]
    # Primary fields are unchanged: still the first violation.
    assert decision.rule == "vendor_allowlist"
    assert decision.reason == "vendor 'shady-vendor' not on allowlist"
    assert decision.reasons[0] == decision.reason
    assert len(decision.violations) == 5


def test_single_violation_keeps_the_old_shape(guard):
    decision = guard.evaluate(6_000, "nvidia-nemotron")
    assert decision.rule == "max_txn_cap"
    assert decision.rules == ["max_txn_cap"]
    assert decision.summary == decision.reason


def test_as_dict_carries_rules_and_violations_and_is_json_safe(guard):
    data = guard.evaluate(6_000, "shady-vendor").as_dict()
    assert data["rule"] == "vendor_allowlist"
    assert data["rules"] == ["vendor_allowlist", "max_txn_cap"]
    assert [v["rule"] for v in data["violations"]] == data["rules"]
    json.dumps(data)


def test_allowed_spend_has_no_violations(guard):
    decision = guard.evaluate(100, "nvidia-nemotron")
    assert decision.allowed
    assert decision.violations == []
    assert decision.as_dict()["rules"] == []


def test_check_spend_error_names_every_rule(guard):
    with pytest.raises(GuardrailError) as excinfo:
        guard.check_spend(6_000, "shady-vendor")
    message = str(excinfo.value)
    assert message.startswith("vendor 'shady-vendor' not on allowlist")
    assert "exceeds per-transaction cap" in message
    assert [v.rule for v in excinfo.value.violations] == ["vendor_allowlist", "max_txn_cap"]


def test_hard_violation_never_asks_the_human_approver():
    treasury = MagicMock()
    treasury.balance_cents.return_value = 100_000
    treasury.entries = []
    approver = MagicMock(return_value="approved")
    guard = Guardrails(treasury, SpendPolicy(approval_threshold_cents=100), approver=approver)

    decision = guard.evaluate(6_000, "nvidia-nemotron")
    assert decision.rules == ["max_txn_cap"]
    approver.assert_not_called()

    held = Guardrails(treasury, SpendPolicy(approval_threshold_cents=100)).evaluate(
        200, "nvidia-nemotron"
    )
    assert held.rule == "approval_pending"
    assert held.rules == ["approval_pending"]


def test_early_denials_still_carry_their_one_violation(guard):
    decision = guard.evaluate(1.5, "nvidia-nemotron")
    assert decision.rule == "amount_type"
    assert decision.rules == ["amount_type"]
    assert Decision(False, "x", "why").violations[0].reason == "why"


def test_dashboard_shows_every_blocked_rule_escaped(tmp_path, monkeypatch):
    from solvent import dashboard

    monkeypatch.setenv("SOLVENT_HOME", str(tmp_path))
    monkeypatch.setattr(dashboard, "OUT", tmp_path / "treasury_dashboard.html")
    snapshot = {
        "capital_cents": 10000,
        "balance_cents": 10000,
        "revenue_cents": 0,
        "expense_cents": 0,
        "net_profit_cents": 0,
        "margin_pct": 0.0,
        "entries": [{"kind": "capital", "amount_cents": 10000}],
    }
    log = [
        {
            "stage": "spend_blocked",
            "job_id": "J1",
            "amount": 6000,
            "vendor": "shady-vendor",
            "memo": "m",
            "rule": "vendor_allowlist",
            "reason": "vendor 'shady-vendor' not on allowlist",
            "violations": [
                {"rule": "vendor_allowlist", "reason": "vendor 'shady-vendor' not on allowlist"},
                {"rule": "max_txn_cap", "reason": "<b>txn 6000c exceeds cap</b>"},
            ],
            "ts": 1,
        }
    ]
    dashboard.render(snapshot, log)
    status = json.loads((tmp_path / "data" / "dashboard_status.json").read_text())
    console = status["console_log_html"]
    assert "not on allowlist" in console
    assert "&lt;b&gt;txn 6000c exceeds cap&lt;/b&gt;" in console
    assert "<b>txn" not in console
