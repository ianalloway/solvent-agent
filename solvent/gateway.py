"""OpenClaw-style channel gateway: route inbound messages, dispatch outbound."""

from __future__ import annotations

import contextlib
import os
from collections.abc import Callable

from . import ops, pairing
from .agent import Solvent
from .chat import format_job_notification, handle_message
from .memory import SessionMemory, telegram_session_key
from .money import dollars_to_cents
from .rate_limit import RateLimiter
from .treasury import fmt

_outbound_handlers: dict[str, Callable[[str, str], None]] = {}
_rate_limiter = RateLimiter()

with contextlib.suppress(Exception):
    _rate_limiter.cleanup()


def register_outbound(channel: str, handler: Callable[[str, str], None]) -> None:
    _outbound_handlers[channel] = handler


def notify(channel: str, external_id: str, text: str) -> None:
    handler = _outbound_handlers.get(channel)
    if handler:
        handler(external_id, text)
    if channel == "dashboard":
        try:
            from .notifications import enqueue_chat

            enqueue_chat(channel, external_id, text)
        except Exception:
            pass


#: Commands that answer from local state without calling the model; only these
#: skip the per-user rate limit. Everything else, /quote included, is counted.
RATE_EXEMPT_COMMANDS = frozenset({"/help", "/status", "/jobs"})


def _rate_ok(user_key: str) -> bool:
    allowed, _reason = _rate_limiter.check(user_key)
    return allowed


class Gateway:
    def __init__(self, agent: Solvent | None = None):
        self.agent = agent or Solvent(seed_cents=10_000, fresh=False, sync_payment=False)
        self.memory = SessionMemory(self.agent.t)

    def handle_inbound(
        self,
        channel: str,
        external_id: str,
        text: str,
        *,
        user_label: str | None = None,
        chat_id: str | None = None,
        chat_type: str | None = None,
    ) -> str:
        user_key = f"{channel}:{external_id}"
        if _rate_limiter.is_banned(user_key):
            return "You are temporarily blocked from messaging this bot."

        stripped = text.strip()
        is_command = stripped.startswith("/")
        command = stripped.split(maxsplit=1)[0].lower() if is_command else ""

        if command not in RATE_EXEMPT_COMMANDS and not _rate_ok(user_key):
            return "Rate limit exceeded. Please wait before sending more messages."

        if channel == "telegram" and not pairing.is_allowed(external_id, user_label):
            if text.strip().lower().startswith("/start"):
                code = pairing.request_pairing(external_id, user_label)
                return (
                    f"Pairing required. Your code: {code}\n"
                    "Ask the operator to run: python -m solvent pairing approve " + code
                )
            return "Pairing required. Send /start to get a pairing code."

        # Adapter metadata comes from the authenticated Telegram update. Missing
        # metadata never grants operator trust, including for older callers.
        scope_type = chat_type if chat_id is not None and chat_type else "unknown"
        telegram_operator = channel == "telegram" and ops.is_operator(
            channel, external_id, chat_type=scope_type
        )
        session_key = external_id
        if channel == "telegram":
            session_key = telegram_session_key(
                external_id,
                str(chat_id) if chat_id is not None else external_id,
                scope_type,
                operator=telegram_operator,
            )
        session = self.memory.get_or_create(channel, session_key, user_label)

        if is_command:
            return self._handle_command(
                channel,
                external_id,
                text.strip(),
                session,
                chat_type=scope_type,
                telegram_operator=telegram_operator,
            )

        return handle_message(
            session["id"],
            text,
            agent=self.agent,
            memory=self.memory,
            channel=channel,
            telegram_operator=telegram_operator,
        )

    def _handle_command(
        self,
        channel: str,
        external_id: str,
        text: str,
        session: dict,
        *,
        chat_type: str = "unknown",
        telegram_operator: bool = False,
    ) -> str:
        parts = text.split(maxsplit=1)
        cmd = parts[0].lower()
        arg = parts[1] if len(parts) > 1 else ""

        if cmd in ("/help", "/start"):
            lines = [
                "SOLVENT research business bot.",
                "/jobs — recent jobs",
                "/quote <topic> | <budget_usd> — margin preview",
            ]
            # The business's own numbers are only listed to whoever may read them.
            if ops.is_operator(channel, external_id, chat_type=chat_type):
                lines += [
                    "",
                    "Operator:",
                    "/status — treasury snapshot",
                    "/pair qr — mint a one-time pairing token (QR)",
                    "/approvals — held spends and orders waiting on you",
                    "/approve <job> — let a held spend or order through",
                    "/deny <job> [reason] — refuse it (a paid job is refunded)",
                ] + ops.help_lines()
            lines += ["", "Or chat naturally to commission a research brief."]
            return "\n".join(lines)

        if cmd in ("/approvals", "/approve", "/deny"):
            if not ops.is_operator(channel, external_id, chat_type=chat_type):
                return "That command is operator-only."
            from . import approvals

            return approvals.chat(cmd, arg, self.agent.t, operator=f"{channel}:{external_id}")

        ops_answer = ops.handle(
            cmd,
            channel=channel,
            external_id=external_id,
            treasury=self.agent.t,
            chat_type=chat_type,
        )
        if ops_answer is not None:
            return ops_answer
        if cmd == "/status":
            if not ops.is_operator(channel, external_id, chat_type=chat_type):
                return "That command is operator-only."
            s = self.agent.t.snapshot()
            return (
                f"Balance: {fmt(s['balance_cents'])}\n"
                f"Revenue: {fmt(s['revenue_cents'])}\n"
                f"Margin: {s['margin_pct']}%"
            )
        if cmd == "/jobs":
            jobs = self.agent.t.list_jobs_for_session(session["id"])[-5:]
            if not jobs:
                return "No jobs yet."
            return "\n".join(
                f"{j['id']}: {j.get('status')} — {(j.get('topic') or '')[:40]}" for j in jobs
            )
        if cmd == "/pair" and arg.strip().lower() == "qr":
            if channel == "telegram" and pairing.dm_policy() == "open":
                # With an open DM policy any Telegram user reaches this command;
                # minting a pairing token is an operator action.
                return (
                    "Pairing QR codes are not available over an open Telegram DM policy. "
                    "Use /pair qr from the dashboard chat, or set SOLVENT_TELEGRAM_DM_POLICY=pairing."
                )
            if not ops.is_operator(channel, external_id, chat_type=chat_type):
                return "That command is operator-only."
            token = self.agent.t.create_openclaw_token(ttl=600)
            from . import qr as _qr

            host = (
                os.environ.get("SOLVENT_BASE_URL", "")
                .replace("http://", "")
                .replace("https://", "")
                .split("/")[0]
            )
            try:
                port = int(host.split(":")[-1]) if ":" in host else 443
                host = host.split(":")[0]
            except ValueError:
                port = 443
            return _qr.render_token(token, host=host, port=port)

        if cmd == "/quote":
            if "|" not in arg:
                return "Usage: /quote topic | 50.00"
            topic, budget_s = [x.strip() for x in arg.split("|", 1)]
            try:
                cents = dollars_to_cents(budget_s)
            except ValueError:
                return "Usage: /quote topic | 50.00"

            prompt = f"Quote a brief on '{topic}' with budget_cents={cents}. Use quote_brief tool."
            return handle_message(
                session["id"],
                prompt,
                agent=self.agent,
                memory=self.memory,
                channel=channel,
                telegram_operator=telegram_operator,
            )

        return f"Unknown command {cmd[:32]}. Send /help for the list of commands."

    def on_job_event(self, event: dict) -> None:
        """Push job lifecycle updates to sessions watching a job."""
        jid = event.get("job_id")
        if not jid:
            return

        # Push formatted receipt to the Telegram / dashboard session that owns the job.
        if event.get("stage") in ("receipt_ready", "refund_receipt_ready"):
            receipt_text = event.get("receipt", "")
            if receipt_text:
                try:
                    for sess in self.agent.t.list_chat_sessions_by_channel("telegram"):
                        if sess.get("notify_job_id") == jid:
                            notify("telegram", sess["external_id"], receipt_text)
                    for sess in self.agent.t.list_chat_sessions_by_channel("dashboard"):
                        if sess.get("notify_job_id") == jid:
                            notify("dashboard", sess["external_id"], receipt_text)
                except Exception:
                    pass
            return

        msg = format_job_notification(event)
        if not msg:
            return
        for sess in self.agent.t.list_chat_sessions_by_channel("telegram"):
            if sess.get("notify_job_id") == jid:
                notify("telegram", sess["external_id"], msg)
        for sess in self.agent.t.list_chat_sessions_by_channel("dashboard"):
            if sess.get("notify_job_id") == jid:
                notify("dashboard", sess["external_id"], msg)


_default_gateway: Gateway | None = None


def get_gateway() -> Gateway:
    global _default_gateway
    if _default_gateway is None:
        _default_gateway = Gateway()
    return _default_gateway


def handle_job_event(event: dict) -> None:
    get_gateway().on_job_event(event)
