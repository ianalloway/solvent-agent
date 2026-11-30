"""Regression: the chat ``list_jobs`` tool pages instead of stopping at 10.

It used to return ``list_jobs_for_session(...)[-10:]``: a session with more
than ten jobs silently lost the older ones and the caller had no way to see
them or know they existed.
"""

from __future__ import annotations

import json
import os
from unittest.mock import patch

import pytest

from solvent.agent import Solvent
from solvent.chat import LIST_JOBS_MAX_LIMIT, _make_executor
from solvent.memory import SessionMemory
from solvent.tools import BUSINESS_TOOL_REGISTRY
from solvent.treasury import Treasury


@pytest.fixture
def env(tmp_path):
    with patch.dict(os.environ, {"SOLVENT_DELIVERY_SECRET": "x" * 32}, clear=False):
        t = Treasury(path=tmp_path / "t.db")
        t.reset()
        t.seed(10_000)
        agent = Solvent(seed_cents=10_000, fresh=False, sync_payment=False)
        agent.t = t
        memory = SessionMemory(t)
        owner = memory.get_or_create("cli", "owner")["id"]
        other = memory.get_or_create("cli", "other")["id"]
        for i in range(23):
            t.upsert_job(f"J{i:02d}", "completed", topic=f"topic {i}", job_owner_session_id=owner)
        t.upsert_job("X-other", "completed", topic="other", job_owner_session_id=other)
        yield _make_executor(agent, owner, live_search=False)


def _call(tool, **args):
    return json.loads(tool("list_jobs", args))


def test_default_page_is_newest_ten_and_says_more_exist(env):
    page = _call(env)
    assert [j["id"] for j in page["jobs"]] == [f"J{i:02d}" for i in range(22, 12, -1)]
    assert page["total"] == 23
    assert page["has_more"] is True
    assert page["next_offset"] == 10


def test_paging_reaches_every_job_exactly_once(env):
    seen, offset = [], 0
    while True:
        page = _call(env, limit=7, offset=offset)
        seen += [j["id"] for j in page["jobs"]]
        if not page["has_more"]:
            assert page["next_offset"] is None
            break
        offset = page["next_offset"]
    assert sorted(seen) == [f"J{i:02d}" for i in range(23)]
    assert len(seen) == len(set(seen))
    assert "X-other" not in seen  # still scoped to the caller's session


def test_limit_is_clamped_and_strings_are_accepted(env):
    page = _call(env, limit=10_000)
    assert page["limit"] == LIST_JOBS_MAX_LIMIT
    assert len(page["jobs"]) == 23 and page["has_more"] is False
    assert _call(env, limit="5", offset="20")["jobs"][0]["id"] == "J02"
    assert _call(env, limit=0)["limit"] == 1


def test_offset_past_the_end_is_an_empty_last_page(env):
    page = _call(env, offset=500)
    assert page["jobs"] == [] and page["has_more"] is False and page["total"] == 23


@pytest.mark.parametrize("bad", [-1, "abc", True, 1.5, [3]])
def test_invalid_paging_args_return_an_error(env, bad):
    assert "error" in _call(env, offset=bad)
    assert "error" in _call(env, limit=bad)


def test_tool_registry_advertises_paging():
    meta = BUSINESS_TOOL_REGISTRY["list_jobs"]
    assert meta["parameters"] == {"limit": "integer", "offset": "integer"}
    assert "has_more" in meta["description"]


@pytest.mark.parametrize("huge", [2**63, 10**30, "99999999999999999999"])
def test_huge_paging_args_are_an_error_not_a_crash(env, huge):
    # SQLite integers are 64-bit: an unbounded offset raised OverflowError out
    # of the tool, which the chat loop does not catch.
    assert "error" in _call(env, offset=huge)
    assert "error" in _call(env, limit=huge)
