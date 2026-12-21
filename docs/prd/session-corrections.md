# PRD: Admin session corrections (reassign, mark wasted)

Status: shipped (plan in `docs/plan.md`, 2026-12-21).

## Problem

Users sometimes pick the wrong ticket at session start, or forget to switch tickets. A session can also burn
tokens on work that went nowhere (a dead-end approach, a runaway loop). Today an admin can't fix either one. Wrong
attribution distorts per-ticket cost, and wasted runs teach the classifiers that tickets of that shape cost more
than they do.

## Decisions (user, 2026-12-20)

- The unit is a **slice**: the usage of one session under one **reported** ticket (the ticket the client sent).
  A session that switched tickets mid-way has one slice per ticket. A slice includes the usage of the session's
  subagent sessions (any depth, via `sessions.parent_id`) under the same reported ticket. Subagents are never
  listed or handled separately.
- **Reassign** moves a slice to another ticket **in the same project** (repo).
- **Wasted** is a per-slice flag. Wasted tokens are left out of **classifier training and validation** (held-out
  errors and the shadow check). Everything else keeps counting them: dashboard, ticket page, budgets, trends,
  activity flow, history estimates, accuracy and the `FINISHED_MIN_TOKENS` threshold.
- A finished ticket stays a training row however much of it was wasted (it still has to pass the
  `FINISHED_MIN_TOKENS` check on its total tokens).
- **Report**: the dashboard and the ticket page show total vs useful tokens (useful = total − wasted).
- **UI**: on the ticket page (actions), plus dashboard columns and tiles.

My own calls (flag any you disagree with):
- **Server only.** Corrections are not sent back to clients. Local budget spend stays per the ticket the user
  chose. A reassignment does change the server-side spend shown against admin budgets.
- The target ticket is typed as a name, normalized by the project's provider (`#12` / `12` → `#12` on GitHub), and
  created if it doesn't exist yet (like sync does). Moving a slice to its own reported ticket undoes the
  reassignment. `UNTRACKED` is a valid target.
- Usage that arrives later for a corrected slice (the session is still running, or a resend) gets the same
  correction on ingest.
- **Only slices with a resolved remote can be corrected** (user, 2026-12-20). The root session's synced
  `repo_remote` must be non-empty, so its project is the real repo, not the `local/<host>/<folder>` placeholder.
  Until then, the slice shows "waiting for git remote" instead of actions. Sessions in folders with no remote can
  never be corrected. This prevents corrections that would lose their match when a late-resolved remote moves the
  session to its real project. A remote that changes *after* a correction (the user edited `origin`) still leaves
  that correction unmatched. That case is rare and accepted.
- Every correction is audited (`who`, `when`, from → to, wasted on/off).
- The correction routes take the client's corrections lock (`lock_client_corrections`) before resolving or
  creating the target ticket, in the same order as `ingest()` (lock, then ticket upserts), so the two can't deadlock.
- Usage rows from before this feature keep a NULL `reported_ticket_id`, read as "same as `ticket_id`" (they were
  never corrected); there is no table-wide back-fill. `apply_corrections` stores the reported ticket on every row it
  changes, so a moved row never loses its original.
- `ingest()` re-applies corrections only to the request's session trees whose root has a correction; rows of other
  trees already equal their reported ticket after the upsert.
- **Known limitation:** if a corrected root session later gets a `parent_id` from a sync, its root changes and the
  correction stops matching. Current clients send `parent_id` when the session is created, so this doesn't happen.
- The one exception to "never dropped": a ticket with **0 useful tokens** (all of it wasted) is left out of training
  and of the shadow check. A label of 0 has no token bucket, and the log error the checks use is undefined at 0.
  The shadow check already skips `actual <= 0` rows.

## Definitions

- **Reported ticket** of a usage row: the ticket the client synced for it (`usage.reported_ticket_id`).
- **Effective ticket**: `usage.ticket_id`, which every existing query already reads. It is the reported ticket
  unless a correction reassigns the row's slice.
- **Root session** of a usage row: its session, followed up `parent_id` to the top. Usage whose session row
  hasn't synced yet counts as its own root until the session row arrives (corrections are then re-applied).
- **Slice key**: `(client_id, root session_id, reported ticket_id)`.

## Requirements and acceptance criteria

### C. Corrections

- **C1 Reassign.** `POST /tickets/{id}/slices/reassign` (`editor`) with `client_id`, `session_id` (root),
  `from_ticket_id` (reported) and `ticket` (target name). It moves every usage row of the slice, subagents
  included, so `ticket_id` becomes the target. It returns 303 to the ticket page the form came from, with
  `msg=slice-moved`. *Test:* a session with a subagent, both under A. Reassigning to B moves all rows. The
  dashboard, ticket pages and trends show them under B.
- **C2 Same project only.** The target is resolved in the slice's reported ticket's project. The form also sends
  `current_ticket_id` (the effective ticket shown), and a slice no longer there → `slice-unknown`. A blank name gives 400 with
  `aria-invalid`. A slice not found (wrong key, or already moved by someone else) → 303 `msg=slice-unknown`.
- **C2b Remote required.** A slice whose root session row is missing or has an empty `repo_remote` → 303
  `msg=slice-no-remote`, with nothing written (both routes). *Test:* a session synced without a remote can't be
  reassigned or wasted. After a resync with a remote, it can.
- **C3 Undo.** Reassigning to the reported ticket removes the reassignment (and the correction row, unless it's
  wasted).
- **C4 Wasted.** `POST /tickets/{id}/slices/wasted` (`editor`) with the slice key and `wasted` = `1`/`0` sets or
  clears the flag on the slice's rows (`usage.wasted`). 303 with `msg=slice-wasted` / `slice-unwasted`.
- **C5 Sticky across syncs.** A resent or new usage row of a corrected slice (including a subagent row whose
  session row arrives in a later request) gets the correction in the same `ingest()` transaction. *Test:* reassign,
  then resync the same rows plus a new one. All stay under B, and `reported_ticket_id` stays A.
- **C5b Concurrency.** `ingest()` and `correct_slice()` take the same per-client advisory lock
  (`queries.lock_client_corrections`) before touching usage, so a sync never misses a correction committed
  alongside it, and the two can't deadlock on usage rows.
- **C6 Audit.** Every change writes a `slice_correction_events` row (slice key, `from`/`to` effective ticket,
  `wasted`, `set_by` = `DASHBOARD_USER`, `set_at`).

### U. Ticket page

- **U1 Sessions table.** A "Sessions" table (with a `<caption>`) lists the slices whose effective ticket is this
  ticket, over all time: user@host, agent, started, tokens, cost, wasted marker, and "moved from <ticket link>" when
  reassigned, newest first, capped at the newest 200 slices (`SLICES_SHOWN`; "newest 200 of N sessions" below the
  table when capped). Each row (with editing on, and a resolved remote; otherwise "waiting for git remote") has a reassign form (ticket name field + button) and a "mark wasted" /
  "not wasted" button. The forms carry the page filters (`form_filters()`).
- **U2 Moved away.** Below it, slices reported under this ticket but moved elsewhere: "moved to <ticket link>" with
  an "undo" button (= C3; the form sends `undo=1` rather than the reported ticket's name).
- **U3 Summary.** The lifetime summary shows useful tokens and wasted tokens/cost next to the totals (only when
  wasted > 0).

### R. Report

- **R1 Dashboard.** The tickets table gets a **Useful tokens** column after Tokens. The tiles get "Wasted" (tokens
  and cost, with the share of total), shown only when the range has wasted tokens. Group rows and colspans line up. *Test:* page test with one wasted slice.
- **R2 SUMS.** `SUMS` gains `wasted_tokens` and `wasted_cost`, so every breakdown can show them.
- **R3 API.** `/api/v1/summary` rows and totals gain `wasted_tokens` and `wasted_cost` (additive).

### M. Training

- **M1** `queries.training_rows()` labels are useful tokens (`TOKENS` over non-wasted rows), so the held-out
  errors are computed on useful tokens too. Only tickets with 0 useful tokens are excluded. `finished_tickets()`
  (the finished definition and history) and `baseline_score()` are unchanged. *Test:* a finished ticket with 30K
  tokens, 25K of them wasted, is a training row with label 5K. One that is fully wasted is not a row.
- **M3** `queries.shadow_rows()` compares predictions with useful tokens (`actual`). The review kind is
  unchanged (hours). *Test:* a wasted slice changes a shadow row's `actual`.
- **M2** Corrections don't trigger retraining by themselves (`train_due` is unchanged). "Retrain now" picks them up.

## Out of scope

- Sending corrections to clients, or changing client-side budgets.
- Moving a slice to another project.
- Bulk actions, or a separate sessions/waste page.
