# PRD: API credentials tab in settings

Status: shipped (2026-12-19), plan in `docs/archive/plan-api-credentials.md`.

## Problem

The coding-agent plugins (Claude Code, Codex, OpenCode) sync with a bearer key from `sync_api_key`. On the server
those keys exist only in the `API_KEYS` env var (`config.parse_api_keys`), so adding, rotating or revoking one means
editing `server/.env` and restarting the stack. Nothing on the dashboard shows which keys exist or which clients
(user@host) are bound to each one.

## Decisions (user, 2026-12-19)

- **Full management on the dashboard, env keys kept.** Keys can be created and revoked on a new settings tab. They
  are stored in Postgres as a hash, and each one is shown only once, right after it's created. Keys from `API_KEYS`
  keep working and are listed read-only, revoked only by editing the env var.
- **Revoking frees the key's clients.** A revoked key gets 401 right away. Its clients are no longer protected by the
  binding, so the next key they sync with takes them over. That is how removing a key from `API_KEYS` works today. No
  per-client revoke.
- **The tabs are sub-pages.** `/settings` stays as the "general" tab (budgeting, projects, models), and
  `/settings/credentials` is the new tab. A shared tab bar of links sits on both pages. No JavaScript.

## Requirements and acceptance criteria

### K. Keys

- **K1 Storage.** New table `api_keys`: `key_id` (text PK, `config.key_id(key)`, so client binding works as it does
  for env keys), `key_hash` (full SHA-256 hex, unique, used for lookup), `name`, `created_at`, `created_by`,
  `revoked_at` (NULL = active). The key itself is never stored or logged. *Test:* after a create, no column holds the
  key.
- **K2 Create.** `POST /settings/credentials` (`editor`) with `name` (trimmed): 1 to 64 characters from `[A-Za-z0-9._@-]`. The
  name must not match an active dashboard key or an `API_KEYS` name (case-insensitive). The server generates
  `tt_` + `secrets.token_urlsafe(32)`. The response is a 200 page (not a redirect, so the key never ends up in a
  URL or in history) with `Cache-Control: no-store`. It shows the key once, plus a ready-to-paste client setup: the
  `TICKET_TRACKER_SYNC_URL` / `TICKET_TRACKER_SYNC_KEY` env lines and the `config.json` fields, with the sync URL taken
  from the request's base URL (the client appends `/api/v1/sync`). Each of the three blocks has a copy button: it
  uses the clipboard where the browser allows it (HTTPS or localhost), and otherwise selects the text for Ctrl+C; a
  `role="status"` line says which happened. A "done, I've copied it" button (a GET form to
  `/settings/credentials?msg=key-copied`) acknowledges it: the tab reloads without the key, with the flash "Key created;
  it is no longer shown." *Test:* 200, `no-store`, the key is on the page and its hash is in the table; the page has
  a copy button per block and the acknowledgement form; the GET it leads to shows the flash and not the key.
- **K3 Invalid name.** An empty name, a name that is too long, has bad characters or is a duplicate re-renders the
  tab with 400, the error, and `aria-invalid` on the field (`_macros.field`). *Test:* each case → 400, no row.
- **K4 Revoke.** `POST /settings/credentials/{key_id}/revoke` (`editor`, `danger_form`, confirmed in the modal dialog) sets
  `revoked_at`, then 303 → `/settings/credentials?msg=key-revoked`. An unknown or already-revoked key gives
  `msg=key-unknown` (`FLASH_ERRORS`). Env keys have no revoke button, and posting their `key_id` gives `key-unknown`.
  *Test:* revoke → 303 + row revoked; revoking again → `key-unknown`.
- **K5 Authentication.** `client_key()` accepts an `API_KEYS` key (constant-time compare, as today) or an active
  dashboard key (lookup by `key_hash`, only when no env key matches). It returns `(name, key_id)` either way. A
  revoked or unknown key gives 401. A database error during the lookup gives 503 with no details (fail closed, as
  the login check does). `ingest()` re-checks a dashboard key at the start of its transaction (`FOR SHARE`), so a
  key revoked after the lookup writes nothing and gets 401, and a revoke can't land in the middle of a sync. *Test:* a
  new key syncs (200); after revoke → 401; an env key still works; a failing database → 503; a key revoked after the
  lookup → 401 with no rows written.
- **K6 Binding.** A client's key is current while it is an `API_KEYS` key (ids passed to `ingest()`) or an active
  dashboard key (checked by the binding upsert itself, in the same statement). *Test:* a client bound to
  dashboard key A gets 403 with key B while A is active; after A is revoked, B takes it over (200).
- **K7 Startup.** The "every sync request will be rejected" warning is logged only when `API_KEYS` is empty **and**
  there's no active dashboard key. `docker-compose.yml` no longer requires `API_KEYS`.

### T. The tab

- **T1 Tab bar.** `/settings` and `/settings/credentials` both show a tab bar (`general` · `credentials`) as a
  `<nav aria-label="settings sections">` of links. The current tab has `aria-current="page"`. Breadcrumbs:
  `dashboard / settings / credentials`.
- **T2 Keys table.** It has a `<caption>` and one row per key: name, source (`dashboard` / `API_KEYS`), fingerprint
  (`key_id`, dashboard keys only: an `API_KEYS` key may be hand-picked, and its fingerprint is an unsalted hash of
  it, so it is never shown), created (and by whom, for dashboard keys), last used (max `clients.last_seen` of its clients, `—` if
  none), number of clients, status (`active` / `revoked <time>`), and a revoke action for active dashboard keys when
  `can_edit`. Revoked keys are listed after the active ones, muted.
- **T3 Clients table.** It has a `<caption>` and one row per `clients` row: user@host, client id (first 8
  characters), key name, key status (`active` / `revoked` / `removed`: the key is in neither source any more), first
  seen and last seen. Newest last seen first. A client never bound to a key shows `—`.
- **T4 Read-only and viewers.** Viewing goes through `viewer`, like `/settings`. Without `DASHBOARD_PASSWORD`, the
  create form and the revoke buttons are hidden and the read-only comment from `/settings` is shown. Writes go
  through `editor` (403 / 401 / same-origin, as today).
- **T5 Look.** The existing conventions apply: terminal style, tokens only, no inline `display:flex` / `color:var(`
  styles, captions on every table (the `test_ui.py` checks cover the new page).

### D. Docs

- **D1** README (server env table and setup), `recipes.md` (rotate or revoke a key: dashboard path first, env path
  kept), `gotchas.md` (a revoked key frees its clients; the key is shown once), and the server bullet in CLAUDE.md.

## Out of scope

- Per-client revoke or blocking, key expiry, scoped keys (read-only and so on), several dashboard users.
- Any change to the client plugin: it already sends `Authorization: Bearer <sync_api_key>`.
