# Ticket Tracker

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

- Setting up: [Development setup](#development-setup), [Production deployment](#production-deployment)
- [gotchas.md](gotchas.md): behaviour that surprises people, and why
- [recipes.md](recipes.md): step-by-step answers to common tasks (rotate a key, re-send data, add a provider, ...)

## Requirements

- Plugin (client): Python 3.8+, standard library only. Git on `PATH` if you sync to the server. OpenCode 2.x
  for the OpenCode plugin.
- Server: Docker with Compose, or Python 3.10+ and Postgres (tested with 16).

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
| `tickets` | budget (USD and/or tokens), last alert threshold, issue title (from the sync server) |
| `sessions` | agent, current ticket, model, cwd, git remote, turns |
| `ticket_assignments` | history of ticket changes per session |
| `usage` | one row per model call: ticket, model, input/cache/output/reasoning tokens, cost, sync state |

## Central sync and dashboard

`server/` is a FastAPI service that collects usage from every developer's client into Postgres, checks
each ticket against the repo's issue tracker, and serves a dashboard of tokens and estimated cost per
ticket, per project.

To run it, see [Development setup](#development-setup) or [Production deployment](#production-deployment).
The dashboard is at `/`, with one page per ticket, and `GET /api/v1/summary` returns the same numbers as JSON.

**Server settings** (environment variables, or `server/.env` when using Compose):

| Env var | Purpose |
|---|---|
| `DATABASE_URL` | Postgres connection string (set by the compose file) |
| `API_KEYS` | comma-separated `name:key` pairs that clients authenticate with. A client is bound to the key it first synced with, and other keys can't write as it. Once that key is removed from the list, the client's next key takes it over |
| `GITHUB_TOKEN` | token used to look tickets up. Required for private repos: a fine-grained token with "Issues: read-only" on them |
| `DASHBOARD_USER`, `DASHBOARD_PASSWORD` | optional basic auth for the dashboard and the summary API |
| `VALIDATE_INTERVAL_SECONDS` | how often the background validator runs (default `60`; `0` turns it off) |
| `GITHUB_API_URL` | GitHub API base URL (default `https://api.github.com`) |
| `POSTGRES_PASSWORD` | Compose only: the database password, used when the database volume is first created |
| `BIND_ADDRESS` | Compose only: the address port 8000 is published on (default `127.0.0.1`) |
| `FORWARDED_ALLOW_IPS` | addresses whose `X-Forwarded-*` headers uvicorn trusts. Compose defaults it to localhost and the Docker bridge ranges, which covers a reverse proxy on the same host (see [Production deployment](#production-deployment)) |
| `DECIDER_URL` | the decider's URL, e.g. `http://decider:8080`. Issue scoring is off without it |
| `DECIDER_MODEL` | optional model id sent to the decider. By default the one its `/health` reports |
| `SECRET_KEY` | encrypts per-project tokens. Without it they can't be saved. Must be a long random value |
| `SCORE_INTERVAL_SECONDS` | seconds between scoring passes (default `86400`; `0` turns scoring off) |
| `SCORE_RETRY_SECONDS` | seconds to the next pass while the decider isn't ready (default `300`) |
| `SCORE_MAX_ISSUES` | issues scored per pass, across all projects (default `100`) |
| `SCORE_MAX_REPO_MB` | larger clones are skipped and flagged (default `500`) |
| `AGENT_TOKEN_BUCKETS` | bucket boundaries for the agent-token question (default `200K,1M,3M,10M`) |
| `SCORE_DATA_DIR`, `CODEGRAPH_BIN` | where clones live (default `/data/repos`) and the CodeGraph binary (default `codegraph`) |

**How clients sync.** Set `sync_url` and `sync_api_key` in the client config (see
[Configuration](#configuration)). After each turn (in OpenCode, after each model step) and at session end, the
hooks start a detached `sync`, so the agent never waits on the network. Syncs run at most once per
`sync_interval_seconds`, except at session end, which always syncs. Only one sync runs at a time.
`python scripts/ticket_tracker.py sync` runs one by hand, which is also how to use a scheduler with
`sync_interval_seconds: -1`. If a sync fails, the error goes to `~/.ticket-tracker/sync.log`, and the rows are
sent next time. A row the server rejects as invalid is skipped and logged, so it can't hold back the others.
Each session's git remote is read with `git remote get-url origin`, and any credentials in the URL are removed
before it's sent.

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
telemetry is turned off. There is no estimates view yet; scores are in the `ticket_scores` table.

- **Opt-in per project.** The project's settings page (the `settings:` links under the dashboard's filters list
  every GitHub project, with or without usage) shows the last pass, issues scored and the last error. Turning estimates off deletes the clone and keeps the scores.
  Settings can only be changed when `DASHBOARD_PASSWORD` is set, after logging in, and from the dashboard's own
  origin.
- **Per-project token.** Optional; `GITHUB_TOKEN` is the fallback. A fine-grained token with "Contents:
  read-only" (to clone) and "Issues: read-only" (later stages will also need "Pull requests: read-only"). It is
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
that is dropped afterwards, so a dev database is safe to use. The validator tests log tracebacks on purpose.

## Production deployment

The supported setup is the Compose stack (Postgres plus the API) on one host, behind a TLS reverse proxy.

1. **Create `server/.env`.** It's git-ignored, and Compose reads it automatically.

   ```
   API_KEYS=alice:<key>,bob:<key>,ci:<key>
   GITHUB_TOKEN=<fine-grained token, "Issues: read-only" on every tracked repo>
   POSTGRES_PASSWORD=<long random password>
   DASHBOARD_USER=team
   DASHBOARD_PASSWORD=<long random password>
   ```

   Generate each secret with `python -c "import secrets; print(secrets.token_urlsafe(32))"`. Give each person or
   machine its own key, so one can be revoked without affecting the others.

2. **Start it:** `docker compose -f server/docker-compose.yml up -d --build`. The API listens on
   `127.0.0.1:8000`, and Postgres isn't published at all.

3. **Put TLS in front.** API keys and dashboard passwords travel in headers, so never expose plain HTTP. For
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

   The first sync uploads everything already in their local database.

**Operating it:**

- **Backups:** `docker compose -f server/docker-compose.yml exec db pg_dump -U tracker tracker > backup.sql`.
  Clients keep their own copy and can re-send it (see [recipes.md](recipes.md)), but ticket checks and
  history from clients that are gone live only in Postgres.
- **Upgrades:** `git pull && docker compose -f server/docker-compose.yml up -d --build`. The schema is created
  with `CREATE ... IF NOT EXISTS` on start, so a release that changes an existing table needs a manual
  migration (see [gotchas.md](gotchas.md)).
- **Run one API instance.** Each instance runs its own background validator and scorer. With several replicas,
  give all but one `VALIDATE_INTERVAL_SECONDS=0` and `SCORE_INTERVAL_SECONDS=0`.
- **Issue estimates:** the first scoring pass runs when the API starts. While the decider is still downloading or
  warming up, nothing is cloned, the settings page says "decider not ready, retrying", and the scorer tries again
  every `SCORE_RETRY_SECONDS` (5 minutes) until it answers; no restart is needed. Once the weights are
  downloaded, `DECIDER_HF_OFFLINE=1` stops the decider from contacting Hugging Face on each start. Clones and
  indexes live in the `repos` volume, weights in `hf`. The API runs as a non-root user; a `repos` volume left
  by an older, root-run image has to be removed or re-owned (see [gotchas.md](gotchas.md)).
- **Logs:** `docker compose -f server/docker-compose.yml logs api`. Ticket-check failures are logged there too.
  On a client, look in `~/.ticket-tracker/sync.log` and `errors.log`.
