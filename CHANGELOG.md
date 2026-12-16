# Changelog

All notable changes to SOLVENT are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.4.0] - 2026-12-16

Minor release. **Breaking:** the Nano payment rail is removed (see *Removed*
below and `docs/NANO_SETTLE.md`); anyone with outstanding Nano jobs must
reconcile them before upgrading. New: SOLVENT plugs into an OpenClaw Gateway
(`solvent connect`; job pushes, health alerts, a daily digest and spend
approvals on your phone) and backs itself up (`solvent backup`). A spend above
the approval threshold now waits for your decision, and a paid job that hits a
rolling spend limit waits for capacity, instead of refunding the customer.
Everything else is money-path, security and performance hardening, with no
config changes required for Stripe or simulation users. Seeded
simulation/optimization results that involved declined jobs should be
regenerated.

### Added
- `solvent alerts` checks that the running balance totals match the ledger (`ledger_totals`). A difference is critical, since every balance figure (cash, runway, the spend guard's reserve) reads those totals; the alert names the kinds that differ and points to `solvent reconcile --rebuild-totals`. The worker's 15-minute sweep pushes it like any other alert.
- `solvent alerts` gains `held_jobs`: paid jobs held for spend capacity are reported as held (with the rules holding them, the next retry and the oldest hold against `max_hold_hours`), not as stuck. It warns while any are held and goes critical from 75% of the maximum hold, when refunds are near. `solvent status` and the dashboard count them apart from running and stuck jobs.
- `spend_policy.json` sets the hold: `hold_retry_minutes` (default 15) and `max_hold_hours` (default 24; `0` turns holding off and refunds at once). `solvent guardrails` shows the setting in force.
- `solvent doctor` checks that the running balance totals match the ledger (`ledger_totals`), and `solvent reconcile --rebuild-totals` recomputes them if they ever drift (for example after a hand edit of the database).
- `solvent connect --install-skill` installs a `solvent` skill into an OpenClaw Gateway's workspace, so the Gateway's agent can quote, order and track briefs and read reports through SOLVENT's HTTP API. Plain `solvent connect` reports what the Gateway still needs. See `docs/OPENCLAW.md`.
- `solvent doctor` gains `public_exposure`, `base_url` and `openclaw_skill` checks. `public_exposure` flags plain http on a non-local base URL, an https proxy without `SOLVENT_LOCAL_ACCESS=never`, and a dashboard token under 32 characters. `base_url` flags a saved `base_url` that silently overrides `SOLVENT_BASE_URL` for `serve`/`worker`.
- `docs/HETZNER.md`: SOLVENT (systemd, Caddy) and an OpenClaw Gateway on one Hetzner VPS.
- Operator pushes to an OpenClaw Gateway (`SOLVENT_OPENCLAW_HOOKS_URL` / `_TOKEN`). Paid, delivered, refunded and failed jobs, plus refunds, held spends and deliveries waiting on review, go to the Gateway's wake hook and appear in the agent's chat on your phone. Messages carry only SOLVENT-controlled fields, never customer text. They wait in a durable outbox that the worker drains, backing off while the Gateway is down. `solvent notify` shows the outbox, and `--test` sends a test message.
- Health alerts reach the phone too: the worker sweeps `solvent alerts` every 15 minutes and pushes each check once when it turns warn or critical, escalates or clears. `solvent alerts --notify openclaw` pushes a sweep immediately.
- Approvals that wait for you: `solvent approvals` lists held vendor spends and oversized orders, and `approve` / `deny` decide them. The operator-only chat commands `/approvals`, `/approve <job>` and `/deny <job> [reason]` do the same from the dashboard, Telegram or a phone through the OpenClaw skill. Pushes for held work say what to reply, and an order held above the automatic limit is now pushed too (`review_held`). `solvent alerts` gains an `approvals` check: it warns after an hour unanswered, and goes critical after 12 hours for a paid job.
- A daily digest push (`SOLVENT_OPENCLAW_DIGEST_AT`, default 08:00 server time): the last 24 hours' paid jobs and revenue, deliveries, refunds, vendor spend, balance, runway, and what is waiting on you. `solvent notify --digest` sends one now.
- `solvent backup` writes an owner-only archive of the treasury and webhook databases (online SQLite snapshots, consistent under live writes), config, policies, workspace and delivered briefs, with a manifest of row counts. `--keep` prunes old archives, `--list` lists them, `--verify` checks integrity against the manifest, and `--restore --into` unpacks into an empty directory. `docs/HETZNER.md` adds a daily systemd timer.

### Changed
- The health sweep (`solvent alerts`, and the worker's every 15 minutes) no longer loads the whole ledger three times. Runway, measured turnaround and the capacity model's unit costs come from SQL aggregates and the running totals: about 200 ms instead of 1.3 s a sweep at 100,000 ledger entries. The daily digest's runway line uses the same path. `solvent capacity --json` may list `per_vendor_cents` in a different order (by each vendor's first spend); every figure is unchanged.
- `solvent finance` builds its report from SQL aggregates instead of loading the whole ledger: about 180 ms instead of 820 ms at 100,000 ledger entries, with the same output (text and `--json`).
- The Stripe webhook books the payment and replies before the brief is written. Fulfilment used to run inside the webhook request, on the event loop: Stripe waited (and retries slow webhooks) and every other request queued behind it. It now runs after the reply, at most two at a time inside `serve`, with the worker taking the rest. In the load test (`scripts/loadtest/drive.py 200 --lift-caps`), the median webhook reply went from 1.3 s to 0.3–0.5 s and the median status poll from 1 s to under 60 ms.
- A paid job whose vendor spend is blocked only by a rolling-window limit (the hourly payment cap, the daily budget or a vendor's daily cap) is held and retried every 15 minutes instead of refunded. Those limits free up as time passes; refunding every customer who arrived after the cap was hit turned a busy hour into lost orders. In the load test at the default policy, 138 paid jobs were held and 0 refunded, against 140 refunded before. A block that waiting cannot clear (the per-transaction cap, a vendor not on the allowlist, the job budget), anything already delivered, or a job held for 24 hours is refunded as before. Each hold is a `spend_deferred` event and operator push, and a held job waits in `paid_pending_fulfill` with a `not_before` time the worker respects.
- `solvent quote` lengthens its delivery promise by the wait for paid jobs held for spend capacity ahead of a new order (held jobs divided by the jobs-per-day ceiling), says so, and reports `held_ahead` in `--json`.
- Spend checks compute their 24h, hourly and per-job totals in SQL instead of loading the whole ledger four times under the treasury lock: about 16 ms instead of 2 s per check at 100,000 ledger entries. Two ledger indexes are added on startup.
- The job stages read a job's revenue and expenses with per-job SQL queries (`Treasury.entries_for_job`, `expense_aggregate`) instead of loading the whole ledger four or five times per job, partly under the treasury lock. One job end to end at 100,000 ledger entries: about 110 ms instead of 1.3 s. Resuming a paid job: about 40 ms instead of 1.7 s.
- `balance_cents` and the revenue, expense and capital totals read running per-kind totals (`ledger_totals`, kept exact by SQLite triggers on every ledger insert, update and delete) instead of summing the whole ledger: 0.16 ms instead of 7 ms a call at 100,000 entries, about ten calls per job. An existing database builds the totals from its ledger once, on first open after upgrading (about 16 ms at 100,000 entries).
- A mistyped command (`solvent stauts`) says "unknown command", suggests the closest one, and exits 2, instead of an argparse error about `__main__.py`.
- A spend above `approval_threshold_cents` now parks the paid job as `awaiting_approval` instead of failing it and refunding the customer. Its fulfilment is cached and every spend it still owes above the threshold is requested at once: approving resumes the job (the vendors are paid and the brief delivered, without redoing the model work), and denying refunds the customer through the usual failed-spend path. With a real treasury, the default approver now reads the operator's recorded decisions (still read-only, holding anything undecided).
- Package metadata declares the license as an SPDX expression (`License-Expression: MIT`) and needs `setuptools>=77` to build. Installing is unaffected.

### Fixed
- The `ledger_totals` alert reads the ledger sum and the running totals from one snapshot. A write landing between two separate reads could look like drift and raise a false critical alert.
- Python 3.13 is tested in CI and listed in the package classifiers.
- A paid job held for spend capacity is no longer reported by `stuck_jobs` (with the advice to run `solvent worker`), which happened as soon as it passed the shop's late threshold.
- The chat `summarize` tool works again. Chat passed the model's reply where the tool expects `(text, usage)`, so every call failed the chat turn.
- A chat tool can no longer fail the whole chat turn. A malformed budget, job id or text (the model chooses tool arguments, and a customer can steer the model) comes back to the model as an argument error, and any other tool error is logged and answered with a generic error that never includes the exception text.
- A denied spend now reports every spend-policy rule it breaks, not just the first. `Decision` gains `violations` (plus `rules`/`reasons`/`summary`), `as_dict()` and `spend_blocked` events carry `rules` and `violations`, and `GuardrailError` names every reason and exposes the decision. `rule`/`reason` are unchanged: still the first (primary) violation. The approval hook is still only asked when no hard rule is broken.
- The chat `list_jobs` tool no longer silently stops at the 10 most recent jobs. It pages newest first with optional `limit` (default 10, max 50) and `offset`, and returns `{jobs, total, offset, limit, has_more, next_offset}` so the caller knows when older jobs exist.
- A deleted `spend_policy.json` no longer silently falls back to the built-in defaults (e.g. the $50 per-transaction cap), which could loosen an operator's tighter limits. Once a policy file has been loaded, a `.spend_policy.json.installed` marker is left beside it, and if the file goes missing every spend is denied with `policy_unavailable` ("policy missing"). Write `{}` to use the defaults on purpose. `SOLVENT_REQUIRE_SPEND_POLICY=1` requires a policy file even on a fresh install. `solvent doctor` fails its `spend_policy` check and `solvent guardrails` shows `SPENDS DENIED` while the policy is invalid or missing. Fresh installs that never had a policy file still use the documented defaults.
- Docs and messages no longer say the OpenClaw app can use SOLVENT's pairing tokens, gateway password or discovery document. The app pairs with an OpenClaw Gateway.
- A Stripe webhook that is validly signed but malformed (a `data.object` that is not an object, or a job reference that is not a string) is acknowledged and ignored instead of failing with a 500, which Stripe would retry for days. It books nothing.
- The chat `list_jobs` tool rejects a `limit` or `offset` above 1,000,000,000 as a tool error. A larger value overflowed SQLite and failed the whole chat turn.
- `solvent backup --verify` and `--restore` report a malformed manifest as a problem instead of crashing with a traceback.
- `solvent connect --install-skill` writes the skill atomically, so a running Gateway never reads a half-written `SKILL.md`, and `--force` replaces a symlink at the skill path instead of writing through it.
- The `solvent doctor` install hint quotes `"solvent-agent[all]"`, which zsh otherwise treats as a glob.
- The gateway password on `POST /api/pair/verify` is attempt-limited: it was checked before the pairing limiter and wrong passwords were never counted, so it could be guessed without limit. After 5 wrong passwords from one peer (or 60 overall) requests are refused with `429` without comparing the password.
- Checkout expiry requires confirmed Stripe closure and retains the original session; API errors and missing credentials no longer abandon payable jobs. Delayed payment success/failure events are handled, and valid terminal-job payments are atomically booked with a full refund hold without restarting fulfillment.
- Cancelled jobs stay terminal across recovery, stale workers, payment-state repair and refund holds. Operator cancellation serializes with an active fulfillment attempt and rechecks its outcome before cancelling.
- Verified Stripe payment-cache writes serialize the complete read/update/replace transaction across threads and processes; readers refresh corrected and removed entries. Corrupt cache storage fails closed instead of silently discarding verified payments.
- Policy simulation draws a latent cost for every offered job, including declines, so same-seed optimizer cells see the same demand and cost draws. Previously admission decisions changed the random stream. Existing seeded simulation/optimization results with declined jobs should be regenerated.
- CodeQL hardening: brief routes resolve paths with `resolve_brief_path` (reject escapes), chat/job APIs no longer echo exception text to clients, budget/email slot regexes are ReDoS-safe, and webhook replay returns a generic 500.
- Spends fail closed: a missing/unreadable treasury state or spend-counter store denies with `state_unavailable`, and a present-but-unreadable or invalid `spend_policy.json` denies every spend with `policy_unavailable` instead of falling back to defaults. Fractional cents values (e.g. `job_budget_cents: 0.5`, which used to truncate to 0 and disable the envelope) are now invalid.
- Non-integer amounts (dollar floats like `4.99`, strings, bools) are rejected with `amount_type` by the guardrails and by Stripe checkout/price creation.

### Removed
- The `gateway_password_enabled` config field, which nothing read. `SOLVENT_GATEWAY_PASSWORD` is the setting.
- Retire the Nano payment and custody rail, its HTTP endpoints, CLI/tools, configuration and demo toggles. Stripe test-mode and offline simulation remain supported. Historical ledger, invoice and JSON records are retained; outstanding Nano jobs require operator reconciliation. See `docs/NANO_SETTLE.md`. No automated Nano payouts or refunds are performed.

## [0.3.1] - 2026-10-31

Patch release: money-path hardening found in post-0.3.0 review. No new
features, no config changes required.

### Fixed
- Guardrails refuse zero / negative spends (`positive_amount` rule) and `treasury.record` rejects `amount_cents <= 0`, so a negative expense can no longer credit cash (#121).
- Negative `vendor_daily_overrides` are rejected like the scalar caps (#121).
- `SOLVENT_HOME` gets the same MSYS `/c/...` → `C:\...` normalisation as `$HOME` (#121).
- Windows file-lock polling has an upper bound; treasury waits at most 60s (#121).
- `solvent reconcile` compares only `pi_` refs inside the `--since` window, removing false drift from Nano block hashes and older rows (#121).
- Expired jobs are terminal and can no longer be resurrected by `advance_job` (#121).
- A failed Nano fulfilment books a ledger-only `customer-refund` instead of aborting inside Stripe's refund call (#121).
- Earn re-checks `job_has_revenue` under the treasury lock (double-earn TOCTOU) (#121).
- `retry_job` refuses jobs that were refunded, and refund flags/receipts are only written after a successful booking (#121).
- A vendor spend that landed before a crash is not paid again on retry (#121).
- Sync `confirm_payment` and polling accept Checkout Session (`cs_…`) ids; webhooks cache by `cs_` id too (#121).

### Changed
- `quote`, `simulate`, `optimize` and `capacity` parse dollars with `dollars_to_cents` (#121).
- Ledger CSV export adds `balance_after_cents` (#121).
- HF Space requires `solvent-agent>=0.3.0` (#120).

## [0.3.0] - 2026-10-28

### Security
- Nano settle rail is verify-only: no hot wallet; sim and live never mix; public block ≠ privacy (see SECURITY.md) (#83).
- Pin GitHub Actions to commit SHAs, add workflow `permissions:` defaults, enable CodeQL, and raise audited dependency floors via `constraints.txt` (#113).

### Added
- Optional Nano (XNO) settle rail beside Stripe: simulate (`SOLVENT_NANO=sim`) and live verify-only (`SOLVENT_NANO=live` + RPC + receive address + rate), `create_nano_invoice` / `verify_nano_block`, treasury `payment_ref` + `nano_invoices`, `POST /payments/nano/verify` (#83).
- Doctor fail-closed for partial / mixed Nano live config; PRODUCTION + SECURITY live section (#83).
- Checkout chase expires unpaid Nano invoices (policy window and invoice `expires_at`); HF Space Nano sim toggle (#83).
- Per-job budget envelopes and an optional human-approval hook in the spend guardrails (`job_budget` / approval threshold); inspectable via `solvent guardrails` (#112).
- Optional OpenAI-compatible / Ollama LLM backend for briefs when `SOLVENT_LLM_BASE_URL` or `SOLVENT_LLM_MODEL` is set; redirects refused so API keys are never forwarded (#109).

### Changed
- Document Nano sim + live settle rails in `docs/PRODUCTION.md`; `solvent doctor` reports sim / live / unset / misconfigured (#83).
- End-of-run CLI summary labels simulated balance and treasury growth more clearly (#111).

### Fixed
- Image assets recompressed via ImgBot (#108).

## [0.2.2] - 2026-10-11

### Security
- **Job ids are claimed atomically.** A submission racing the existence check can
  no longer overwrite or fail another job; `enqueue_job` claims the row with an
  atomic `INSERT OR IGNORE` and declines an id that is already taken (#98).
- **Dashboard renders job fields as text.** The brief list and job drawer build
  DOM nodes with `textContent` instead of concatenating HTML, inline script JSON
  also escapes U+2028/U+2029, and unsafe job ids are rejected on the operator and
  chat paths too (#98).
- **Bans and rate limits apply to slash commands.** A banned or throttled user can
  no longer keep driving the model through `/quote` or unknown slash commands;
  unknown commands are refused without calling the model (#98).
- **CSV exports neutralise spreadsheet formulas.** Untrusted text cells that start
  with `=`, `+`, `-` or `@` are prefixed with a single quote (#98).

### Fixed
- Invalid `POST /jobs` submissions no longer leave a permanent failed row behind;
  validation runs before the job id is claimed (#98).
- The dashboard's inline script parses again (escaped newlines in
  `renderMarkdown`), restoring the drawer, brief list and live updates (#98).

## [0.2.1] - 2026-10-09

### Security
- **Stripe webhooks are verified before anything is logged or stored.**
  `POST /webhooks/stripe` now checks the `Stripe-Signature` HMAC first and
  rejects bad, stale or missing signatures with `400` and no trace in the
  webhook log. With no `STRIPE_WEBHOOK_SECRET` configured it fails closed (`503`).
  Only verified events are stored, an event id is stored once (a repeated id is
  acknowledged and never overwrites the stored payload), and a failed event can
  still be retried by Stripe.
- **Webhook admin routes require the dashboard token.** `GET /api/webhooks`,
  `GET /api/webhooks/stats` and `POST /api/webhooks/{event_id}/replay` now need
  `SOLVENT_DASHBOARD_TOKEN` (`X-Solvent-Dashboard-Token` header or `?token=`),
  like the rest of the dashboard API. The list route no longer returns raw
  payloads (customer emails). Replay re-dispatches the stored, previously
  verified event internally; rows written before this release are never
  replayable.
- **Dollar amounts are rounded to cents, not truncated.** One shared helper,
  `solvent.money.dollars_to_cents`, replaces `int(x * 100)` in `/quote`, chat
  budgets, `/fund`, interactive budgets, `--seed`, and `finance --reserve`
  ($19.99 was 1998 cents; it is now 1999).

- **Pairing tokens can no longer be minted anonymously.** `GET /api/pair/qr`
  now needs the dashboard token (use `?token=` in the browser). `POST
  /api/pair/verify` stays open (the token is the credential) but is now
  attempt-limited (`429` after repeated failures), body-limited, answers
  malformed bodies with `400` instead of a 500, and redeems a token atomically.
  `/pair qr` over Telegram is refused when the DM policy is `open`.
- **`POST /jobs` is hardened.** It stays the public intake endpoint, but bodies
  over 32 KB get `413`, only documented fields are read (an anonymous caller
  could previously set `intake_approved` and skip the intake screen), an
  existing job id returns `409` instead of being overwritten, ids must match
  `[A-Za-z0-9_-]{1,64}`, and the reply no longer includes costs, margins or
  other customers' job ids.
- **`GET /jobs/{id}` no longer exposes customer emails or costs.** Anonymous
  callers get `{"job": {"id", "status"}}`; the full row and metrics need the
  dashboard token.
- **`GET /health` no longer reports the treasury balance** unless the dashboard
  token is supplied; it returns `{"status", "version"}`.
- **Local-only routes can't be opened by a reverse proxy.** `/api/briefs`,
  `/api/briefs/{id}` and `/api/receipt/{id}` treat a request as local only when
  the peer is loopback *and* it carries no proxy header (`X-Forwarded-For`,
  `Forwarded`, `X-Real-IP`, ...). New `SOLVENT_LOCAL_ACCESS` (`auto` | `never` |
  `peer`) overrides this; see `docs/PRODUCTION.md`.
- A non-ASCII `X-Solvent-Dashboard-Token` now gets `403` instead of a 500.

### Changed
- `WebhookLog.record()` no longer replaces an existing event id; it returns
  `False` instead. Stored events carry a `verified` flag (existing databases are
  migrated in place, with old rows marked unverified).

## [0.2.0] - 2026-10-09

This is everything on `main` since the 0.1.0 PyPI upload on 2026-09-04.
The headline: the agent's commercial judgement grew from a single margin gate
into a full set of operating tools, and every one of them ships as a CLI command.

### Added
- **Counter-offers and `solvent quote`.** Every decline now carries the deal the
  agent *would* accept: a narrower scope at the customer's budget or the lowest
  price that clears the margin floor. `solvent quote` runs the gate as a dry
  run and exits 1 on a decline. (#75)
- **Spend-distribution guardrails.** Per-vendor 24-hour caps, a spend-velocity
  limit, and a tunable policy, inspectable with `solvent guardrails`. (#75)
- **Capital-aware backlog.** `solvent backlog` ranks open jobs by return on
  capital and fundability, and the worker uses that order. (#75)
- **Customer book.** `solvent customers` reports lifetime value, repeat rate, and
  margin by customer. (#82)
- **Cost calibration.** `solvent costs` compares estimated and realized COGS, and
  the agent quotes from what jobs actually cost. (#82)
- **Policy simulation.** `solvent simulate` tries pricing and spend policy over
  synthetic demand before it touches real money. (#82)
- **Intake and checkout lifecycle.** `solvent intake` screens inbound work before
  quoting, and `solvent checkouts` chases unpaid links and then closes them. (#82)
- **Policy optimizer.** `solvent optimize` searches margin floor × minimum order
  for the best policy. (#82)
- **Throughput capacity.** `solvent capacity` reports the jobs/day ceiling and
  which spend rule binds it. (#84)
- **Health alerts.** `solvent alerts` runs one health sweep and exits non-zero on
  anything critical. (#84)
- **Books export.** `solvent export` writes the ledger, jobs, metrics, and
  customers to CSV/JSON, with a period close. (#84)
- **Price list.** `solvent products` checks the price list against current
  fulfilment cost. (#85)
- **Quality gate.** `solvent quality` shows the scores the deliverable gate gave
  shipped briefs. (#85)
- **Operator review queue.** `solvent review` approves or rejects jobs that
  intake held for a human. (#85)

### Fixed
- `solvent serve` job-submission routes no longer raise `RecursionError` (#77, #86).
- The agent runs on Windows (`fcntl` import, path guard, home-directory
  fallback). (#73)
- A refund is no longer booked as operating spend.

### Documentation
- The README separates the offline demo from production revenue and documents
  every new command. (#74)

### Fixed
- Config and spend policy are pinned to the Solvent home instead of the working
  directory, so limits can no longer silently fail open (#78, #87).
- Every inference call is now billed, and COGS drift is flagged in both
  directions (#79, #90).
- Operator dashboard escapes customer-supplied job data (#92).
- README demo figures regenerated from a real run (#80, #89).

### Known issues
- Webhook handling: events are logged before the Stripe signature is checked, and
  the webhook list, stats and replay routes are not authenticated. Run `serve`
  only on a trusted network until this is fixed.
- Some dollars-to-cents conversions truncate instead of rounding ($19.99 can
  become 1998 cents).

## [0.1.0] - 2026-09-04

First PyPI release (`pip install solvent-agent`), built by the publish workflow
from `main` at `33cb136`. The older `v0.1.0` git tag (2026-07-25) points at an
earlier commit. It includes the offline demo, Stripe
test-mode Payment Links, NVIDIA Nemotron fulfilment, the guardrail sandbox,
`serve` / `worker` / `telegram`, and the treasury dashboard.

[Unreleased]: https://github.com/ianalloway/solvent-agent/compare/v0.4.0...HEAD
[0.4.0]: https://github.com/ianalloway/solvent-agent/compare/v0.3.1...v0.4.0
[0.3.1]: https://github.com/ianalloway/solvent-agent/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/ianalloway/solvent-agent/compare/v0.2.2...v0.3.0
[0.2.2]: https://github.com/ianalloway/solvent-agent/compare/v0.2.1...v0.2.2
[0.2.1]: https://github.com/ianalloway/solvent-agent/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/ianalloway/solvent-agent/compare/33cb136cfd04...v0.2.0
[0.1.0]: https://github.com/ianalloway/solvent-agent/tree/33cb136cfd04
