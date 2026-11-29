"""Regression: a deleted spend policy file must not silently fall back to defaults.

Deleting `.solvent/spend_policy.json` used to put the guard back on the built-in
defaults (a $50 per-transaction cap, $250/day, ...) with no warning, which can
quietly *loosen* an operator's tighter limits. Once a policy file has been
installed, its disappearance now denies every spend with ``policy_unavailable``.
"""

from __future__ import annotations

import os
from unittest import mock
from unittest.mock import MagicMock

import pytest

from solvent.guardrail_cmd import format_guardrails, gather
from solvent.guardrails import (
    ENV_REQUIRE_POLICY,
    GuardrailError,
    Guardrails,
    SpendPolicy,
    load_spend_policy,
    policy_marker_path,
)


def _guard(policy: SpendPolicy) -> Guardrails:
    treasury = MagicMock()
    treasury.balance_cents.return_value = 100_000
    treasury.entries = []
    return Guardrails(treasury, policy)


@pytest.fixture(autouse=True)
def _no_require_env(monkeypatch):
    monkeypatch.delenv(ENV_REQUIRE_POLICY, raising=False)


def test_fresh_install_without_a_policy_file_uses_documented_defaults(tmp_path):
    policy = load_spend_policy(tmp_path / "spend_policy.json")
    assert policy.invalid_reason is None
    assert policy.max_txn_cents == SpendPolicy().max_txn_cents
    assert not policy_marker_path(tmp_path / "spend_policy.json").exists()
    assert _guard(policy).evaluate(100, "nvidia-nemotron").allowed


def test_deleted_policy_file_denies_instead_of_inventing_a_50_dollar_cap(tmp_path):
    path = tmp_path / "spend_policy.json"
    path.write_text('{"max_txn_cents": 1000}', encoding="utf-8")
    tight = load_spend_policy(path)
    assert tight.max_txn_cents == 1000
    assert policy_marker_path(path).exists()
    # $20 is refused under the operator's $10 cap...
    assert _guard(tight).evaluate(2_000, "nvidia-nemotron").rule == "max_txn_cap"

    path.unlink()
    missing = load_spend_policy(path)
    assert missing.invalid_reason and "policy missing" in missing.invalid_reason
    # ...and must not become allowed under the $50 default once the file is gone.
    decision = _guard(missing).evaluate(2_000, "nvidia-nemotron")
    assert not decision.allowed
    assert decision.rule == "policy_unavailable"
    assert "policy missing" in decision.reason
    with pytest.raises(GuardrailError, match="policy missing"):
        _guard(missing).check_spend(100, "nvidia-nemotron")


def test_restoring_the_file_or_writing_empty_object_recovers(tmp_path):
    path = tmp_path / "spend_policy.json"
    path.write_text('{"max_txn_cents": 1000}', encoding="utf-8")
    load_spend_policy(path)
    path.unlink()
    assert load_spend_policy(path).invalid_reason

    path.write_text("{}", encoding="utf-8")  # explicit "use the built-in defaults"
    policy = load_spend_policy(path)
    assert policy.invalid_reason is None
    assert policy.max_txn_cents == SpendPolicy().max_txn_cents


def test_deleting_the_marker_too_returns_to_defaults_on_purpose(tmp_path):
    path = tmp_path / "spend_policy.json"
    path.write_text("{}", encoding="utf-8")
    load_spend_policy(path)
    path.unlink()
    policy_marker_path(path).unlink()
    assert load_spend_policy(path).invalid_reason is None


def test_require_env_fails_closed_even_on_a_fresh_install(tmp_path, monkeypatch):
    monkeypatch.setenv(ENV_REQUIRE_POLICY, "1")
    policy = load_spend_policy(tmp_path / "spend_policy.json")
    assert policy.invalid_reason and ENV_REQUIRE_POLICY in policy.invalid_reason
    assert _guard(policy).evaluate(100, "nvidia-nemotron").rule == "policy_unavailable"


def test_unwritable_marker_does_not_break_loading(tmp_path, monkeypatch):
    path = tmp_path / "spend_policy.json"
    path.write_text('{"max_txn_cents": 123}', encoding="utf-8")

    def boom(*_a, **_k):
        raise OSError("read-only")

    monkeypatch.setattr(type(path), "write_text", boom)
    assert load_spend_policy(path).max_txn_cents == 123


def test_doctor_and_guardrails_report_show_the_missing_policy(tmp_path):
    from solvent.doctor import run_checks

    with mock.patch.dict(os.environ, {"SOLVENT_HOME": str(tmp_path)}):
        cfg = tmp_path / ".solvent"
        cfg.mkdir()
        path = cfg / "spend_policy.json"
        path.write_text('{"max_txn_cents": 1000}', encoding="utf-8")
        assert next(c for c in run_checks() if c["name"] == "spend_policy")["ok"]
        path.unlink()

        check = next(c for c in run_checks() if c["name"] == "spend_policy")
        assert not check["ok"]
        assert "policy missing" in check["detail"]

        treasury = MagicMock()
        treasury.balance_cents.return_value = 10_000
        treasury.entries = []
        treasury.list_events.return_value = []
        data = gather(treasury, load_spend_policy(path))
        assert "policy missing" in data["policy"]["invalid_reason"]
        assert "SPENDS DENIED" in format_guardrails(data)


def test_missing_policy_denial_is_listed_in_violations(tmp_path):
    # Combines #181 (every violation is listed) with the fail-closed policy.
    path = tmp_path / "spend_policy.json"
    path.write_text("{}", encoding="utf-8")
    load_spend_policy(path)
    path.unlink()
    guard = _guard(load_spend_policy(path))

    decision = guard.evaluate(100_000, "shady-vendor")
    assert decision.rules == ["policy_unavailable"]
    assert decision.as_dict()["violations"][0]["rule"] == "policy_unavailable"
    with pytest.raises(GuardrailError) as excinfo:
        guard.check_spend(100, "nvidia-nemotron")
    assert [v.rule for v in excinfo.value.violations] == ["policy_unavailable"]
