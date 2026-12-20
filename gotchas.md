# Gotchas

Behavior that tends to surprise people, why it happens, and what to do about it. For step-by-step fixes, see
[recipes.md](recipes.md).

## Tickets

**`12` and `#12` are two tickets locally, but one ticket on the server.** The plugin stores a ticket exactly
as you typed it, so local budgets and `report` treat them separately. The server normalizes GitHub issue
numbers, so the dashboard merges them. Admin budgets and estimates from the server do match either style
locally. Pick one style per team.

**Your own budgets apply to your machine only.** `budget 50` is enforced only by that machine. It is synced as
budget history, so the ticket page shows each client's budget, but two developers on the same ticket each have
their own budget and alerts. Only an admin budget (set on the ticket page) applies to everyone.

**An admin budget reaches a client only at its next sync.** Hooks never call the server. A budget set or raised
on the ticket page applies after the client's next sync (after a turn, throttled by `sync_interval_seconds`, or at
session end); until then the old budget, or the client's own, stays in force. With `hard_budget`, a developer
stopped by an admin budget waits for that sync after the admin raises it: each prompt turned away by it starts a
background sync (still throttled), and the pause message names the `sync` command to fetch it at once. An offline
client keeps its own budget.

**A ticket belongs to a repo on the server.** `#12` in `acme/api` and `#12` in `acme/web` are different
tickets on the dashboard, though locally they share one entry. If a ticket name is used in more than one
repo, the local `report` shows it without a title rather than guess which one, and its local spend and budget
percentages add up both repos' usage.

**When the repo isn't known, the lowest admin budget wins.** The client matches a ticket against the admin
budgets of the repos its sessions worked in, as learned from earlier syncs. If it was worked in several repos, or
its folder has never synced (or has no remote), every repo with an admin budget for that name counts, and each
limit (USD, tokens) is the lowest of them. Estimates are stricter: with an unknown repo and the name in more than
one repo, no estimate is shown.

**Forks are checked against the fork.** The project comes from the `origin` remote. If `origin` is your fork
and the issues live in the upstream repo, tickets are looked up in the fork and show as `invalid`.
Contributors working from forks should clone upstream as `origin`, or add the fork as a second remote.

**`PROJ-123` in a GitHub repo is `unsupported`, not `invalid`.** Only issue numbers can be checked against
GitHub. Jira-style keys are recorded and counted, but nothing checks them until a provider for that tracker
exists (see [recipes.md](recipes.md#add-an-issue-tracker-provider)).

**Pull request numbers count as valid tickets.** GitHub's issues API returns PRs too.

**A ticket's title shows up locally a sync after you choose it.** The server checks tickets in the
background. The first sync returns `pending`, and the title arrives with a later sync.

## Ticket checks (server)

**Private repos need `GITHUB_TOKEN`.** Without a token that can read the repo, GitHub answers 404 for every
issue. The server checks whether it can see the repo at all. If it can't, it marks the ticket `unverified`
with "set GITHUB_TOKEN" on the badge's tooltip, never `invalid`. Use a fine-grained token with
"Issues: read-only" on every tracked repo, and remember that it expires.

**The anonymous GitHub limit is 60 lookups an hour.** Past that, tickets stay `unverified` and are retried
every 15 minutes. A token raises the limit to 5,000 an hour.

**`unverified` never downgrades a known result.** A ticket that was `valid` stays `valid` through rate
limits and outages. Valid and invalid tickets are re-checked daily, so a closed issue shows as closed within
a day.

**Repo names are lowercased.** GitHub names are case-insensitive, so `Acme/Widgets` and `acme/widgets`
are one project, shown in lowercase.

## Issue estimates (server)

**The project token never reaches the clone's config or a command line.** Git gets it as an
`http.extraHeader` through `GIT_CONFIG_COUNT`/`GIT_CONFIG_KEY_0`/`GIT_CONFIG_VALUE_0` environment variables,
so it isn't in `ps` output or `.git/config`, and git's output is scrubbed of it before it's logged or saved
as a score error. Don't "simplify" this to a token in the clone URL.

**Issue comments are never shown to the decider.** Only the title, labels and body are scored. Comments
written once work has started tend to describe the solution, which would make the estimate look better than
it was.

**The baseline is the last score before the first usage row.** That's the prediction to compare actuals
with. An issue re-scored several times before work started keeps only the latest of those as its baseline;
a ticket nobody has worked on yet uses its latest score. Failed scoring attempts never count.

**A ticket with any usage is never re-scored.** Not even if its text, the code or the question set changes.
That's what keeps its baseline fixed. Re-scoring only applies to issues nobody has worked on.

**Late scores are never baselines.** An open ticket that got usage before its first successful score (work in
progress when estimates were turned on) is scored once, after the untouched issues, with `ticket_scores.late =
true`. The code may already hold part of the fix, so `baseline_score()` skips late rows (explicitly, not only by
time) and they must stay out of estimate-vs-actual comparisons and classifier training. A late score is never
redone; a failed late attempt is retried once per pass like any other error.

**CodeGraph telemetry must stay off.** CodeGraph sends usage events by default, and the API container has
network access for GitHub. The Dockerfile (the image of `api`, `worker` and `beat`) sets `CODEGRAPH_TELEMETRY=0` (and `CODEGRAPH_NO_DAEMON=1`); keep
both if you run the server another way.

**The decider refuses prompts over 4,096 tokens instead of truncating them.** It has no token-count endpoint,
so the context builder estimates tokens from characters, which under-counts code-heavy issues. On a "context
window" 422 the scorer retries once with the state shrunk to 60 %. A second refusal is saved as that issue's
score error.

**A decider that isn't ready delays scoring by minutes, not a day.** Each pass starts with the decider's
`/health`, even when `DECIDER_MODEL` is set. While it fails (first download, ~6.5 minute CPU warm-up), nothing is
cloned, each project's status gets a "decider not ready, retrying" note, and the next pass runs after
`SCORE_RETRY_SECONDS` (default 300) instead of `SCORE_INTERVAL_SECONDS`. A decider that drops mid-pass (connect
error, timeout, 503 after retries) ends the pass the same way, without error rows for the issues left; a bad
answer or a too-long prompt is still saved as that issue's error.

**The server image runs as a non-root user (`app`, uid 10001).** A fresh `repos` volume inherits `/data/repos`'s
ownership from the image, but one created by an older, root-run image stays root-owned and every clone fails with
a permission error. Clones are disposable: `docker compose -f server/docker-compose.yml down`, then `docker volume
rm <project>_repos`, or `chown -R 10001:10001 /data/repos` in a root shell of the container.

**Every `beat` start queues a first run of each periodic job** (`worker.first_runs` on `beat_init`: validate and
score at once, train after `START_DELAY_SECONDS`). Beat keeps its last-run times in `/tmp` inside its container, so
without this a recreated beat would wait a full interval (a day for scoring) before the first pass. Restarting beat
during a long pass is harmless: the extra run finds the job lock taken and skips.

**A job lock holds one pooled connection for the whole pass.** The periodic jobs' advisory locks are session
level, so each running pass keeps a connection checked out besides the ones it queries with: up to 3 of the API
pool's 10 in in-process mode (validate, score and train at once). If that connection is killed while idle (a
Postgres restart, `idle_session_timeout`, a proxy dropping it), the lock is lost silently and another run can
start an overlapping pass.

**Celery's default worker pool doesn't run on Windows.** Start a local worker with `--pool solo` (one job at a
time), or leave `CELERY_BROKER_URL` unset so the API runs the jobs in-process. The Compose worker runs on Linux
and uses the default pool.

**git and CodeGraph never see the server's environment.** They get an allowlist (`PATH`, `HOME`, locale and temp
variables, plus `SYSTEMROOT`/`COMSPEC`/`USERPROFILE` on Windows) and their own `GIT_*` / `CODEGRAPH_*` variables, so
`SECRET_KEY`, `DATABASE_URL`, `API_KEYS` and `GITHUB_TOKEN` can't leak into a hook or a crash dump. A proxy for
git therefore goes in its config (`http.proxy` in `/etc/gitconfig` or `~/.gitconfig`), not `HTTPS_PROXY`.

**Settings writes get 403 behind a proxy that isn't trusted.** The settings page compares the browser's
`Origin` with the request URL. Unless uvicorn trusts the proxy's `X-Forwarded-Proto` (`FORWARDED_ALLOW_IPS`),
the URL is `http://` and every write is refused as cross-origin.

**Hours and costs rest on two assumptions.** Expected hours use a fixed midpoint per bucket (`<1h` 0.5, `1-4h`
2.5, `4h-1d` 6, `1-3d` 16, `>3d` 32, with 8-hour days), so a `>3d` answer counts as 32 hours however long the
work really is. Agent cost uses one blended rate per project (cost ÷ tokens across all models and token kinds),
not the model that will actually run, so a change of model or of cache hit rate moves real cost without moving
the estimate. Every figure is labelled with where its tokens and rate came from; read them as rough.

**Observed rates need 1M priced tokens.** A project's observed rate is used only once its last 90 days hold at
least 1M tokens with a known cost; below that it falls through to the all-projects rate (same rule), then
`DEFAULT_USD_PER_MTOK`. Unpriced calls (`cost_usd` NULL) are left out of both sides, not counted as free. The
model list's prefill uses the same threshold per model, so a rarely used model fills in nothing.

**Finished means closed, quiet for 7 days, baselined and at least 10K tokens.** A ticket counts for history,
accuracy and PR signals only when its issue is closed, it has had no usage for 7 days, it has a non-late baseline
score, and its usage (including subagents) adds up to 10K tokens. Reopening the issue takes it out again; so does
new usage, until another 7 days pass. Ticket state comes from the validator, so a closed issue only counts after
its next re-check (daily for valid tickets).

**Late scores never count in history or accuracy.** A ticket whose only scores are late has no baseline, so it
is never finished: it adds nothing to the token history and isn't in the accuracy figures. It still shows its
late estimate (marked `late`) while open.

**A finished ticket is left out of its own history.** Its "estimate vs actual" panel and the accuracy figures
recompute the baseline with that ticket's tokens removed from the history, so the comparison isn't flattered by
the answer. The current estimate on the same page uses the full history and can differ.

**Classifier models are tied to the scikit-learn version.** Models are pickled into `ticket_models` with
`sklearn.__version__`. After an upgrade that changes it, saved models aren't loaded: estimates fall back to the
pooled model, history or the decider guess, and the next training check retrains that scope once. If that
retrained version isn't promoted (it has to beat the fallback), the scope stays on the fallback until a later
version is. "Retrain now" forces it sooner.

**Accuracy is in-sample for tickets an active model trained on.** A promoted model is refitted on every finished
ticket, and the baseline panel and accuracy figures use it for those same tickets (only the history leaves the
ticket out). Read accuracy as optimistic once a classifier is active; the held-out errors on the model list are
the honest comparison.

**A model can be promoted by luck.** Promotion only needs a lower median error on the held-out tickets (at least
10). With few tickets and noisy labels, a candidate can win by chance. Each later training compares against it,
so a lucky model is replaced when a better one comes along.

**Estimates on clients can be stale, never wiped by a server error.** If the server fails to build estimates
for a sync response it sends `estimates: null`, and the client keeps the ones it has. An old server sends none.
A repo's estimates are replaced only by a response that carries them.

**PRs that never reference their issue aren't found.** PR signals come from the issue's timeline: merged PRs in
the same repo that cross-reference it ("Fixes #12" in the PR, or a mention). A squash merge that names the issue
only in the commit message, a PR in another repo, or an unmerged PR is missing, and the ticket shows no PRs.
Each ticket is fetched again after 7 days. A token without "Pull requests: read-only" is noted on the project's
settings page and the ticket is skipped until its next refresh.

## Syncing (client)

**Nothing appears in the agent when a sync fails.** Background syncs never interrupt the agent. Failures
go to `~/.ticket-tracker/sync.log`, and the rows stay pending until a sync succeeds. Hook errors go to
`errors.log`. Run `python scripts/ticket_tracker.py sync` to see the result directly.

**Budget changes sent to a server from before admin budgets are lost to it.** A server older than stage 5
ignores the request's `budgets`, but the request succeeds, so the client marks those events synced and never
sends them again. Upgrading the server later doesn't bring that history back; only later changes reach it.

**A budget change waits while its session is rejected.** The server files a budget change under its session's
project. If the server rejects that session, the change stays pending and goes with the session once the server
accepts it; it is only dropped (and logged in `sync.log`) when the server rejects the change itself.

**Syncs are throttled.** Hooks sync at most once per `sync_interval_seconds` (60), and a session's end
always syncs. In OpenCode there is no session-end event, so steps from the last minute of a session wait
for the next sync from any session.

**`sync_interval_seconds: -1` turns off session-end syncs too.** Then only `sync` run by hand or by a
scheduler sends anything.

**Windows can kill the background sync when the agent exits.** The sync process tries to leave the agent's
job object, but some setups don't allow that. A killed sync loses nothing: its rows are still pending, and
its lock goes stale after 2 minutes.

**A console window flashes on Windows when a process without a console starts Python without hiding it.** The
OpenCode bridge passes `windowsHide: true` and the background sync uses `CREATE_NO_WINDOW` for that reason; keep
both when changing how Python is started.

**A rejected row is skipped for good.** If the server rejects a single row as invalid (422), the client
logs it to `sync.log` and marks it as sent, so it can't block everything after it. Over-long text is
truncated by the server, not rejected, so this should be rare. A rejection of every request (for example
by a proxy, or by a server running a different version) skips nothing. To re-send skipped rows, see
[recipes.md](recipes.md#re-send-everything-from-a-client).

**Sessions outside a git repo are grouped per machine and folder** (`local/<host>/<folder>`). If you add
a remote later, sync re-checks the folder at most every 10 minutes, then re-sends that session's usage under
the real repo.

**A budget set before any session waits.** The server files a budget change under its session's project, so a
`set-budget` for a ticket no session has used yet stays local until a session picks the ticket, then goes with
that session's next sync.

**Which repo counts is decided at sync time, not at session start.** A remote added, changed or removed
before the first sync is what the session gets.

**A different data folder is a different client.** Changing `TICKET_TRACKER_HOME` or deleting `usage.db`
creates a new client id, which shows up as an extra client on the dashboard. Copying `usage.db` to a second
machine makes both machines sync as one client.

**Test data can reach the production server.** A scratch `TICKET_TRACKER_HOME` still picks up `sync_url` from
`TICKET_TRACKER_SYNC_URL` if it's set in your shell. Unset it, or point it at a dev server, while testing.

## API keys

**A client is bound to the first key it syncs with.** If that key is still in `API_KEYS` or still an active
dashboard key, a different key gets `403 this client_id is registered with a different API key`. To move a client
to a new key, remove the old one from `API_KEYS` at the same time, or revoke it on the credentials tab (see
[recipes.md](recipes.md#rotate-or-revoke-an-api-key)).

**Once a key is removed or revoked, its clients can be claimed by any valid key.** That's what makes rotation
work: revoking a dashboard key frees its clients exactly like deleting a key from `API_KEYS`. It also means a
client's id should be treated like a username: unguessable, but not secret.

**A dashboard key is shown once.** Only its hash is stored, so the page that created it is the only place it
appears (sent `no-store`). Refreshing that page re-posts the form with the same name, which is now taken, so it
gets a 400 "already used" and the key isn't shown again. A lost key can't be recovered: create a new one and revoke
the old.

**A database outage refuses dashboard keys, not env keys.** `API_KEYS` keys are checked first, in memory. Any other
key is looked up in Postgres, and if that lookup fails the sync gets `503 API key check unavailable` (and waits for
the next sync) rather than a 401.

**Key names are unique, binding isn't by name.** A new dashboard key's name must differ, ignoring case, from every
`API_KEYS` name and every active dashboard key (a revoked key's name can be reused). An env key added later under
a dashboard key's name is accepted, and both keep working: clients are bound to the key's fingerprint
(`key_id`), not its name, and the credentials tab lists both with their source.

**`sync_api_key` is only the key, not the `name:key` pair.** `API_KEYS` on the server holds `name:key`; the
client's `sync_api_key` (or `TICKET_TRACKER_SYNC_KEY`) gets the part after the colon. Copying the whole pair gives
`401 invalid API key` in `sync.log`.

**Key names are what the dashboard records.** Use `name:key` pairs. A bare key is named `key-<fingerprint>`,
which is stable but not readable.

## Running the server

**The server needs Python 3.10+**, although the plugin runs on 3.8.

**There are no schema migrations.** Tables are created with `CREATE TABLE IF NOT EXISTS` on start, so a new
column on an existing table must be added by hand (`ALTER TABLE ... ADD COLUMN ...`) on existing databases.

**`POSTGRES_PASSWORD` is only read when the database volume is first created.** Changing it later in
`server/.env` breaks the API's connection. Change the password inside Postgres too (`ALTER USER tracker
PASSWORD '...'`), or recreate the volume.

**Use the venv's Python for pip and uvicorn.** A bare `python -m pip install` installs into whichever Python
is first on `PATH`, not the venv. On Windows the `pip.exe`/`uvicorn.exe` launchers can also fail with
"Permission denied" from Git Bash. `<venv python> -m pip` and `<venv python> -m uvicorn` always work.

**On Windows, stop `uvicorn --reload` with Ctrl+C.** Killing only the reloader process leaves its worker
running. The worker keeps port 8000 and locks files in `.venv`, so the venv can't be deleted. Find the worker
with `Get-CimInstance Win32_Process -Filter "Name='python.exe'"` (its command line mentions
`multiprocessing`) and stop it.

**Port 5432 may already be taken** by another project's Postgres. The development setup uses 55432 for that
reason; `docker run` fails with "port is already allocated" otherwise.

**Compose reads `server/.env`, not `.env` in the repo root.** Compose looks next to the compose file.

**Port 8000 is published on `127.0.0.1` only.** That's deliberate, for running behind a TLS proxy on the same
host. Set `BIND_ADDRESS=0.0.0.0` to reach it from another machine without a proxy, and only on a trusted
network.

**Run one API instance, or only one validator.** Every instance runs the background ticket checker. Set
`VALIDATE_INTERVAL_SECONDS=0` on all but one.

**Dashboard dates are UTC days.** A session late in the evening in the Americas counts towards the next day.

**Costs are the clients' estimates.** OpenCode reports its own cost. Claude Code and Codex calls are priced
from `scripts/pricing.json` on each developer's machine, so a stale copy prices differently. Calls on models
with no price count as $0 and are flagged as unpriced on the dashboard.

## Dashboard

**The ticket page's summary is all time; the usage below it follows the date range.** Spend against the budget
has to cover the ticket's whole life, so the summary and its bars ignore the dashboard filters. The usage tiles
and tables still show only the chosen range, so the two totals differ when the range doesn't cover all the work.

**Projects with no usage in the range aren't in the dashboard table.** Their settings and estimates are linked
from the list on `/settings`.

**Destructive buttons ask for confirmation in the browser.** "disable", "remove token", "clear admin budget" and
"revoke" open the page's own modal (`#confirm-dialog` in `base.html`); Escape or "cancel" keeps the page. A
browser without `<dialog>` (Safari before 15.4) gets the native `window.confirm` instead. With JavaScript off they
submit straight away.
