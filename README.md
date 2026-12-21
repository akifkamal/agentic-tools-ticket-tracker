<p><img src="assets/logo.svg" height="40" alt=""></p>

# AgentFinOps

Tracks token usage and cost per **ticket** across Claude Code, Codex and OpenCode sessions.

- At the start of a session you're asked which ticket you're working on. Work is held until you answer
  (`PROJ-123`, `4521`, `same` to reuse the last ticket, or `none`).
- Every model call is recorded in one SQLite database with the session, ticket, agent, **model**, input tokens
  (uncached, cache read, cache write) and output tokens, plus its cost.
- Budget updates appear every N turns and whenever a ticket crosses 50/75/90/100% of its budget.
- The model is kept within the budget (see [Budgets](#budgets)).

All three agents write to the same database (`~/.ticket-tracker/usage.db`), so a ticket's total includes
work from every tool. An optional [central server](#central-sync-and-dashboard) collects every developer's
usage into Postgres, checks tickets against the repo's issues, and shows a team dashboard.

- How it fits together: [Architecture](#architecture)
- Setting up: [Development setup](#development-setup), [Production deployment](#production-deployment)
- [gotchas.md](gotchas.md): behaviour that surprises people, and why
- [recipes.md](recipes.md): step-by-step answers to common tasks (rotate a key, re-send data, add a provider, ...)

## Architecture

### Logical architecture

```mermaid
flowchart LR
  subgraph client["Client (each developer machine)"]
    agents["Claude Code / Codex / OpenCode"]
    adapters["Adapters<br/>hooks/*.json, opencode/server.js + tui.js"]
    core["scripts/ticket_tracker.py<br/>ticket gating, usage, cost, budgets"]
    sqlite[("~/.ticket-tracker/usage.db<br/>SQLite")]
    syncer["sync (detached process)"]
    agents -- "hook events (JSON on stdin)" --> adapters --> core
    core <--> sqlite
    core -. "starts after a turn" .-> syncer
    syncer <--> sqlite
  end

  subgraph server["Central server (server/, optional)"]
    api["API + dashboard<br/>FastAPI: /api/v1/sync, /, /settings"]
    pg[("Postgres")]
    queue[["Job queue<br/>Redis"]]
    beat["Scheduler<br/>Celery beat"]
    worker["Worker<br/>Celery: app/jobs.py"]
    api <--> pg
    beat -- "periodic jobs" --> queue
    api -- "retrain now, delete clone" --> queue
    queue --> worker
    worker <--> pg
  end

  github["GitHub API + git"]
  decider["Decider<br/>local scoring model"]

  syncer -- "POST /api/v1/sync<br/>usage, sessions, budgets" --> api
  api -- "admin budgets, estimates, repos" --> syncer
  worker -- "validate tickets, PR signals,<br/>list issues, shallow clones" --> github
  worker -- "score issues" --> decider
```

- **Client.** Each agent integration is a thin adapter that feeds hook events to `scripts/ticket_tracker.py`.
  That script asks for the ticket, records every model call with its tokens and cost in a local SQLite database,
  and applies budgets. Hooks never use the network: syncing runs in a detached process after a turn, so the
  agent never waits on the server. All three agents share one database.
- **Server.** The API takes client syncs, which are idempotent, so resending is safe. It also serves the
  dashboard and settings pages. Each sync response brings back admin budgets and issue estimates, so clients
  can use them locally.
- **Background jobs.** These all run in the worker, from `app/jobs.py`:
  - ticket validation and PR signals;
  - issue scoring (clone, index, then the decider);
  - classifier training, plus the queued "retrain now";
  - clone deletion.

  Beat schedules the periodic jobs. A Postgres lock per job means a run never overlaps the previous one.
  Without `CELERY_BROKER_URL`, the API runs the same job functions itself (see
  [Background jobs](#background-jobs)).
- **State.** Postgres holds the server's state, including job outcomes. Redis holds only the transient queue.

### Physical architecture

```mermaid
flowchart TB
  subgraph dev["Developer machines"]
    plugin["Agent + plugin<br/>Python 3.8+, SQLite"]
  end

  subgraph host["Server host (Docker Compose, server/docker-compose.yml)"]
    proxy["TLS reverse proxy<br/>e.g. Caddy, :443"]
    subgraph netdefault["network: default"]
      api["api<br/>uvicorn, 127.0.0.1:8000"]
      worker["worker<br/>celery worker, concurrency 3"]
      beat["beat<br/>celery beat"]
      redis[("redis<br/>redis:7-alpine, no persistence")]
      db[("db<br/>postgres:16")]
    end
    subgraph netdecider["network: decider"]
      decider["decider<br/>profile 'estimates', CPU or GPU"]
    end
    pgdata[/"volume: pgdata"/]
    repos[/"volume: repos (/data/repos)"/]
    hf[/"volume: hf (model weights)"/]
  end

  ext["github.com / GitHub API<br/>huggingface.co (first start)"]

  plugin -- "HTTPS sync" --> proxy --> api
  api --> db
  api --> redis
  beat --> redis
  worker --> redis
  worker --> db
  worker --> decider
  db --- pgdata
  worker --- repos
  decider --- hf
  worker -- "HTTPS, git" --> ext
  api -- "HTTPS (token check)" --> ext
  decider -- "weights download" --> ext
```

| Container | Image | Runs | Networks | Ports | Volumes |
|---|---|---|---|---|---|
| `api` | `ticket-tracker-server` | `uvicorn app.main:app` | default | `127.0.0.1:8000` | - |
| `worker` | `ticket-tracker-server` | `celery -A app.worker worker` | default, decider | - | `repos` |
| `beat` | `ticket-tracker-server` | `celery -A app.worker beat` | default | - | - |
| `redis` | `redis:7-alpine` | broker, no persistence | default | - | - |
| `db` | `postgres:16` | database | default | - | `pgdata` |
| `decider` | `ticket-tracker-decider` | scoring model (`estimates` profile) | decider | `127.0.0.1:8080` | `hf` |

- **One image.** `api`, `worker` and `beat` share one image, which includes git and CodeGraph. Only the
  worker uses git and CodeGraph and mounts `repos`.
- **What's exposed.** Only the API is published, on localhost, behind the TLS proxy. Postgres and Redis aren't
  published. The decider is on its own network, which only the worker joins, so the API, Redis and Postgres
  can't reach it, and it can't reach them. Its `127.0.0.1:8080` port is for local checks only.
- **Secrets.** `DATABASE_URL`, `GITHUB_TOKEN` and `SECRET_KEY` go to `api` and `worker` only. `beat` needs
  only the broker URL and the job intervals.
- **Scaling.** The API runs no jobs in worker mode, so it can be replicated. More workers, or a higher
  `WORKER_CONCURRENCY`, run more jobs side by side. Run exactly one `beat`.
- **GPU.** `server/docker-compose.gpu.yml` runs the decider on an NVIDIA GPU, with the rest unchanged.

## Requirements

- Plugin (client): Python 3.8+, standard library only. Git on `PATH` if you sync to the server. OpenCode 2.x
  for the OpenCode plugin.
- Server: Docker with Compose, or Python 3.10+ and Postgres (tested with 16). `server/requirements.txt` includes
  scikit-learn (with numpy and scipy) for the estimate classifier.

## Install

### Claude Code

```
/plugin marketplace add C:\Users\akifk\Documents\Projects\ticket-tracker
/plugin install ticket-tracker@ticket-tracker
```

To try it without installing: `claude --plugin-dir C:\Users\akifk\Documents\Projects\ticket-tracker`.

Optional live status line (in `~/.claude/settings.json`):

```json
"statusLine": { "type": "command", "command": "sh \"C:/Users/akifk/Documents/Projects/ticket-tracker/scripts/run.sh\" statusline" }
```

### Codex

The folder is also a Codex plugin (`.codex-plugin/plugin.json` → `hooks/codex-hooks.json`). Install it as a
local plugin, then approve its hooks with `/hooks` (Codex requires a review of plugin hooks before they run).
Token usage comes from the `PostModelRequest` hook. If a Codex build sends no `token_usage`, the tracker falls
back to reading `token_count` events from the session's rollout file.

To use the hooks without the plugin, copy the `hooks` object from `hooks/codex-hooks.json` into
`~/.codex/hooks.json` and replace `$PLUGIN_ROOT` / `%PLUGIN_ROOT%` with this folder's absolute path.

### OpenCode

Add the `opencode` folder to `plugins` in `~/.config/opencode/opencode.jsonc` (or a project's
`.opencode/opencode.jsonc`):

```jsonc
{ "plugins": ["C:/Users/akifk/Documents/Projects/ticket-tracker/opencode"] }
```

Then run `opencode service restart`, because the background service only loads new plugins after a restart.

- The **server** part records usage from `session.step.ended` (it uses OpenCode's own cost figure) and, while no
  ticket is set, tells the model to ask for one before starting work.
- The **TUI** part opens a dialog for the ticket when a session starts, shows budget updates as toasts, and adds
  `/ticket` and `/budget`. The session's first prompt waits until the dialog is answered or dismissed.
- Subagent (task) sessions use their parent session's ticket and are never asked for one.

## Commands

You can type these as plain messages in any agent. They're handled locally and never sent to the model
(in OpenCode the model only echoes the one-line result):

| Message | Effect |
|---|---|
| `PROJ-123` (when asked) | Links the session to the ticket |
| `ticket PROJ-456` | Switches the ticket. Later usage counts toward the new ticket |
| `ticket` / `ticket status` | Shows the budget status now |
| `budget 50` / `budget $12.5` | Sets the ticket's budget in USD |
| `budget 2M tokens` | Sets a token budget (you can have both kinds) |
| `continue anyway` | With `hard_budget`, allows work on an over-budget ticket until its budget changes |

Claude Code also has `/ticket-tracker:ticket`, `/ticket-tracker:budget` and `/ticket-tracker:usage-report`.

When the sync server has an estimate for the ticket you choose, the reply adds it on the same line: `Estimate:
tier 3 (62%), ~1.20M tokens (600.0K-2.10M), $1.80-$6.30, source history n=12 (project). Suggested (p75): budget
1.80M tokens`. With `auto_budget_from_estimate` on, a ticket with no budget at all (none from you, a configured
default or an admin) gets the suggested token budget, and the reply says so. Estimates arrive with syncs (see
"Estimates on clients" under [Central sync](#central-sync-and-dashboard)); hooks never ask the server.

Command line:

```
python scripts/ticket_tracker.py report [--ticket PROJ-123]
python scripts/ticket_tracker.py set-budget PROJ-123 50
python scripts/ticket_tracker.py set-budget PROJ-123 2M tokens
python scripts/ticket_tracker.py set-ticket PROJ-123 --session <id>|latest
```

## Budgets

Once a ticket has used 50% of its budget, every request to the model includes a note on how much is left:

| Used | The model is told to |
|---|---|
| 50% | work economically: read only what it needs, avoid broad searches and long outputs, use few subagents |
| 75% | also describe any large piece of work and ask you to confirm before starting it |
| 100% | finish the step in progress, then stop and summarise what was done and what remains |

The note is also given mid-turn, when a threshold is crossed during a long run: in Claude Code and Codex
after a tool call, and in OpenCode on every model request.

With `hard_budget` on, an over-budget ticket also stops work. The agent is stopped mid-turn: Claude Code and
Codex end the turn after the next tool call, and OpenCode interrupts the session and its parent session.
New prompts are refused until you raise the budget or type `continue anyway`. That allows over-budget work
on the ticket until its budget next changes. In OpenCode, a refused prompt is answered with the one-line
"work is paused" message. Subagent sessions are refused too.

**Admin budgets.** A budget set on the server's ticket page (see [Central sync](#central-sync-and-dashboard))
replaces the local one at the client's next sync, and when a ticket is chosen. It's locked: `budget ...` and
`set-budget` are refused with a message naming it ("set by admin (who, when) and can't be changed here"),
defaults and the estimate's auto budget never replace it, status lines and `report` say "(set by admin)", and
over it `continue anyway` is refused and the pause message says to ask the admin. Once the admin clears it, the
client goes back to its own latest budget.

## Configuration

Settings go in `~/.ticket-tracker/config.json`, and environment variables override them:

| Key | Env var | Default |
|---|---|---|
| `ticket_pattern` | `TICKET_TRACKER_PATTERN` | `PROJ-123` style or a number |
| `require_ticket` | `TICKET_TRACKER_REQUIRE` | `true` |
| `default_budget_usd` | `TICKET_TRACKER_DEFAULT_BUDGET_USD` | none |
| `default_budget_tokens` | `TICKET_TRACKER_DEFAULT_BUDGET_TOKENS` | none |
| `report_every_turns` | `TICKET_TRACKER_REPORT_EVERY` | `3` (`0` = thresholds only) |
| `alert_thresholds` | `TICKET_TRACKER_THRESHOLDS` | `50,75,90,100` |
| `budget_guidance_pct` | `TICKET_TRACKER_GUIDANCE_PCT` | `50` |
| `budget_confirm_pct` | `TICKET_TRACKER_CONFIRM_PCT` | `75` |
| `hard_budget` | `TICKET_TRACKER_HARD_BUDGET` | `false` |
| `auto_budget_from_estimate` | `TICKET_TRACKER_AUTO_BUDGET` | `false` |
| `sync_url` | `TICKET_TRACKER_SYNC_URL` | none (sync off) |
| `sync_api_key` | `TICKET_TRACKER_SYNC_KEY` | none |
| `sync_interval_seconds` | `TICKET_TRACKER_SYNC_INTERVAL` | `60` (`-1` = no automatic syncs) |

`TICKET_TRACKER_HOME` moves the data folder. `TICKET_TRACKER_DB` points to a different database file.

**Pricing.** `scripts/pricing.json` holds USD per 1M tokens. Models are matched by id prefix, and 1-hour cache
writes and fast mode are priced too. To change prices or add models, put a file with the same shape at
`~/.ticket-tracker/pricing.json`. Calls on models without a price are still counted in tokens, and reports flag
them. The OpenAI rates in the bundled file are estimates, so check them against OpenAI's pricing page.

## Database

| Table | Contents |
|---|---|
| `tickets` | budget (USD and/or tokens) and its source (`default`, `user`, `auto` or `admin`), last alert threshold, issue title (from the sync server) |
| `sessions` | agent, current ticket, model, cwd, git remote, turns |
| `ticket_assignments` | history of ticket changes per session |
| `usage` | one row per model call: ticket, model, input/cache/output/reasoning tokens, cost, sync state |
| `budget_events` | every budget change with its source, session and sync state (`admin` ones are never sent) |
| `server_budgets`, `estimates` | the server's admin budgets and issue estimates per repo, as of the last sync |
| `remote_repos`, `folder_remotes` | git remote → server repo, and folder → remote, learned at sync so hooks know a session's repo without git |

## Central sync and dashboard

`server/` is a FastAPI service that collects usage from every developer's client into Postgres, checks
each ticket against the repo's issue tracker, and serves a dashboard of tokens and estimated cost per
ticket, per project.

To run it, see [Development setup](#development-setup) or [Production deployment](#production-deployment).
The dashboard is at `/`, with one page per ticket, and `GET /api/v1/summary` returns the same numbers as JSON.
`GET /api/v1/estimates` returns issue estimates (see "Issue estimates" below).

**Server settings** (environment variables, or `server/.env` when using Compose):

| Env var | Purpose |
|---|---|
| `DATABASE_URL` | Postgres connection string (set by the compose file) |
| `CELERY_BROKER_URL` | Redis URL of the job queue, e.g. `redis://redis:6379/0` (set by the compose file). With it, the API runs no background job: the `worker` service runs them and `beat` schedules them. Without it, the API runs every job itself (see [Background jobs](#background-jobs)) |
| `WORKER_CONCURRENCY` | Compose only: how many jobs the worker runs at once (default `3`, so a long scoring pass doesn't hold up validation or training) |
| `API_KEYS` | optional: comma-separated `name:key` pairs that clients authenticate with. Keys can also be created and revoked on the dashboard (settings → credentials; creating and revoking need `DASHBOARD_PASSWORD`); with neither, every sync is rejected. A client is bound to the key it first synced with, and other keys can't write as it. Once that key is removed from the list (or revoked on the dashboard), the client's next key takes it over |
| `GITHUB_TOKEN` | token used to look tickets up. Required for private repos: a fine-grained token with "Issues: read-only" on them ("Pull requests: read-only" too for PR signals) |
| `DASHBOARD_USER`, `DASHBOARD_PASSWORD` | optional login for the dashboard and its JSON API. Pages show a `/login` form that sets a browser-session cookie (dropped when the browser closes, and after 7 days at most; `logout` in the topbar clears it). `/api/v1/summary` and `/api/v1/estimates` also take basic auth (`curl -u`). Changing either value, or `SECRET_KEY`, logs everyone out. Without a password everything is open |
| `VALIDATE_INTERVAL_SECONDS` | how often the background validator runs (default `60`; `0` turns it off) |
| `GITHUB_API_URL` | GitHub API base URL (default `https://api.github.com`) |
| `POSTGRES_PASSWORD` | Compose only: the database password, used when the database volume is first created |
| `BIND_ADDRESS` | Compose only: the address port 8000 is published on (default `127.0.0.1`) |
| `FORWARDED_ALLOW_IPS` | addresses whose `X-Forwarded-*` headers uvicorn trusts. Compose defaults it to localhost and the Docker bridge ranges, which covers a reverse proxy on the same host (see [Production deployment](#production-deployment)) |
| `DECIDER_URL` | the decider's URL, e.g. `http://decider:8080`. Issue scoring is off without it |
| `DECIDER_MODEL` | optional model id sent to the decider. By default the one its `/health` reports |
| `SECRET_KEY` | encrypts per-project tokens. Without it they can't be saved. Must be a long random value. It also signs dashboard logins, so changing it logs everyone out |
| `SCORE_INTERVAL_SECONDS` | seconds between scoring passes (default `86400`; `0` turns scoring off) |
| `SCORE_RETRY_SECONDS` | seconds to the next pass while the decider isn't ready (default `300`) |
| `SCORE_MAX_ISSUES` | issues scored per pass, across all projects (default `100`) |
| `SCORE_MAX_REPO_MB` | larger clones are skipped and flagged (default `500`) |
| `AGENT_TOKEN_BUCKETS` | bucket boundaries for the agent-token question (default `200K,1M,3M,10M`) |
| `DEFAULT_USD_PER_MTOK` | blended USD per 1M tokens for agent cost when no rate is set or observed (default `3`) |
| `LOG_LEVEL` | level of the server's own log lines (scoring and validation) in `docker compose logs worker` (or `api` without a worker) (default `INFO`) |
| `SCORE_DATA_DIR`, `CODEGRAPH_BIN` | where clones live (default `/data/repos`) and the CodeGraph binary (default `codegraph`) |
| `TRAIN_MIN_TICKETS` | finished tickets a scope needs before its first classifier (default `50`) |
| `TRAIN_EVERY` | new finished tickets before the next training (default `20`) |
| `TRAIN_CHECK_SECONDS` | seconds between training checks (default `3600`; `0` turns training off) |
| `SHADOW_WINDOW` | finished tickets a scope's classifier is judged on before it is shown (a whole number, at least 1; default `10`) |
| `SHADOW_WIN_SHARE` | share of those tickets the classifier must be closer on than history or the AI estimate, besides a lower median error (default `0.6`) |

<a id="background-jobs"></a>**Background jobs.** Ticket validation and PR signals, issue scoring, the classifier's training check, "Retrain
now" and the deletion of a project's clone are background jobs. They run in one of two ways:

- **Worker mode** (`CELERY_BROKER_URL` set; what Compose does). `beat` enqueues the periodic jobs on Redis at
  their intervals, and `worker` (Celery) runs them. When `beat` starts it queues validate and score at once and train a minute later, then each job runs at its interval. Only
  the worker clones repos, runs git and CodeGraph, talks to the decider and mounts the `repos` volume, so a long
  pass never slows the dashboard or `/api/v1/sync`, and an API restart doesn't interrupt it. A job that is
  still running when its next tick comes skips that tick (a Postgres lock, so this holds across workers). Redis
  keeps no data: a lost queue is refilled by the next tick.
- **In-process mode** (unset). The API runs the same jobs in background loops of its own, as in the development
  setup below; no Redis is needed.

**How clients sync.** Set `sync_url` and `sync_api_key` in the client config (see
[Configuration](#configuration)). After each turn (in OpenCode, after each model step) and at session end, the
hooks start a detached `sync`, so the agent never waits on the network. Syncs run at most once per
`sync_interval_seconds`, except at session end, which always syncs. Only one sync runs at a time.
`python scripts/ticket_tracker.py sync` runs one by hand, which is also how to use a scheduler with
`sync_interval_seconds: -1`. If a sync fails, the error goes to `~/.ticket-tracker/sync.log`, and the rows are
sent next time. A row the server rejects as invalid is skipped and logged, so it can't hold back the others.
Each session's git remote is read with `git remote get-url origin`, and any credentials in the URL are removed
before it's sent. Budget changes (from `budget`/`set-budget`, a configured default or the estimate's auto budget)
are sent too, each under the session that made it (else the ticket's latest session; one with no session yet
waits), and the server keeps them as the ticket's budget history. The response brings back the admin budgets and
issue estimates of the request's projects and which server repo each remote belongs to, so later hooks in that
folder can match tickets by repo without git.

**Projects and tickets.** The project is the repo that the session's git remote points to, such as
`acme/widgets` on GitHub. Sessions outside a git repo are grouped by machine, as `local/<host>/<folder>`. A
ticket belongs to its project, so `#12` in two repos is two tickets, and `12` and `#12` are the same GitHub
ticket. The server checks tickets in the background, never while a sync is waiting, and marks each one with a
status:

| Status | Meaning |
|---|---|
| `valid` | the issue (or PR) exists; its title, link and open/closed state are shown |
| `invalid` | the repo is readable but has no such issue |
| `unverified` | couldn't check: rate limit, network error, or a private repo the token can't read (hover the badge for the reason). Retried every 15 minutes |
| `unsupported` | no provider for this repo's host, or the ticket isn't an issue number (e.g. `PROJ-7` in a GitHub repo) |
| `none` | the `none` opt-out |
| `pending` | not checked yet |

Valid and invalid tickets are re-checked daily.

**Issue estimates (optional).** For opted-in GitHub projects, a background job scores every open issue
against the repo's code before anyone works on it, as a first step towards effort and cost estimates (see
[docs/prd/issue-estimates.md](docs/prd/issue-estimates.md)). Each pass (daily by default) makes a shallow clone
of the repo, lists its open issues, and asks a local decision model, [Strands
Decider](https://github.com/strands-labs/strands-decider), a fixed set of questions per issue: tiers for a human
and an agent, hours, token buckets, and yes/no questions such as "needs a migration". The context it sees is
the issue text (no comments), the files it names, and the five files a code-aware BM25 search ranks highest,
with caller counts from [CodeGraph](https://github.com/colbymchenry/codegraph). Answers are stored with their
probabilities as history. Nothing leaves the server: the decider and CodeGraph run locally, and CodeGraph's
telemetry is turned off. Scores are turned into hours, tokens and costs on an Estimates view, on each ticket's
page and through an API (below).

- **Opt-in per project.** The project's settings page (the `settings:` links under the dashboard's filters list
  every GitHub project, with or without usage) shows the last pass, issues scored and the last error. Turning estimates off deletes the clone and keeps the scores.
  Settings can only be changed when `DASHBOARD_PASSWORD` is set, after logging in (the `/login` page, or basic
  auth), and from the dashboard's own origin.
- **Per-project token.** Optional; `GITHUB_TOKEN` is the fallback. A fine-grained token with "Contents:
  read-only" (to clone), "Issues: read-only" and "Pull requests: read-only" (for PR signals). It is
  checked when saved, and the page lists any permission it lacks. It's stored encrypted with `SECRET_KEY` and
  shown only as a hint like `ghp_...a1b2`. `SECRET_KEY` is hashed with plain SHA-256, not a slow key-derivation
  function, so use a long random value (`python -c "import secrets; print(secrets.token_urlsafe(32))"`), not a
  passphrase. Changing it makes the saved tokens unreadable, and they have to be set again.
- **The decider service.** Compose builds it behind the `estimates` profile, so it never starts unless you
  ask. The image is ~11 GB, plus ~4.5 GB of weights downloaded on first start. On CPU it needs ~10 GB of RAM,
  takes ~6.5 minutes to warm up, and ~40 seconds per issue (100 issues ≈ 70 minutes, fine for a nightly pass).
  On a GPU (~4.2 GB of VRAM) it warms up in a minute and takes ~1 second per issue. It has no authentication, so
  it isn't published outside the compose network. Turn it on in `server/.env`:

  ```
  COMPOSE_PROFILES=estimates
  DECIDER_URL=http://decider:8080
  SECRET_KEY=<long random value>
  ```

  For a GPU, add `-f server/docker-compose.gpu.yml` to every `docker compose` command (needs the NVIDIA
  container toolkit). The decider's tier answers are soft and coarse; treat them as advisory.
- **What the tiers mean.** Each issue gets two tiers from 1 to 5. The decider picks one option per question and
  returns a probability for each, so a tier is shown as the most probable option with its probability (`3, p
  0.44`). The option text below is exactly what the decider is given (`server/app/questions.py`; changing any of it
  re-versions the scores, so every issue is scored again).

  | Tier | Human tier: complexity for a developer who knows the codebase | Agent tier: difficulty for an autonomous coding agent |
  |---|---|---|
  | 1 | trivial: minutes, a one-line or text-only change | trivial: a single obvious edit, done in one step |
  | 2 | easy: an hour or two, a small local change | easy: a few edits in files the issue points to |
  | 3 | moderate: about a day, several related changes | moderate: needs exploring the code and running tests |
  | 4 | hard: several days, design work across components | hard: many files, unclear approach, several iterations |
  | 5 | very hard: weeks, architectural or cross-cutting work | very hard: likely to fail or need heavy human guidance |

  The two scales are separate on purpose: a tedious change across 30 files can be human tier 3 but agent tier 2,
  and a vague two-line UI bug the reverse. The human tier is for reading; the hour questions (`implement_hours`,
  `review_hours`: `<1h`, `1-4h`, `4h-1d`, `1-3d`, `>3d`) drive the human and review costs. The agent tier groups
  finished tickets for the token history, so it decides which past tickets an issue's token estimate comes from.
  A probability near 0.2 on every option means the decider couldn't tell, not that the issue is tier 3.
- **Estimates view.** `/projects/{id}/estimates` (the `estimates` links next to each project under the dashboard's
  filters, and on its settings page) lists the project's open issues, worked on or not, sortable by net saving,
  agent cost or tier. Each row has the most probable human and agent tier with its probability, expected implement
  and review hours, human cost, review cost, expected agent tokens with a range, agent cost, net saving, where the
  token figure came from, and a `late` marker for issues scored after work started. Issues without a successful
  score say why (not yet scored, or the last error). The header shows the rate and hourly rate in use with their
  sources, the repo's accuracy over finished tickets (share whose actual token bucket matched the baseline's most
  probable one, and the median of actual ÷ expected tokens), and how many finished tickets have hand-entered
  hours (review or by hand). A finished ticket is closed, has had no usage for 7 days, used at least 10K tokens and has a non-late
  baseline score.
  - Hours are the probability-weighted midpoints of the hour buckets (`<1h` 0.5, `1-4h` 2.5, `4h-1d` 6, `1-3d`
    16, `>3d` 32). Human cost = implement hours × hourly rate, review cost = review hours × hourly rate, agent
    cost = tokens × rate, net saving = human − agent − review cost.
  - Tokens come from the first of: the classifier for the project and its main agent model, then the pooled
    classifier, each only while its scope is live (`classifier v3 (this repo · claude-opus-4-5)`, `classifier v2
    (all projects)`; see below), history, then the decider guess. History applies once at
    least 5 finished tickets share the issue's most probable agent tier: the median and p25-p75 of their actual
    tokens, from the project if it has 5, else from all projects (`history n=12 (project)`). Otherwise it's the
    `decider guess`: probability-weighted geometric midpoints of the token buckets, with the smallest run of
    buckets covering 80 % as the range.
  - Every estimate has a **suggested budget** in tokens, naming its percentile: the p75 of the history, the p75
    of the decider's bucket distribution, or the classifier's p90 (bucket percentiles are interpolated
    logarithmically within the bucket).
- **Classifier.** A ticket's agent model is the model (lowercased, without a `provider/` prefix or a trailing
  date) with the most tokens on it; a project's main model is the one with the most tokens in its last 90 days.
  Classifiers train per scope: one per project × agent model, plus one pooled scope across everything. Once a
  scope has `TRAIN_MIN_TICKETS` (50) finished tickets (of that model, in that project) whose baseline has the
  current question set, the server trains a logistic regression (scikit-learn) from the baseline's answers and
  features to the actual tokens, bucketed by the training set's quartiles, and trains again every `TRAIN_EVERY`
  (20) new ones. Every successful training becomes the scope's current version; its held-out error against
  history or the AI estimate is stored for information only. A review-hours model trains the same way on tickets
  with hand-entered review hours and, once live, replaces the decider's review hours (the source is shown next to
  them).
  - **Shadow mode.** A current version is not shown at first. The scoring pass and the training check record
    each open, not yet worked issue's predictions (the AI estimate, history, and each applicable classifier: the
    pooled one and every project × model one of the issue's project; only the main model's is ever shown). When those tickets finish, the training check compares them:
    a scope goes **live** once, over its last `SHADOW_WINDOW` (10) finished tickets with recorded predictions,
    its classifier's median error is lower than history's (else the AI estimate's) and it was closer on at least
    `SHADOW_WIN_SHARE` (60 %) of them (a tie isn't a win). A live scope that stops passing goes back to shadow.
    Expect this to take weeks: a ticket counts only if it was predicted before work started and then finished.
  - The check runs every `TRAIN_CHECK_SECONDS` (hourly; the first one a minute after the API starts in-process,
    or after beat starts with a worker) and doesn't need the decider. Each project's settings page lists its
    project × model scopes (`/settings`: the pooled one), each with its shadow status per kind ("recording, 3 of
    10 finished tickets", "live since …", or "recording, not ahead of history/AI estimate" with both errors) and
    its versions; models from before per-model scopes are listed under "earlier per-repo models (no longer
    used)". "Retrain now" trains every scope of the page regardless of `TRAIN_EVERY` (the minimum still
    applies) and runs their shadow check; it doesn't record predictions, the next training check does. It queues
    the training and returns at once: the page says "retrain queued" until the outcome is stored, then shows the
    outcome with its time (reload to see it); the previous outcome stays shown meanwhile. A retrain that hasn't
    reported back after 30 minutes (lost with the queue, a killed worker) is shown as such, so you can click
    again. A scope trains in one place at a time: a retrain that finds it training reports that as its outcome,
    and the hourly check skips it. A failed training is listed with its error and never stops the loop.
- **Ticket page panels.** Every ticket page shows its current estimate. A finished ticket also shows its baseline
  prediction against actual tokens and cost, predicted against measured review hours, and its merged PRs. When
  some of the ticket's calls had no price, the actual cost is marked "partly unpriced" (a lower bound).
- **Budgeting.** `/settings` (the `global` link under the dashboard's filters) and a "budgeting" section on each
  project's settings page take a budget model, a rate in USD per 1M tokens and an hourly rate in USD. The model
  field suggests the models seen in usage (all projects on `/settings`, that project on its page) and accepts free
  text; picking a listed model fills in its observed rate, which stays editable. Only models with at least 1M
  priced tokens in the last 90 days have an observed rate to offer, and the prefill never overwrites a rate you
  typed (it only replaces an empty field or its own earlier prefill). Project fields left blank inherit
  the global ones, and the placeholders show what applies. The rate used is the first of: project setting, global
  setting, the project's observed blended rate (cost ÷ tokens of priced usage over the last 90 days, once there
  are at least 1M priced tokens), the same across all projects, then `DEFAULT_USD_PER_MTOK`. The hourly rate is
  the project setting, then the global one; with neither, the cost and saving columns say "set an hourly rate".
  Writes need the same login and origin as the other settings.
- **PR signals.** For finished GitHub tickets, the validator loop collects the merged PRs in the same repo that
  reference the issue (its timeline's cross-references), five tickets per pass, refreshed weekly: review rounds,
  review comments, lines changed and hours from opening to first approval. It uses the project token, else
  `GITHUB_TOKEN`. A token without "Pull requests: read-only" doesn't stop anything: when it is the project's own
  token, the project's settings page lists "pull requests" among what the token can't read (cleared again after
  a successful fetch); when it is `GITHUB_TOKEN`, the server log says so. A rate limit (429, `Retry-After`, or no
  requests left) stops the pass until the next one; any other failure skips that ticket for a week. The
  cross-references include PRs that merely mention the issue, not only those that close it.
- **Hand-entered hours.** The ticket page has an optional form for actual review hours and hours by hand (blank
  clears; saved with the time entered; same write protection as settings). A hand entry is shown as
  authoritative over the PR signals.
- **Admin budgets.** The ticket page's "Budget" panel shows the budget in force and its source, the clients'
  own budgets (marked "overridden by admin" while an admin budget is active), and the full history: every change
  from every client (`user`, `default`, `auto`, with the client's user and host) and the admin's (`admin`,
  `admin cleared`). Its form sets an admin budget in USD and/or tokens (`500k`, `1.5M`; a blank field is no limit of
  that kind) for any ticket, worked on or not, or clears it; same write protection as settings. The budget is
  locked on every client (see [Budgets](#budgets)) and takes effect at each client's next sync. The Estimates
  view has a "Budget" column with an `admin` marker.
- **Estimates on clients.** Each sync response carries the estimates of the open, scored issues (up to 2,000 per
  project) of the request's opted-in GitHub projects, so choosing a ticket shows its estimate and suggested
  budget (see [Commands](#commands)). A ticket is matched in the session's repo once its folder has synced before;
  otherwise by name across repos, and only when exactly one repo has it. `12` and `#12` match.
- **Estimates API.** `GET /api/v1/estimates?repo=owner/name` (dashboard login; scripts use basic auth) returns the same figures for every
  open issue as JSON, sorted by net saving; add `&ticket=42` (or `%2342`) for one ticket, open or not, which for a
  finished ticket also includes `actual` (with `unpriced_calls`, the calls without a cost) and `review`
  (`measured.source` is `hand` or `prs`). An unknown repo or ticket is a 404.

  ```
  curl -u "$DASHBOARD_USER:$DASHBOARD_PASSWORD" "https://tracker.example.com/api/v1/estimates?repo=acme/widgets"
  ```

  ```json
  {
    "repo": "acme/widgets", "project_id": 3,
    "rate": {"usd_per_mtok": 2.41, "source": "observed (project)"},
    "hourly": {"rate": 90.0, "source": "global setting"},
    "accuracy": {"finished": 14, "matched": 6, "share": 0.43, "median_ratio": 1.38},
    "issues": [{
      "ticket": "#42", "title": "Export to CSV", "url": "https://github.com/acme/widgets/issues/42",
      "late": false, "scored_at": "2026-11-20T03:12:09Z",
      "human_tier": {"tier": "3", "p": 0.61}, "agent_tier": {"tier": "2", "p": 0.55},
      "implement_hours": 4.3, "review_hours": 1.1, "review_source": "decider",
      "tokens": {"expected": 820000, "low": 410000, "high": 1500000, "suggested": 1100000, "suggested_pct": 75,
                 "source": "history n=9 (project)"},
      "agent_cost_usd": 1.98, "human_cost_usd": 387.0, "review_cost_usd": 99.0, "net_saving_usd": 286.02
    }],
    "unscored": [{"ticket": "#57", "title": "Dark mode", "url": "...", "reason": "not yet scored"}]
  }
  ```

**Providers.** GitHub is built in. Other trackers plug in as a `Provider` subclass in
`server/app/providers/` (see `github.py`). A provider recognises its remotes, normalises ticket keys and
looks tickets up. It's then registered in `default_registry()`. Costs are the clients' estimates. Calls on
models a client had no price for are counted in tokens, and the dashboard flags them as unpriced.

## Development setup

**Client (the plugin).** There's nothing to install or build. To try a change without touching your real
data, point `TICKET_TRACKER_HOME` at a scratch folder and load the plugin from your checkout:

```
export TICKET_TRACKER_HOME=/tmp/tt-dev           # PowerShell: $env:TICKET_TRACKER_HOME = "$env:TEMP\tt-dev"
claude -p "hello" --plugin-dir . --model haiku   # Claude Code
opencode run --standalone --model opencode/<free-model> "hello"   # OpenCode, from a project whose
                                                 # .opencode/opencode.jsonc lists <repo>/opencode
python scripts/ticket_tracker.py report          # what was recorded
```

**Server.** Run Postgres in Docker and the API from a virtual environment, so code changes reload. Run these
from the repo root. Postgres is published on port 55432, so it doesn't clash with a Postgres you may already
run on 5432.

macOS / Linux:

```
docker run -d --name tt-pg -e POSTGRES_PASSWORD=dev -p 55432:5432 postgres:16
python3 -m venv .venv
.venv/bin/python -m pip install -r server/requirements.txt
cd server
DATABASE_URL=postgresql://postgres:dev@localhost:55432/postgres API_KEYS=dev:devkey \
  ../.venv/bin/python -m uvicorn app.main:app --reload --port 8000
```

Windows (PowerShell):

```powershell
docker run -d --name tt-pg -e POSTGRES_PASSWORD=dev -p 55432:5432 postgres:16
python -m venv .venv
.venv\Scripts\python -m pip install -r server\requirements.txt
cd server
$env:DATABASE_URL = "postgresql://postgres:dev@localhost:55432/postgres"; $env:API_KEYS = "dev:devkey"
..\.venv\Scripts\python -m uvicorn app.main:app --reload --port 8000
```

Always run pip and uvicorn through the venv's Python (`<venv python> -m pip`, `<venv python> -m uvicorn`):

- A bare `python -m pip` installs into whichever Python is first on `PATH`, not the venv, so uvicorn then
  can't find the packages.
- On Windows the `pip.exe` and `uvicorn.exe` launchers can fail outright ("Permission denied" from Git Bash).

The tables are created on start, and `curl http://localhost:8000/healthz` returns `{"ok":true}`. Stop the
server with Ctrl+C. Without a `GITHUB_TOKEN`, ticket checks use GitHub's anonymous limit of 60 lookups an hour,
which is plenty for development on public repos. To come back later, run `docker start tt-pg`. To start over,
run `docker rm -f tt-pg`.

To develop the server without Python locally, `docker compose -f server/docker-compose.yml up --build` with
`API_KEYS=dev:devkey` runs the whole stack. Rebuild after code changes.

**Connect a dev client to the dev server:**

```
export TICKET_TRACKER_SYNC_URL=http://localhost:8000 TICKET_TRACKER_SYNC_KEY=devkey
# PowerShell: $env:TICKET_TRACKER_SYNC_URL = "http://localhost:8000"; $env:TICKET_TRACKER_SYNC_KEY = "devkey"
python scripts/ticket_tracker.py sync
```

The environment variables override `~/.ticket-tracker/config.json`, so your real configuration is left alone.

**A worker locally (optional).** The API above runs every job in-process. To try worker mode, start Redis and
run the worker and beat from `server/` with the same `DATABASE_URL`, and add
`CELERY_BROKER_URL=redis://localhost:6379/0` to all three (the API included). Celery's default pool doesn't work
on Windows, so pass `--pool solo` there:

```
docker run -d --name tt-redis -p 6379:6379 redis:7-alpine
../.venv/bin/python -m celery -A app.worker worker --loglevel INFO        # Windows: ..\.venv\Scripts\python ... --pool solo
../.venv/bin/python -m celery -A app.worker beat --loglevel INFO -s ../.venv/celerybeat-schedule   # state file in the git-ignored venv
```

**Tests** (from the repo root):

```
python -m unittest tests.test_tracker -v                                  # client (no dependencies)
cd server
TEST_DATABASE_URL=postgresql://postgres:dev@localhost:55432/postgres \
  ../.venv/bin/python -m unittest discover -s tests -t . -v               # server
# PowerShell: $env:TEST_DATABASE_URL = "postgresql://postgres:dev@localhost:55432/postgres"
#             ..\.venv\Scripts\python -m unittest discover -s tests -t . -v
```

Without `TEST_DATABASE_URL` the server's database tests are skipped. With it, they work in a temporary schema
that is dropped afterwards, so a dev database is safe to use. The validator tests log tracebacks on purpose. No
Redis is needed: Celery tasks are tested eagerly or with the queue mocked.

## Production deployment

The supported setup is the Compose stack on one host, behind a TLS reverse proxy: Postgres, the API, Redis, and
the `worker` and `beat` that run the background jobs (see [Background jobs](#background-jobs)).

1. **Create `server/.env`.** It's git-ignored, and Compose reads it automatically.

   ```
   API_KEYS=alice:<key>,bob:<key>,ci:<key>
   GITHUB_TOKEN=<fine-grained token, "Issues: read-only" on every tracked repo>
   POSTGRES_PASSWORD=<long random password>
   DASHBOARD_USER=team
   DASHBOARD_PASSWORD=<long random password>
   ```

   Generate each secret with `python -c "import secrets; print(secrets.token_urlsafe(32))"`. Give each person or
   machine its own key, so one can be revoked without affecting the others. `API_KEYS` is optional: once the stack
   is up, keys can instead be created at settings → credentials (`/settings/credentials`, needs the dashboard
   login). The new key is shown once, with a ready-to-paste client setup (the `TICKET_TRACKER_SYNC_URL` /
   `TICKET_TRACKER_SYNC_KEY` lines and the `config.json` fields), and only its hash is stored. The same tab lists
   every key (from `API_KEYS` too) and every client with the key it's bound to. People log in to the dashboard at
   `/login` with `DASHBOARD_USER` / `DASHBOARD_PASSWORD`; scripts call the JSON API with basic auth. Failed logins
   (form or basic auth) slow down per client IP: after two free tries each one waits 1 s, 2 s, 4 s … up to 5
   minutes (429 meanwhile, even with the right password), reset by a successful login or 15 quiet minutes. Logged-in
   sessions are never slowed, but teammates logging in from the same IP as a guesser (shared NAT) wait too. A script
   with a stale password throttles its own host; clear an IP by hand with
   `DELETE FROM login_failures WHERE ip = '…'`. Throttling keys on the address uvicorn sees, so
   `FORWARDED_ALLOW_IPS` must trust your proxy, or every request looks like the proxy's. It doesn't stop guessing
   spread over many IPs, so still keep the password long and random.

2. **Start it:** `docker compose -f server/docker-compose.yml up -d --build`. The API listens on
   `127.0.0.1:8000`, and neither Postgres nor Redis is published.

3. **Put TLS in front.** API keys, dashboard passwords and login cookies travel in headers, so never expose plain
   HTTP (the login cookie is marked `Secure` once requests arrive over https). For
   example, with Caddy on the same host (which also gets the certificate):

   ```
   tracker.example.com {
       reverse_proxy 127.0.0.1:8000
   }
   ```

   The settings page refuses writes whose `Origin` isn't the server's own, so uvicorn must believe the proxy's
   `X-Forwarded-Proto: https`. Compose trusts localhost and the Docker bridge ranges by default
   (`FORWARDED_ALLOW_IPS`), which covers a proxy on the same host. For a proxy on another machine, set
   `FORWARDED_ALLOW_IPS` to its address. The proxy must also pass the original `Host` header (Caddy does by
   default; nginx needs `proxy_set_header Host $host` and `X-Forwarded-Proto $scheme`). Otherwise every
   settings change gets `403 cross-origin request refused`.

4. **Check it:** `curl https://tracker.example.com/healthz` returns `{"ok":true}`.

5. **Roll out to developers.** Each developer adds this to `~/.ticket-tracker/config.json` (or sets
   `TICKET_TRACKER_SYNC_URL` / `TICKET_TRACKER_SYNC_KEY`):

   ```json
   {"sync_url": "https://tracker.example.com", "sync_api_key": "<their key>"}
   ```

   Their key is the part after the colon in `API_KEYS`, or the one the credentials tab showed. The first sync
   uploads everything already in their local database.

**Operating it:**

- **Backups:** `docker compose -f server/docker-compose.yml exec db pg_dump -U tracker tracker > backup.sql`.
  Clients keep their own copy and can re-send it (see [recipes.md](recipes.md)), but ticket checks and
  history from clients that are gone live only in Postgres.
- **Upgrades:** `git pull && docker compose -f server/docker-compose.yml up -d --build`. The schema is created
  with `CREATE ... IF NOT EXISTS` on start, so a release that changes an existing table needs a manual
  migration (see [gotchas.md](gotchas.md)).
- **Run one `beat`.** Each beat enqueues every periodic job. The API runs no job in worker mode, so it can be
  replicated; more workers (or a higher `WORKER_CONCURRENCY`) run jobs side by side, and a job never overlaps a
  run of itself. Without `CELERY_BROKER_URL` every API instance runs its own loops: give all but one
  `VALIDATE_INTERVAL_SECONDS=0`, `SCORE_INTERVAL_SECONDS=0` and `TRAIN_CHECK_SECONDS=0`.
- **Issue estimates:** the first scoring pass runs when `beat` starts (in-process: when the API starts). While the decider is still downloading or
  warming up, nothing is cloned, the settings page says "decider not ready, retrying", and the scorer tries again
  every `SCORE_RETRY_SECONDS` (5 minutes) until it answers; no restart is needed. Once the weights are
  downloaded, `DECIDER_HF_OFFLINE=1` stops the decider from contacting Hugging Face on each start. Clones and
  indexes live in the `repos` volume (mounted on `worker` only), weights in `hf`. The image runs as a non-root user; a `repos` volume left
  by an older, root-run image has to be removed or re-owned (see [gotchas.md](gotchas.md)).
- **Logs:** `docker compose -f server/docker-compose.yml logs api worker`. The jobs (ticket checks, scoring,
  training) log in `worker`, requests in `api`. `docker compose ... exec worker celery -A app.worker inspect active`
  lists the running jobs.
  On a client, look in `~/.ticket-tracker/sync.log` and `errors.log`.

## License

The client (everything outside `server/`) is [MIT](LICENSE). The server (`server/`) is
[AGPL-3.0](server/LICENSE). See [LICENSING.md](LICENSING.md) for why, and what a self-hosted or modified server must
do. Contributions need a signed [Contributor License Agreement](CLA.md); see [CONTRIBUTING.md](CONTRIBUTING.md).
