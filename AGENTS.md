# SOLVENT — repository context

_Hermes-style project instructions (architecture + conventions). Operator rules live in `.solvent/workspace/AGENTS.md`._

## Architecture

- **Orchestrator:** `solvent/agent.py` → `solvent/stages.py` stage machine
- **Treasury:** `solvent/treasury.py` SQLite ledger
- **Chat surface:** `solvent/gateway.py` → `solvent/chat.py` (Nemotron + tools)
- **Identity:** `.solvent/workspace/SOUL.md` (slot #1), `BRAIN.md`, workspace `AGENTS.md`
- **Channels:** `python -m solvent telegram` (OpenClaw pairing pattern)
- **OpenClaw:** `solvent connect --install-skill` (`openclaw.py`) installs a SKILL.md so an
  OpenClaw Gateway's agent calls SOLVENT's HTTP API; the OpenClaw apps pair with the
  Gateway, never with SOLVENT (`docs/OPENCLAW.md`, `docs/HETZNER.md`). `push.py` sends job
  events and alert changes to the Gateway's wake hook from a durable outbox the worker
  drains (plus a daily digest); wake text is built only from SOLVENT-controlled fields
- **Approvals:** a spend above `approval_threshold_cents` parks the paid job as
  `awaiting_approval` (fulfilment cached); `approvals.py` approves (resume) or denies
  (refund) it, and oversized intake holds, from `solvent approvals` or `/approve` `/deny`
- **Backups:** `backup.py` snapshots the treasury and webhook DBs online, plus config,
  workspace and briefs, into a verifiable archive (`solvent backup`)

## Economic kernel

Margin gate (`pricing.py`) → Stripe checkout → authorized Nemotron fulfill → book resource charges → publish/deliver → book job.
Live provider adapters reserve a conservative maximum cost before each request
(`spending.py`); outstanding SQLite reservations count against spend guardrails.

A decline carries a counter-offer (narrower scope at the same budget, else the
lowest price clearing the floor). `backlog.py` ranks open work — paid jobs
first, then margin per cent of cost — and defers work the treasury cannot fund
instead of letting the quote stage decline it. Spend policy is tunable in
`.solvent/spend_policy.json`.

Realized COGS feed back into the gate (`calibration.py`): quotes are marked up
when costs run hot, never marked down. Refunds are booked with the
`customer-refund` vendor tag and are excluded from spend budgets — they are an
outflow, not operating spend. `simulate.py` runs pricing + guardrails over
synthetic demand without touching the treasury, and `optimize.py` searches the
policy grid under a risk budget.

Jobs may name a `products.py` catalogue product instead of a budget; the price
list is checked against calibrated costs so a stale list price surfaces as
such, and the catalogue itself is overridable in `.solvent/products.json`
(merge by slug, `retire`, `replace`) with malformed entries dropped and
reported by `solvent products --validate`. Fulfilment passes `quality.py` (sections, length, figures, no
scaffolding, topic coverage) — one retry on a failure, the better draft always
ships, the score lands in `job_metrics`.

Inbound work passes `intake.py` (duplicates, bursts, oversized orders,
unreachable customers) before it is quoted; anything it holds goes to
`review.py`, where an operator approves (a one-off exemption on that job) or
rejects it, both recorded as events. Unpaid checkouts are chased and
then expired by `checkout.py`, swept on every worker pass. Policy files:
`.solvent/{pricing_overrides,spend_policy,checkout_policy,intake_policy,products}.json`.
Spend guardrails also enforce a per-job budget envelope and optional human-approval threshold (#112).

`funnel.py` reads the submitted → quoted → accepted → checkout → paid →
delivered funnel off the jobs, ledger and events, naming each exit (screened,
declined, abandoned, refunded) and the win rate by product and price band. The
dashboard's Commercial panel (`dashboard._commercial_html`) shows that with the
customer book, brief quality and the throughput ceiling.

`capacity.py` derives the jobs/day ceiling each spend rule implies and names the
binding one; `alerts.py` runs the health sweep (cash, runway, stuck jobs, spend
headroom, vendor exposure, blocks, unpaid pipeline, cost drift, balance totals
against the ledger) and exits non-zero on critical; `export.py` closes a period on the ledger and writes the
books as CSV or JSON.

Fulfilment writes the brief as markdown, HTML and PDF (`pdf.py`, stdlib-only,
which makes the billed `pdf-render-saas` line honest); the PDF is attached to
the delivery email and served from `/briefs/{id}?format=pdf` behind the same
delivery token.

`turnaround.py` measures paid-to-delivered time from the ledger and the event
log, quotes a promise at a percentile (shown on accepted quotes, lengthened by the wait
for any paid jobs held for spend capacity), and defines
"late" for `alerts.py` from the shop's own p95 where there is history.

`ops.py` serves the business reports as operator-only slash commands on the
chat surface (`/funnel`, `/customers`, `/capacity`, `/alerts`, `/products`,
`/quality`, `/review`, `/costs`): the dashboard channel and ids in
`SOLVENT_OPERATOR_IDS` are operators, every other paired user is a customer and
is refused without seeing figures.

Nemotron may chat and plan; treasury writes and Stripe stay in stages/guardrails.
Optional OpenAI-compatible / Ollama briefs: `solvent/llm_backend.py` (opt-in via `SOLVENT_LLM_*`; off by default).

## Commands

```bash
python -m solvent            # batch demo / onboarding (alias: run_demo.py)
python -m solvent init|status|jobs|logs|config|upgrade
python -m solvent serve|worker|telegram|doctor|pairing|workspace|finance|reconcile
python -m solvent quote "<topic>" --budget 49   # dry-run the margin gate
python -m solvent backlog|guardrails            # ranked queue / spend policy in force
python -m solvent customers|costs|simulate     # customer book / cost model / policy sim
python -m solvent checkouts|intake|optimize    # unpaid links / intake screen / policy search
python -m solvent capacity|alerts|export       # throughput ceiling / health sweep / books
python -m solvent products|quality|review      # price list / brief scores / approval queue
python -m solvent funnel|turnaround             # win rate / measured delivery time
python -m solvent connect --install-skill       # plug SOLVENT into an OpenClaw Gateway
python -m solvent notify|backup                 # OpenClaw pushes / snapshots of the home
python -m solvent approvals [approve|deny <id>] # held spends and oversized orders
```

## Conventions

- Config: `.solvent/config.json` (gitignored); API keys in env only
- Offline Nemotron stub when `NVIDIA_API_KEY` unset
- Test Stripe only (`sk_test_` / `rk_test_`; live keys refused)
