# Recipes

Step-by-step answers to common tasks. For the reasons behind odd behavior, see [gotchas.md](gotchas.md).

Server commands assume the Compose stack from the README, and are run from the repo root:

```
alias dc='docker compose -f server/docker-compose.yml'
alias psql-tt='docker compose -f server/docker-compose.yml exec db psql -U tracker tracker'
```

Client snippets are Python, because `sqlite3` (the command-line tool) often isn't installed. Paste them into
`python`, or save them as a file.

- [See what a client hasn't synced yet](#see-what-a-client-hasnt-synced-yet)
- [Sync on a schedule instead of from hooks](#sync-on-a-schedule-instead-of-from-hooks)
- [Re-send everything from a client](#re-send-everything-from-a-client)
- [Find out why a ticket isn't valid](#find-out-why-a-ticket-isnt-valid)
- [Check a ticket again now](#check-a-ticket-again-now)
- [Rotate or revoke an API key](#rotate-or-revoke-an-api-key)
- [Add a developer](#add-a-developer)
- [Query costs directly](#query-costs-directly)
- [Check estimates for a repo](#check-estimates-for-a-repo)
- [Set a budget for everyone on a ticket](#set-a-budget-for-everyone-on-a-ticket)
- [Retrain the estimate classifier now](#retrain-the-estimate-classifier-now)
- [Price a model the plugin doesn't know](#price-a-model-the-plugin-doesnt-know)
- [Back up and restore the server](#back-up-and-restore-the-server)
- [Run the server tests against a throwaway Postgres](#run-the-server-tests-against-a-throwaway-postgres)
- [Add an issue tracker provider](#add-an-issue-tracker-provider)

## See what a client hasn't synced yet

```python
import os, sqlite3
db = os.path.join(os.environ.get("TICKET_TRACKER_HOME") or os.path.expanduser("~/.ticket-tracker"), "usage.db")
c = sqlite3.connect(db)
print("pending usage rows:", c.execute("SELECT COUNT(*) FROM usage WHERE rev > synced_rev").fetchone()[0])
print("sync lock:", c.execute("SELECT value FROM kv WHERE key='sync-lock'").fetchone())
```

Then run `python scripts/ticket_tracker.py sync` to see the result directly, and read
`~/.ticket-tracker/sync.log` for earlier failures. A leftover `sync-lock` from a sync that died expires by
itself after 2 minutes.

## Sync on a schedule instead of from hooks

Turn off hook-triggered syncs in `~/.ticket-tracker/config.json`:

```json
{"sync_url": "https://tracker.example.com", "sync_api_key": "<key>", "sync_interval_seconds": -1}
```

Then schedule `sync`. On Linux or macOS (crontab, every 15 minutes):

```
*/15 * * * * python3 /path/to/ticket-tracker/scripts/ticket_tracker.py sync >/dev/null 2>&1
```

On Windows:

```
schtasks /Create /SC MINUTE /MO 15 /TN "ticket-tracker sync" /TR "python C:\path\to\ticket-tracker\scripts\ticket_tracker.py sync"
```

## Re-send everything from a client

Use this after restoring the server from an old backup, or to re-send rows that were skipped as rejected.
The server upserts by client and row id, so re-sending can't double-count anything.

```python
import os, sqlite3
db = os.path.join(os.environ.get("TICKET_TRACKER_HOME") or os.path.expanduser("~/.ticket-tracker"), "usage.db")
c = sqlite3.connect(db)
with c:
    c.execute("UPDATE usage SET synced_rev = 0")
    c.execute("DELETE FROM kv WHERE key IN ('sync-sessions-since', 'sync-rejected-sessions')")
```

Then run `python scripts/ticket_tracker.py sync`. A large database goes in batches of 500 rows.

## Find out why a ticket isn't valid

Hover the badge on the dashboard, or ask Postgres:

```
psql-tt -c "SELECT p.repo, t.ticket, t.validation_status, t.validation_error, t.validated_at
            FROM tickets t JOIN projects p USING (project_id)
            WHERE t.validation_status <> 'valid' ORDER BY t.validated_at DESC NULLS FIRST"
```

| Error | Fix |
|---|---|
| `... is not visible to the server; set GITHUB_TOKEN ...` | Private repo. Give the server a token that can read its issues |
| `GitHub returned 403` / `429` | Rate limit. Add a token, or wait: it's retried every 15 minutes |
| `<repo> has no issue #N` | The issue doesn't exist in that repo. Check for a typo, or for a fork as `origin` ([gotchas.md](gotchas.md#tickets)) |
| `not a GitHub issue number` | A key like `PROJ-7` in a GitHub repo. Expected until a matching provider exists |

## Check a ticket again now

Mark it `pending`. The validator picks it up on its next pass (within `VALIDATE_INTERVAL_SECONDS`):

```
psql-tt -c "UPDATE tickets SET validation_status = 'pending'
            WHERE ticket = '#12' AND project_id = (SELECT project_id FROM projects WHERE repo = 'acme/widgets')"
```

After fixing `GITHUB_TOKEN`, re-check every ticket that couldn't be verified:

```
psql-tt -c "UPDATE tickets SET validation_status = 'pending' WHERE validation_status IN ('unverified', 'invalid')"
```

## Rotate or revoke an API key

A client is bound to the first key it synced with, until that key is revoked on the dashboard or leaves
`API_KEYS`. On the dashboard (settings → credentials, needs the dashboard login):

1. Create a new key, e.g. `alice-2` (names are unique among active keys, ignoring case). Copy it: it's shown once.
2. Alice puts it in `sync_api_key` in her `~/.ticket-tracker/config.json` (the page shows the snippet).
3. Revoke the old key. Its clients are freed, and Alice's next sync rebinds her client to the new key.

Between steps 2 and 3, Alice's syncs fail with 403 (her client is still bound to the old key) and her rows wait.
Nothing is lost. For a key in `API_KEYS`, replace the old key in the same edit as adding the new one:

1. In `server/.env`, change `alice:<old>` to `alice:<new>`.
2. Apply it with `dc up -d`. Compose recreates the API container with the new environment.
3. Alice updates `sync_api_key` in her `~/.ticket-tracker/config.json`.

Between steps 2 and 3, Alice's syncs fail with 401 and her rows wait. Nothing is lost.

To **revoke** a key, press revoke on the credentials tab (a dashboard key), or delete it from `API_KEYS` and run
`dc up -d` (an env key; the tab has no revoke button for those). Syncs with it get 401 right away, and the data
already synced stays. The credentials tab lists the clients bound to each key; in SQL:

```
psql-tt -c "SELECT client_id, user_name, host, last_seen FROM clients WHERE api_key_name = 'alice'"
```

## Add a developer

1. Create a key named after them at settings → credentials. The page shows it once, with the URL and the
   `config.json` snippet; send them that.
2. Or, with the env var: generate a key (`python -c "import secrets; print(secrets.token_urlsafe(32))"`), add
   `name:key` to `API_KEYS` in `server/.env`, run `dc up -d`, and send them the URL and key for their
   `~/.ticket-tracker/config.json`: `{"sync_url": "https://tracker.example.com", "sync_api_key": "<key>"}`.

Their first sync uploads their existing local history.

## Query costs directly

Cost and tokens per project and ticket, by month:

```
psql-tt -c "SELECT date_trunc('month', u.recorded_at)::date AS month, p.repo, t.ticket, t.title,
                   SUM(u.input_tokens + u.cache_read_tokens + u.cache_write_tokens + u.output_tokens) AS tokens,
                   ROUND(SUM(u.cost_usd)::numeric, 2) AS cost_usd
            FROM usage u JOIN projects p USING (project_id) LEFT JOIN tickets t USING (ticket_id)
            GROUP BY 1, 2, 3, 4 ORDER BY 1 DESC, cost_usd DESC NULLS LAST"
```

Cost per developer:

```
psql-tt -c "SELECT c.user_name, c.host, ROUND(SUM(u.cost_usd)::numeric, 2) AS cost_usd
            FROM usage u JOIN clients c USING (client_id) GROUP BY 1, 2 ORDER BY 3 DESC NULLS LAST"
```

The same totals are available over HTTP: `GET /api/v1/summary?start=2026-11-01&end=2026-11-30&project=<id>`.

## Check estimates for a repo

The Estimates view is linked next to each project under the dashboard's filters. For scripts, the API returns
the same figures (the dashboard login, as basic auth):

```
curl -u "$DASHBOARD_USER:$DASHBOARD_PASSWORD" "https://tracker.example.com/api/v1/estimates?repo=acme/widgets"   | python -c "import json,sys; d=json.load(sys.stdin); [print(i['ticket'], i['net_saving_usd'], i['tokens'] and i['tokens']['source'], i['title']) for i in d['issues']]"
curl -u "$DASHBOARD_USER:$DASHBOARD_PASSWORD" "https://tracker.example.com/api/v1/estimates?repo=acme/widgets&ticket=42"
```

`net_saving_usd` is `null` until an hourly rate is set (`/settings`, or the project's settings page). An issue
under `unscored` hasn't had a successful score yet; its `reason` is the last scoring error, if any.

## Set a budget for everyone on a ticket

1. Log in to the dashboard (needs `DASHBOARD_PASSWORD`) and open the ticket's page. A ticket nobody has worked on
   yet is reachable from the project's Estimates view.
2. In the "Budget" panel, enter USD and/or tokens (`500k`, `1.5M`) and press "set admin budget". "clear admin
   budget" removes it, and each client goes back to its own latest budget.
3. Each client picks it up at its next sync. To apply it on a machine right away, run
   `python scripts/ticket_tracker.py sync` there.

The panel's history lists every change. The same from Postgres:

```
psql-tt -c "SELECT e.set_at, e.source, e.budget_usd, e.budget_tokens, e.set_by
            FROM budget_events e JOIN tickets t USING (ticket_id) JOIN projects p USING (project_id)
            WHERE p.repo = 'acme/widgets' AND t.ticket = '#12' ORDER BY e.set_at DESC"
```

## Retrain the estimate classifier now

Use "Retrain now" on the project's settings page (pooled model: `/settings`). It trains both the token and the
review model regardless of `TRAIN_EVERY`, still needs `TRAIN_MIN_TICKETS` finished tickets, and shows the outcome
of each. To see which versions exist and which is active:

```
psql-tt -c "SELECT kind, project_id, version, trained_at, n_train, n_holdout, error_candidate, error_current,
                   current_source, promoted, active, error
            FROM ticket_models ORDER BY kind, project_id NULLS FIRST, version DESC"
```

`project_id` NULL is the pooled model.

## Price a model the plugin doesn't know

Calls on unknown models are counted in tokens but have no cost. Add the model to
`~/.ticket-tracker/pricing.json` on each machine (USD per 1M tokens, matched by model id prefix):

```json
{"models": {"my-new-model": {"input": 3.0, "output": 15.0, "cache_read": 0.3, "cache_write_5m": 3.75}}}
```

For everyone, add it to `scripts/pricing.json` and ship the plugin update. Prices only apply to calls
recorded afterwards. To re-price old rows locally, set their `cost_usd` (the cost from the formula in
`compute_cost()`), then [re-send everything](#re-send-everything-from-a-client).

## Back up and restore the server

```
dc exec -T db pg_dump -U tracker tracker | gzip > tracker-$(date +%F).sql.gz         # back up
gunzip -c tracker-2026-11-18.sql.gz | dc exec -T db psql -U tracker tracker           # restore into an empty database
```

Clients keep their own copies, so after restoring an old backup, have them
[re-send everything](#re-send-everything-from-a-client) to fill the gap.

## Run the server tests against a throwaway Postgres

```
docker run -d --rm --name tt-test-pg -e POSTGRES_PASSWORD=tt -p 55432:5432 postgres:16
cd server
TEST_DATABASE_URL=postgresql://postgres:tt@127.0.0.1:55432/postgres python -m unittest discover -s tests -t . -v
docker stop tt-test-pg
```

Use the virtual environment's Python from the README's development setup (`../.venv/bin/python`, or
`..\.venv\Scripts\python` on Windows) in place of `python`, or activate the venv first. Each test run uses its
own schema and drops it afterwards. If the dev database from the README (`tt-pg`, also on port 55432) is
running, point `TEST_DATABASE_URL` at it instead of starting a second container.

## Add an issue tracker provider

A provider recognizes its repos' remote URLs, normalizes ticket keys, and looks tickets up. Everything else
(storage, scheduling, the dashboard and statuses) is shared. Here is a sketch for **Azure DevOps** work items.
It hasn't been run against Azure DevOps, so check the URL forms and API responses against your organization
before relying on it.

1. Create `server/app/providers/azure_devops.py`:

   ```python
   """Azure DevOps: tickets are work item numbers in the repo's project."""
   from __future__ import annotations

   import re

   import httpx

   from .base import Project, Provider, TicketInfo

   HTTPS = re.compile(r"dev\.azure\.com/([^/\s]+)/([^/\s]+)/_git/", re.I)        # https://dev.azure.com/org/proj/_git/repo
   SSH = re.compile(r"ssh\.dev\.azure\.com:v3/([^/\s]+)/([^/\s]+)/", re.I)     # git@ssh.dev.azure.com:v3/org/proj/repo
   ITEM = re.compile(r"^(?:AB)?#?(\d+)$", re.I)                                 # 123, #123, AB#123


   class AzureDevOps(Provider):
       name = "azure-devops"

       def __init__(self, pat: str | None = None):
           self.pat = pat

       def parse_remote(self, url: str) -> Project | None:
           m = HTTPS.search(url) or SSH.search(url)
           if not m:
               return None
           org, project = m.group(1), m.group(2)
           # Work items belong to the project, not the repo, so the project is the dashboard's "repo".
           return Project(self.name, f"{org}/{project}".lower(), f"https://dev.azure.com/{org}/{project}")

       def normalize(self, ticket: str) -> str:
           m = ITEM.match(ticket.strip())
           return f"#{m.group(1)}" if m else ticket.strip()

       async def lookup(self, repo: str, ticket: str, http: httpx.AsyncClient) -> TicketInfo:
           m = ITEM.match(ticket.strip())
           if not m:
               return TicketInfo("unsupported", error="not a work item number")
           try:
               resp = await http.get(f"https://dev.azure.com/{repo}/_apis/wit/workitems/{m.group(1)}",
                                     params={"api-version": "7.1"}, auth=("", self.pat) if self.pat else None)
           except httpx.HTTPError as exc:
               return TicketInfo("unverified", error=f"Azure DevOps request failed: {exc!r}")
           if resp.status_code == 200:
               item = resp.json()
               fields = item.get("fields", {})
               return TicketInfo("valid", title=fields.get("System.Title"), state=fields.get("System.State"),
                                 url=item.get("_links", {}).get("html", {}).get("href"))
           if resp.status_code == 404:
               return TicketInfo("invalid", error=f"{repo} has no work item {m.group(1)}")
           # 401/203 (no or bad PAT) and 429 (throttled) can't be judged.
           return TicketInfo("unverified", error=f"Azure DevOps returned {resp.status_code}",
                             rate_limited=resp.status_code == 429)
   ```

2. Add `azure_devops_pat: str | None = None` to `Settings` in `server/app/config.py`, read from
   `AZURE_DEVOPS_PAT` in `from_env()`. Use a PAT with the "Work Items: Read" scope.
3. Register it in `default_registry()` in `server/app/providers/__init__.py`:
   `Registry([GitHub(...), AzureDevOps(settings.azure_devops_pat)])`.
4. Add `AZURE_DEVOPS_PAT: ${AZURE_DEVOPS_PAT:-}` to the `api` service's environment in
   `server/docker-compose.yml`.
5. Add tests next to `server/tests/test_providers.py`: remote parsing, normalization, and the lookup through
   `httpx.MockTransport` (200, 404 and 401).
6. If people will type `AB#123`, widen the plugin's `ticket_pattern`, for example
   `TICKET_TRACKER_PATTERN='^(?:[A-Za-z][A-Za-z0-9_]*-\d+|(?:AB)?#?\d+)$'`.

Existing sessions from those repos move from the `unknown` provider to the new one the next time they're
synced. Run [re-send everything](#re-send-everything-from-a-client) on each client to move their history too.
