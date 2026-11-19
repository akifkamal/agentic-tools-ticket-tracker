# Gotchas

Behavior that tends to surprise people, why it happens, and what to do about it. For step-by-step fixes, see
[recipes.md](recipes.md).

## Tickets

**`12` and `#12` are two tickets locally, but one ticket on the server.** The plugin stores a ticket exactly
as you typed it, so local budgets and `report` treat them separately. The server normalizes GitHub issue
numbers, so the dashboard merges them. Pick one style per team.

**Budgets are local.** `budget 50` is stored only in that machine's SQLite file and isn't synced. Two
developers on the same ticket each have their own budget and alerts. The dashboard shows spend, not budgets.

**A ticket belongs to a repo on the server.** `#12` in `acme/api` and `#12` in `acme/web` are different
tickets on the dashboard, though locally they share one entry. If a ticket name is used in more than one
repo, the local `report` shows it without a title rather than guess which one.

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

## Syncing (client)

**Nothing appears in the agent when a sync fails.** Background syncs never interrupt the agent. Failures
go to `~/.ticket-tracker/sync.log`, and the rows stay pending until a sync succeeds. Hook errors go to
`errors.log`. Run `python scripts/ticket_tracker.py sync` to see the result directly.

**Syncs are throttled.** Hooks sync at most once per `sync_interval_seconds` (60), and a session's end
always syncs. In OpenCode there is no session-end event, so steps from the last minute of a session wait
for the next sync from any session.

**`sync_interval_seconds: -1` turns off session-end syncs too.** Then only `sync` run by hand or by a
scheduler sends anything.

**Windows can kill the background sync when the agent exits.** The sync process tries to leave the agent's
job object, but some setups don't allow that. A killed sync loses nothing: its rows are still pending, and
its lock goes stale after 2 minutes.

**A rejected row is skipped for good.** If the server rejects a single row as invalid (422), the client
logs it to `sync.log` and marks it as sent, so it can't block everything after it. Over-long text is
truncated by the server, not rejected, so this should be rare. A rejection of every request (for example
by a proxy, or by a server running a different version) skips nothing. To re-send skipped rows, see
[recipes.md](recipes.md#re-send-everything-from-a-client).

**Sessions outside a git repo are grouped per machine and folder** (`local/<host>/<folder>`). If you add
a remote later, sync re-checks the folder at most every 10 minutes, then re-sends that session's usage under
the real repo.

**Which repo counts is decided at sync time, not at session start.** A remote added, changed or removed
before the first sync is what the session gets.

**A different data folder is a different client.** Changing `TICKET_TRACKER_HOME` or deleting `usage.db`
creates a new client id, which shows up as an extra client on the dashboard. Copying `usage.db` to a second
machine makes both machines sync as one client.

**Test data can reach the production server.** A scratch `TICKET_TRACKER_HOME` still picks up `sync_url` from
`TICKET_TRACKER_SYNC_URL` if it's set in your shell. Unset it, or point it at a dev server, while testing.

## API keys

**A client is bound to the first key it syncs with.** If that key is still in `API_KEYS`, a different key
gets `403 this client_id is registered with a different API key`. To move a client to a new key, remove the
old one from `API_KEYS` at the same time (see [recipes.md](recipes.md#rotate-or-revoke-an-api-key)).

**Once a key is removed, its clients can be claimed by any valid key.** That's what makes rotation work.
It also means a client's id should be treated like a username: unguessable, but not secret.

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
