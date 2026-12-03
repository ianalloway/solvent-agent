"""Seeded fuzzing of the chat tool executor.

The model picks tool names and arguments, and a customer can steer the model.
Whatever it sends, a tool call must return a string for the model to read,
never raise (an exception fails the whole chat turn), and never book money or
show a customer another session's jobs.
"""

from __future__ import annotations

import json
import os
import random
from unittest.mock import patch

import pytest

from solvent import tools
from solvent.agent import Solvent
from solvent.chat import TOOL_CRASH_LOG, _make_executor
from solvent.memory import SessionMemory
from solvent.treasury import Treasury

from .test_fuzz_public_endpoints import _scalar, _text, _value

CASES = int(os.environ.get("SOLVENT_FUZZ_CASES", "150"))
TOOL_NAMES = sorted({*tools.BUSINESS_TOOL_REGISTRY, *tools.ALLOWED_TOOLS})
ARG_KEYS = [
    "job_id",
    "limit",
    "offset",
    "topic",
    "budget_cents",
    "budget",
    "customer_email",
    "query",
    "symbol",
    "text",
    "context",
    "id",
]


@pytest.fixture
def setup(tmp_path):
    env = {
        "SOLVENT_HOME": str(tmp_path),
        "SOLVENT_DELIVERY_SECRET": "x" * 32,
        "SOLVENT_FORCE_STRIPE_SIMULATE": "1",
    }
    with patch.dict(os.environ, env, clear=False):
        os.environ.pop("NVIDIA_API_KEY", None)
        t = Treasury(path=tmp_path / "t.db")
        t.reset()
        t.seed(10_000)
        agent = Solvent(seed_cents=10_000, fresh=False, sync_payment=False)
        agent.t = t
        memory = SessionMemory(t)
        mine = memory.get_or_create("cli", "customer")["id"]
        other = memory.get_or_create("cli", "someone-else")["id"]
        t.upsert_job("MINE", "completed", topic="my brief", job_owner_session_id=mine)
        t.upsert_job("THEIRS", "completed", topic="secret topic", job_owner_session_id=other)
        yield agent, t, mine


def _args(rng: random.Random) -> dict:
    # nemotron.parse_tool_calls always hands over a dict (non-objects become {}).
    if rng.random() < 0.1:
        return {}
    keys = rng.sample(ARG_KEYS, rng.randint(1, 5))
    args = {key: _value(rng) for key in keys}
    if rng.random() < 0.3:
        args["job_id"] = rng.choice(["MINE", "THEIRS", "", "../THEIRS", "THEIRS' OR '1'='1"])
    return args


def _money(t: Treasury) -> list:
    return [(e.kind, e.amount_cents) for e in t.entries if e.kind != "capital"]


@pytest.mark.parametrize("operator", [False, True])
@pytest.mark.parametrize("seed", [11, 12])
def test_any_tool_call_returns_text_and_moves_no_money(setup, seed, operator, caplog):
    agent, t, session = setup
    rng = random.Random(seed)
    for case in range(CASES):
        # A fresh executor per case, as in chat (one per turn, with its own call cap).
        run = _make_executor(agent, session, live_search=False, operator=operator)
        caplog.clear()
        # ...and a non-empty string name.
        name = rng.choice([*TOOL_NAMES, *TOOL_NAMES, _text(rng)[:30] or "x", str(_scalar(rng))])
        args = _args(rng)
        context = f"seed={seed} case={case} tool={name!r} args={str(args)[:300]}"
        try:
            out = run(name, args)
        except Exception as exc:  # the assertion below names the case
            pytest.fail(f"{context} raised {type(exc).__name__}: {exc}")
        assert isinstance(out, str), context
        # The executor turns a crash into an error for the model; it still logs
        # one, and here any crash is a bug to fix rather than absorb.
        crashes = [r for r in caplog.records if r.msg == TOOL_CRASH_LOG]
        assert not crashes, f"{context} crashed: {crashes[0].exc_text}"
        assert "secret topic" not in out, f"{context} leaked another session's job"
    # Quoting and submitting may open checkouts, but nothing is paid or spent.
    assert _money(t) == [], _money(t)


def test_a_customer_cannot_read_another_sessions_job(setup):
    agent, _, session = setup
    run = _make_executor(agent, session, live_search=False)
    assert json.loads(run("job_status", {"job_id": "MINE"}))["job"]["status"] == "completed"
    assert "error" in json.loads(run("job_status", {"job_id": "THEIRS"}))
    listed = json.loads(run("list_jobs", {}))
    assert [job["id"] for job in listed["jobs"]] == ["MINE"]


def test_a_crashing_tool_becomes_an_error_the_model_can_read(setup, caplog, monkeypatch):
    agent, _, session = setup
    run = _make_executor(agent, session, live_search=False)

    def explode(*a, **kw):
        raise RuntimeError("internal detail /srv/secret.db")

    monkeypatch.setattr(agent.t, "get_job_for_session", explode)
    out = json.loads(run("job_status", {"job_id": "MINE"}))
    assert out == {"error": "job_status failed; try again or answer without it"}
    assert "secret" not in json.dumps(out)  # exception text is logged, never returned
    assert [r.msg for r in caplog.records] == [TOOL_CRASH_LOG]


@pytest.mark.parametrize("budget", [{"x": 1}, [4900], "lots", True, -1, 10**12, 4.5])
def test_a_bad_budget_is_an_argument_error(setup, budget):
    agent, _, session = setup
    run = _make_executor(agent, session, live_search=False)
    for tool in ("quote_brief", "submit_brief"):
        out = json.loads(run(tool, {"topic": "Lithium", "budget_cents": budget}))
        assert out["error"].startswith(f"invalid arguments for {tool}: budget_cents")


def test_summarize_works_from_chat(setup):
    # Chat passed the model as complete(...)[0], a bare string, which summarize
    # unpacks as (text, usage): every real call raised "too many values".
    agent, _, session = setup
    run = _make_executor(agent, session, live_search=False)
    out = run("summarize", {"text": "Lithium prices fell 20% while supply grew."})
    assert out and "error" not in out
