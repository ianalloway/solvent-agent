"""Conversational harness + business tools for gateway channels."""

from __future__ import annotations

import json
import logging
import os
import re
import uuid
from contextlib import nullcontext

from . import nemotron, tools
from .agent import Solvent
from .memory import SessionMemory
from .money import dollars_to_cents
from .pricing import quote
from .security import InputValidationError, PromptInjectionError, sanitise_prompt_input
from .treasury import fmt
from .workspace import build_chat_system_prompt, ensure_workspace

# Bounded character classes and limited whitespace avoid polynomial backtracking
# on long attacker-controlled chat input (CodeQL py/polynomial-redos).
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,253}\.[A-Za-z]{2,63}")
_BUDGET_RE = re.compile(
    r"(?:budget|pay|spend)(?:[ \t]{0,8})[:\\$]?(?:[ \t]{0,8})\$?(\d{1,9}(?:\.\d{1,2})?)",
    re.IGNORECASE,
)
_MAX_SLOT_SCAN_CHARS = 4000

#: ``list_jobs`` pages through a session's jobs (newest first) instead of
#: silently truncating: default page size, and the most one call returns.
LIST_JOBS_DEFAULT_LIMIT = 10
LIST_JOBS_MAX_LIMIT = 50
_MAX_PAGE_ARG = 1_000_000_000
#: Logged when a chat tool raised something other than bad arguments (a bug).
TOOL_CRASH_LOG = "chat tool %s crashed"


class BadToolArgument(ValueError):
    """A tool argument the model sent is unusable; its message is safe to show."""


def _page_arg(args: dict, key: str, default: int) -> int:
    """A non-negative integer paging argument (ints or digit strings)."""
    value = args.get(key, default) if isinstance(args, dict) else default
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise BadToolArgument(f"{key} must be a non-negative integer")
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    if not isinstance(value, int) or value < 0:
        raise BadToolArgument(f"{key} must be a non-negative integer")
    if value > _MAX_PAGE_ARG:  # SQLite integers are 64-bit; larger values overflow
        raise BadToolArgument(f"{key} must be at most {_MAX_PAGE_ARG}")
    return value


def _cents_arg(args: dict, key: str = "budget_cents") -> int:
    """An integer-cents tool argument (ints, whole floats or digit strings)."""
    value = args.get(key, 0)
    if value is None or value == "":
        return 0
    if isinstance(value, bool):
        raise BadToolArgument(f"{key} must be whole cents")
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    if not isinstance(value, int) or not 0 <= value <= _MAX_PAGE_ARG:
        raise BadToolArgument(f"{key} must be whole cents between 0 and {_MAX_PAGE_ARG}")
    return value


def _new_chat_job_id(agent: Solvent) -> str:
    """Generate a server-owned chat job ID that does not overwrite an existing job."""
    for _ in range(10):
        job_id = "T" + uuid.uuid4().hex[:8]
        if not agent.t.get_job(job_id):
            return job_id
    return "T" + uuid.uuid4().hex


def _make_executor(agent: Solvent, session_id: str, live_search: bool, *, operator: bool = False):
    ctx = tools.ToolContext()

    def _run(name: str, args: dict) -> str:
        if name == "treasury_status":
            if not operator:
                return json.dumps({"error": "That tool is operator-only."})
            s = agent.t.snapshot()
            return json.dumps(
                {
                    "balance_cents": s["balance_cents"],
                    "revenue_cents": s["revenue_cents"],
                    "expense_cents": s["expense_cents"],
                    "margin_pct": s["margin_pct"],
                }
            )
        if name == "list_jobs":
            try:
                limit = _page_arg(args, "limit", LIST_JOBS_DEFAULT_LIMIT)
                offset = _page_arg(args, "offset", 0)
            except ValueError as exc:
                return json.dumps({"error": str(exc)})
            limit = max(1, min(limit, LIST_JOBS_MAX_LIMIT))
            jobs, total = agent.t.page_jobs_for_session(session_id, limit=limit, offset=offset)
            has_more = offset + len(jobs) < total
            return json.dumps(
                {
                    "jobs": [
                        {"id": j["id"], "status": j.get("status"), "topic": j.get("topic")}
                        for j in jobs
                    ],
                    "total": total,
                    "offset": offset,
                    "limit": limit,
                    "has_more": has_more,
                    "next_offset": offset + len(jobs) if has_more else None,
                }
            )
        if name == "job_status":
            jid = args.get("job_id", "")
            if not isinstance(jid, str) or not jid:
                return json.dumps({"error": "job not found"})
            row = agent.t.get_job_for_session(jid, session_id)
            if not row:
                return json.dumps({"error": "job not found"})
            # Customers see status fields only — not COGS / margin metrics.
            if not operator:
                public_job = {
                    "id": row.get("id"),
                    "status": row.get("status"),
                    "topic": row.get("topic"),
                    "budget_cents": row.get("budget_cents"),
                    "customer_email": row.get("customer_email"),
                    "checkout_url": None
                    if agent.t.is_legacy_nano_job(row["id"])
                    else row.get("checkout_url"),
                    "deliverable_url": row.get("deliverable_url"),
                    "error_reason": "Contact the operator for help with this job."
                    if row.get("error_reason")
                    else None,
                    "current_stage": row.get("current_stage"),
                }
                return json.dumps({"job": public_job})
            metrics = agent.t.get_metrics(jid)
            return json.dumps({"job": row, "metrics": metrics})
        if name == "quote_brief":
            job = {
                "id": "Q-preview",
                "topic": args.get("topic", ""),
                "budget_cents": _cents_arg(args),
                "est_tokens": 8000,
                "market_data_calls": 2,
                "web_search_calls": 6,
            }
            q = quote(job, agent.pricing)
            payload = {
                "accept": q.accept,
                "price_cents": q.price_cents,
                "reason": q.reason
                if operator or q.accept
                else "This budget does not cover the requested brief.",
            }
            if operator:
                payload["est_cost_cents"] = q.est_cost_cents
                payload["margin_pct"] = q.margin_pct
            return json.dumps(payload)
        if name == "submit_brief":
            topic = args.get("topic", "")
            budget = _cents_arg(args)
            email = args.get("customer_email", "client@example.com")
            job_id = _new_chat_job_id(agent)
            job = {
                "id": job_id,
                "topic": topic,
                "budget_cents": budget,
                "customer_email": email,
                "est_tokens": 8000,
                "market_data_calls": 2,
                "web_search_calls": 6,
                "context": f"Commissioned via chat session {session_id}",
                "job_owner_session_id": session_id,
            }
            result = agent.enqueue_job(job, public=not operator)
            if result.get("stage") not in ("declined", "limited", "duplicate") and not result.get(
                "error"
            ):
                agent.t.update_chat_session(session_id, notify_job_id=job_id, pending_job_json="")
            if result.get("url"):
                return json.dumps(
                    {
                        "job_id": job_id,
                        "checkout_url": result.get("url"),
                        "stage": result.get("stage", "invoice"),
                    }
                )
            if not operator:
                result = {
                    "job_id": job_id,
                    "stage": result.get("stage", "received"),
                    "reason": "This request cannot be accepted right now.",
                }
            return json.dumps(result)
        if name in tools.ALLOWED_TOOLS:
            return tools.dispatch(
                name,
                args,
                ctx,
                nemotron.complete,  # tools unpack (text, usage), as in fulfilment
                live_search=live_search,
            )
        return json.dumps({"error": f"unknown tool {name!r}"})

    def run(name: str, args: dict) -> str:
        # The model chooses the arguments and a customer can steer the model. A
        # tool that raises must not fail the whole chat turn: the model gets an
        # error to read instead. Exception text is logged, never returned.
        try:
            return _run(name, args)
        except BadToolArgument as exc:
            return json.dumps({"error": f"invalid arguments for {name}: {exc}"[:300]})
        except Exception:
            logging.getLogger(__name__).exception(TOOL_CRASH_LOG, name)
            return json.dumps({"error": f"{name} failed; try again or answer without it"})

    return run


def _load_pending(agent: Solvent, session_id: str) -> dict:
    sess = agent.t.get_chat_session(session_id)
    if not sess or not sess.get("pending_job_json"):
        return {}
    try:
        return json.loads(sess["pending_job_json"])
    except json.JSONDecodeError:
        return {}


def _save_pending(agent: Solvent, session_id: str, pending: dict) -> None:
    agent.t.update_chat_session(session_id, pending_job_json=json.dumps(pending))


def _merge_commission_slots(agent: Solvent, session_id: str, text: str) -> dict:
    """Accumulate topic/budget/email across turns for brief commissioning."""
    pending = _load_pending(agent, session_id)
    if len(text) > _MAX_SLOT_SCAN_CHARS:
        text = text[:_MAX_SLOT_SCAN_CHARS]
    lower = text.lower()
    if any(k in lower for k in ("brief", "commission", "research on", "report on")):
        pending.setdefault("intent", "commission")
    if "topic" in lower and ":" in text:
        _, topic = text.split(":", 1)
        pending["topic"] = topic.strip()[:200]
    elif pending.get("intent") and len(text) > 10 and "topic" not in pending:
        pending.setdefault("topic", text.strip()[:200])
    m = _BUDGET_RE.search(text)
    if m:
        pending["budget_cents"] = dollars_to_cents(m.group(1))
    em = _EMAIL_RE.search(text)
    if em:
        pending["customer_email"] = em.group(0)
    if pending:
        _save_pending(agent, session_id, pending)
    return pending


def _pending_prompt(pending: dict) -> str:
    if not pending or pending.get("intent") != "commission":
        return ""
    have = []
    need = []
    for key, label in (
        ("topic", "topic"),
        ("budget_cents", "budget_cents"),
        ("customer_email", "customer_email"),
    ):
        if pending.get(key):
            have.append(f"{label}={pending[key]}")
        else:
            need.append(label)
    if not need:
        return (
            "Pending commission slots are complete: "
            + ", ".join(have)
            + ". Confirm with the user before submit_brief."
        )
    return (
        "Pending commission (slot-filling): have "
        + (", ".join(have) if have else "nothing yet")
        + f"; still need: {', '.join(need)}."
    )


def handle_message(
    session_id: str,
    text: str,
    *,
    agent: Solvent | None = None,
    memory: SessionMemory | None = None,
    channel: str = "cli",
    telegram_operator: bool = False,
) -> str:
    """Run one conversational turn; returns assistant reply text."""
    ensure_workspace()
    agent = agent or Solvent(seed_cents=10_000, fresh=False, sync_payment=False)
    memory = memory or SessionMemory(agent.t)
    system_prompt = build_chat_system_prompt(channel, telegram_operator=telegram_operator)

    try:
        text = sanitise_prompt_input(text, field_name="message", max_len=4000)
    except (PromptInjectionError, InputValidationError) as exc:
        logging.getLogger(__name__).warning("chat message rejected: %s", exc)
        return "Message rejected."

    memory.append(session_id, "user", text)
    pending = _merge_commission_slots(agent, session_id, text)
    history = memory.format_for_prompt(session_id, limit=20)
    live_search = os.environ.get("SOLVENT_LIVE_SEARCH", "").strip() in (
        "1",
        "true",
        "yes",
    )

    catalog = {**tools.TOOL_REGISTRY, **tools.BUSINESS_TOOL_REGISTRY}
    operator = channel in ("cli", "interactive", "dashboard") or (
        channel == "telegram" and telegram_operator
    )
    if not operator:
        catalog.pop("treasury_status", None)
        # Customers must not trigger metered live search against the treasury.
        live_search = False
    executor = _make_executor(agent, session_id, live_search, operator=operator)
    tool_lines = "\n".join(
        f"- {name}: {meta.get('description', '')}" for name, meta in catalog.items()
    )

    slot_hint = _pending_prompt(pending)
    user = (
        f"Conversation so far:\n{history}\n\n"
        f"Available tools: {', '.join(sorted(catalog))}\n"
        f"{tool_lines}\n"
    )
    if slot_hint:
        user += f"\n{slot_hint}\n"
    user += f"\nUser: {text}"

    tool_budget = tools.MAX_TOOL_CALLS
    # Non-operators always use the offline stub so chat cannot burn unscoped
    # Nemotron / LLM spend against the shop treasury.
    complete_ctx = nemotron.force_offline() if not operator else nullcontext()
    with complete_ctx:
        return _run_chat_loop(
            agent=agent,
            memory=memory,
            session_id=session_id,
            system_prompt=system_prompt,
            user=user,
            executor=executor,
            tool_budget=tool_budget,
        )


def _run_chat_loop(
    *,
    agent: Solvent,
    memory: SessionMemory,
    session_id: str,
    system_prompt: str,
    user: str,
    executor,
    tool_budget: int,
) -> str:
    calls_made = 0
    for _ in range(6):
        reply, _ = nemotron.complete(system_prompt, user)
        calls = nemotron.parse_tool_calls(reply)
        if not calls:
            memory.append(session_id, "assistant", reply)
            return reply
        notes = []
        for name, args in calls:
            if calls_made >= tool_budget:
                notes.append(
                    f"[budget] per-turn tool-call limit ({tool_budget}) reached; "
                    "answer the user now without more tool calls."
                )
                break
            result = executor(name, args)
            calls_made += 1
            notes.append(f"[{name}] {result}")
        user = user + f"\n\nAssistant: {reply}\n\nTool results:\n" + "\n".join(notes)

    fallback = (
        "I'm having trouble completing that request. "
        "Try /status or ask for a quote with topic and budget."
    )
    memory.append(session_id, "assistant", fallback)
    return fallback


def format_job_notification(event: dict) -> str | None:
    stage = event.get("stage")
    jid = event.get("job_id", "")
    try:
        from .workspace import append_daily_memory

        if stage in ("paid", "fulfilled", "delivered", "declined"):
            append_daily_memory(f"job {jid}: {stage}")
    except Exception as exc:
        logging.getLogger(__name__).warning("format_job_notification memory append failed: %s", exc)
    if stage == "paid":
        return (
            f"Payment received for job {jid} ({fmt(event.get('amount', 0))}). Fulfillment starting."
        )
    if stage == "fulfilled":
        return f"Job {jid} fulfilled. Report saved."
    if stage == "delivered":
        return f"Your brief for {jid} is ready: {event.get('url', '')}"
    if stage == "declined":
        return f"Job {jid} declined. Contact the operator for options."
    if stage == "payment_pending":
        return f"Awaiting payment for {jid}: {event.get('url', '')}"
    return None
