"""SOLVENT CLI entry point: python3 -m solvent.

Commands: [serve|worker|telegram|doctor|pairing|...]
"""

import sys

from . import __version__

HELP = """\
SOLVENT — a self-funding analyst agent.

Usage: solvent <command> [options]
       solvent                 run the demo (interactive onboarding on first run)

Commands:
  (none)        run the batch demo / interactive session
  init          first-run setup: create dirs, DB, and workspace files
  status        live summary: balance, jobs, API key presence; --watch to auto-refresh
  quote         dry-run the margin gate on a job (price, cost, counter-offer)
  products      the price list, checked against current fulfilment cost
  quality       scores the quality gate gave the briefs it shipped
  connect       plug SOLVENT into an OpenClaw Gateway as a skill (--install-skill)
  notify        push job events and alerts to an OpenClaw Gateway (--test, --flush)
  backup        snapshot the treasury, config and briefs (--list, --verify, --restore)
  upgrade       check for newer version on PyPI; --check exits 1 if outdated
  jobs          list/show/retry/cancel jobs (jobs --help for sub-commands)
  backlog       rank open jobs by return on capital and fundability
  customers     lifetime value, repeat rate, and margin by customer
  funnel        win rate: submitted → quoted → paid → delivered
  turnaround    measured paid-to-delivered time and the promise it supports
  costs         estimated vs realized COGS and the calibration it implies
  simulate      run pricing + spend policy over synthetic demand, many times
  checkouts     unpaid links: age, reminders, expiry (--sweep to chase now)
  intake        the screen inbound jobs pass before they are quoted
  review        approve or reject the jobs intake held for a human
  approvals     held vendor spends and oversized orders: list, approve, deny
  optimize      search margin floor x min order for the best policy
  capacity      jobs/day ceiling and which spend rule binds it
  alerts        one health sweep; exits non-zero on anything critical
  export        ledger/jobs/metrics/customers to CSV or JSON, with a period close
  logs          tail the structured event log; -f to follow, --job/--stage to filter
  config        show/get/set/reset local configuration values
  serve         webhooks + job API + hosted briefs
  worker        resume incomplete jobs, process the queue
  telegram      long-poll the Telegram bot
  finance       income statement, unit economics, runway, forecast (alias: report)
  guardrails    spend policy in force: caps, vendor exposure, blocked spends
  reconcile     Stripe <-> ledger drift check
  doctor        stack diagnostics
  pairing       manage Telegram DM pairing codes
  workspace     seed the agent workspace (SOUL/BRAIN/AGENTS)
  retry <id>    re-run a stuck job
  webhooks      inspect the webhook event log (stats|list|failed)
  help          show this message
  version       print the installed version

Run `solvent <command> --help` where supported for command-specific options.
"""


#: Every subcommand ``main`` dispatches (tests keep this in sync with the chain).
COMMANDS = (
    "alerts",
    "approvals",
    "backlog",
    "backup",
    "capacity",
    "checkouts",
    "config",
    "connect",
    "costs",
    "customers",
    "doctor",
    "export",
    "finance",
    "funnel",
    "guardrails",
    "help",
    "init",
    "intake",
    "jobs",
    "logs",
    "notify",
    "optimize",
    "pairing",
    "products",
    "quality",
    "quote",
    "reconcile",
    "report",
    "retry",
    "review",
    "serve",
    "simulate",
    "status",
    "telegram",
    "turnaround",
    "upgrade",
    "version",
    "webhooks",
    "worker",
    "workspace",
)


def _print_version() -> None:
    print(f"solvent {__version__}")


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] in ("version", "--version", "-V"):
        _print_version()
        return
    if len(sys.argv) > 1 and sys.argv[1] in ("help", "--help", "-h"):
        print(HELP)
        return
    if len(sys.argv) > 1 and sys.argv[1] == "init":
        sys.argv.pop(1)
        from .init import main as init_main

        init_main()
    elif len(sys.argv) > 1 and sys.argv[1] == "status":
        sys.argv.pop(1)
        from .status import main as status_main

        status_main()
    elif len(sys.argv) > 1 and sys.argv[1] == "quote":
        sys.argv.pop(1)
        from .quote_cmd import main as quote_main

        quote_main()
    elif len(sys.argv) > 1 and sys.argv[1] == "connect":
        sys.argv.pop(1)
        from .openclaw import main as connect_main

        connect_main()
    elif len(sys.argv) > 1 and sys.argv[1] == "approvals":
        sys.argv.pop(1)
        from .approvals import main as approvals_main

        approvals_main()
    elif len(sys.argv) > 1 and sys.argv[1] == "notify":
        sys.argv.pop(1)
        from .push import main as notify_main

        notify_main()
    elif len(sys.argv) > 1 and sys.argv[1] == "backup":
        sys.argv.pop(1)
        from .backup import main as backup_main

        backup_main()
    elif len(sys.argv) > 1 and sys.argv[1] == "products":
        sys.argv.pop(1)
        from .products import main as products_main

        products_main()
    elif len(sys.argv) > 1 and sys.argv[1] == "quality":
        sys.argv.pop(1)
        from .quality import main as quality_main

        quality_main()
    elif len(sys.argv) > 1 and sys.argv[1] == "jobs":
        sys.argv.pop(1)
        from .job_cmd import main as jobs_main

        jobs_main()
    elif len(sys.argv) > 1 and sys.argv[1] == "upgrade":
        sys.argv.pop(1)
        from .upgrade import main as upgrade_main

        upgrade_main()
    elif len(sys.argv) > 1 and sys.argv[1] == "backlog":
        sys.argv.pop(1)
        from .backlog import main as backlog_main

        backlog_main()
    elif len(sys.argv) > 1 and sys.argv[1] == "customers":
        sys.argv.pop(1)
        from .customers import main as customers_main

        customers_main()
    elif len(sys.argv) > 1 and sys.argv[1] == "costs":
        sys.argv.pop(1)
        from .calibration import main as costs_main

        costs_main()
    elif len(sys.argv) > 1 and sys.argv[1] == "simulate":
        sys.argv.pop(1)
        from .simulate import main as simulate_main

        simulate_main()
    elif len(sys.argv) > 1 and sys.argv[1] == "checkouts":
        sys.argv.pop(1)
        from .checkout import main as checkouts_main

        checkouts_main()
    elif len(sys.argv) > 1 and sys.argv[1] == "intake":
        sys.argv.pop(1)
        from .intake import main as intake_main

        intake_main()
    elif len(sys.argv) > 1 and sys.argv[1] == "optimize":
        sys.argv.pop(1)
        from .optimize import main as optimize_main

        optimize_main()
    elif len(sys.argv) > 1 and sys.argv[1] == "capacity":
        sys.argv.pop(1)
        from .capacity import main as capacity_main

        capacity_main()
    elif len(sys.argv) > 1 and sys.argv[1] == "alerts":
        sys.argv.pop(1)
        from .alerts import main as alerts_main

        alerts_main()
    elif len(sys.argv) > 1 and sys.argv[1] == "export":
        sys.argv.pop(1)
        from .export import main as export_main

        export_main()
    elif len(sys.argv) > 1 and sys.argv[1] == "review":
        sys.argv.pop(1)
        from .review import main as review_main

        review_main()
    elif len(sys.argv) > 1 and sys.argv[1] == "funnel":
        sys.argv.pop(1)
        from .funnel import main as funnel_main

        funnel_main()
    elif len(sys.argv) > 1 and sys.argv[1] == "turnaround":
        sys.argv.pop(1)
        from .turnaround import main as turnaround_main

        turnaround_main()
    elif len(sys.argv) > 1 and sys.argv[1] == "logs":
        sys.argv.pop(1)
        from .logs import main as logs_main

        logs_main()
    elif len(sys.argv) > 1 and sys.argv[1] == "config":
        sys.argv.pop(1)
        from .config_cmd import main as config_main

        config_main()
    elif len(sys.argv) > 1 and sys.argv[1] == "serve":
        sys.argv.pop(1)
        from .server import main as serve_main

        serve_main()
    elif len(sys.argv) > 1 and sys.argv[1] == "worker":
        sys.argv.pop(1)
        from .worker import main as worker_main

        worker_main()
    elif len(sys.argv) > 1 and sys.argv[1] == "guardrails":
        sys.argv.pop(1)
        from .guardrail_cmd import main as guardrails_main

        guardrails_main()
    elif len(sys.argv) > 1 and sys.argv[1] == "reconcile":
        sys.argv.pop(1)
        from .reconcile import main as reconcile_main

        reconcile_main()
    elif len(sys.argv) > 1 and sys.argv[1] == "doctor":
        sys.argv.pop(1)
        from .doctor import main as doctor_main

        doctor_main()
    elif len(sys.argv) > 1 and sys.argv[1] == "telegram":
        sys.argv.pop(1)
        from .channels.telegram import main as telegram_main

        telegram_main()
    elif len(sys.argv) > 1 and sys.argv[1] == "pairing":
        sys.argv.pop(1)
        from .pairing import main as pairing_main

        pairing_main()
    elif len(sys.argv) > 1 and sys.argv[1] == "workspace":
        sys.argv.pop(1)
        from .workspace import main as workspace_main

        workspace_main()
    elif len(sys.argv) > 1 and sys.argv[1] == "retry":
        job_id = sys.argv[2] if len(sys.argv) > 2 else None
        if not job_id:
            print("Usage: python -m solvent retry <job_id>")
            sys.exit(1)
        from .guardrails import Guardrails
        from .stages import StageRunner
        from .stripe_client import StripeClient
        from .treasury import Treasury

        t = Treasury()
        s = StageRunner(treasury=t, guard=Guardrails(t), stripe=StripeClient())
        result = s.retry_job(job_id)
        import json

        print(json.dumps(result, indent=2, default=str))
    elif len(sys.argv) > 1 and sys.argv[1] in ("finance", "report"):
        sys.argv.pop(1)
        from .finance import main as finance_main

        finance_main()
    elif len(sys.argv) > 1 and sys.argv[1] == "webhooks":
        import json

        from .webhook_log import WebhookLog

        wl = WebhookLog()
        sub = sys.argv[2] if len(sys.argv) > 2 else "stats"
        if sub == "stats":
            print(json.dumps(wl.stats(), indent=2))
        elif sub == "list":
            for row in wl.list_recent(20):
                print(
                    f"{row['received_at_fmt']} [{row['status']}] {row['event_type']} "
                    f"{row['event_id'][:16]}"
                )
        elif sub == "failed":
            for row in wl.list_failed():
                print(f"  {row['event_id'][:16]} {row['event_type']} err={row['error'][:60]}")
    elif len(sys.argv) > 1 and not sys.argv[1].startswith("-"):
        # A word that is no command (a typo) used to reach the demo's argparse,
        # which answered "__main__.py: error: unrecognized arguments".
        import difflib

        close = difflib.get_close_matches(sys.argv[1], COMMANDS, n=1)
        hint = f" Did you mean `solvent {close[0]}`?" if close else ""
        print(
            f"solvent: unknown command {sys.argv[1][:40]!r}.{hint} Run `solvent help` for the list.",
            file=sys.stderr,
        )
        sys.exit(2)
    else:
        # No subcommand: fall through to the demo / interactive CLI.
        # Update checks are opt-in only (SOLVENT_UPDATE_CHECK=1) — run
        # `solvent upgrade` explicitly to check for a newer version.
        import os

        if os.environ.get("SOLVENT_UPDATE_CHECK", "").strip() in ("1", "true", "yes"):
            from .upgrade import background_update_hint

            background_update_hint()
        from .cli import main as demo_main

        demo_main()


if __name__ == "__main__":
    main()
