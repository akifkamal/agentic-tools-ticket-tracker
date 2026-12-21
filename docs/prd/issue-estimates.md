# PRD: Issue complexity and cost estimates

Status: stages 1-2 shipped (plans in `docs/archive/`). Stages 3-5 (stage 5 = admin budgets) are planned in
`docs/archive/plan-stage-3.md` (2026-11-23). Stage 6 (shadow classifiers) is planned in `docs/plan.md` (2026-12-20).

## Problem

The server records what each ticket *cost* in agent tokens, but nothing says what a ticket was *worth*: how much
human effort it saved, how much review it still needed, or what it should have cost. Without an estimate made
before work starts, there is no way to decide which issues to hand to an agent, what budget to give them, or
whether the agents are paying off.

## Goal

A scheduled server job scores every open issue of opted-in repos against the repo's code, using a local
decision model (Strands Decider). Scores feed an estimate of human effort (implement + review) and of agent
token consumption, which the portal compares with actuals and, later, the agents use to suggest a budget. Once a
repo has enough finished tickets, a classifier trained on actual consumption takes over the token estimate.

## Non-goals

- Generated text (rationales, summaries). Decision models only score fixed options.
- Scoring tickets from non-GitHub providers, `unknown` or `local/...` projects.
- Measuring human effort precisely. Actual human hours come from PR signals and optional hand entry only.
- Changing the client's "no network in hooks" rule.

## Concepts

- **Decider**: a System One decision model, served locally over HTTP. Given a state (text) and a fixed set of
  options it returns `{option: probability}`. Default backend: Strands Decider (Apache-2.0, open weights),
  behind an adapter so another backend (e.g. Microsoft-Decision-1) can be added by config.
- **Score**: one scoring of one issue: the decider's answers to every question, the features, the context it
  saw, and the versions that produced it. Scores are append-only (history).
- **Baseline score**: the last score taken before the ticket's first usage row (`recorded_at`). It is the
  prediction every comparison uses. A ticket with usage is never re-scored, so the baseline is fixed.
- **Late score**: an open ticket that already had usage before it was ever scored (typically work in progress when
  estimates were turned on) gets exactly one score against the current code, flagged `late`. It gives the ticket
  an estimate, but it is never a baseline: it is excluded from estimate-vs-actual comparisons and from classifier
  training, because the code may already contain part of the fix. It is never re-scored.
- **Finished ticket**: provider state `closed` and no usage for 7 days. Reopening removes it from the finished
  set until both hold again. Finished tickets with less than 10K total tokens are excluded from token labels.

## Questions asked per issue

All questions go to the decider in one request per issue; options are fixed and versioned (`scorer_version` =
hash of the question set + decider model id).

| Key | Question | Options |
|---|---|---|
| `human_tier` | Complexity for a human developer | 1-5 |
| `implement_hours` | Human hours to implement | `<1h`, `1-4h`, `4h-1d`, `1-3d`, `>3d` |
| `review_hours` | Human hours to review the change | same buckets |
| `agent_tier` | Difficulty for a coding agent | 1-5 |
| `agent_tokens` | Agent token consumption | `<200K`, `200K-1M`, `1-3M`, `3-10M`, `>10M` (configurable) |
| `spec_clear` | Actionable without clarification | yes / no |
| `verification` | Result verifiable automatically | auto / manual |
| `env_setup` | Needs services, secrets or data to run | yes / no |
| `schema_change` | Needs a schema or data migration | yes / no |
| `multi_module` | Touches more than one module | yes / no |
| `needs_tests` | Needs new or changed tests | yes / no |

## Context given to the decider

In this order, truncated to the decider's token budget:

1. Issue title, labels and body (body capped at ~1.5K tokens). Comments are excluded, since they leak the
   solution once work starts.
2. Files and identifiers the issue names explicitly, matched against the clone.
3. The top 5 files from code-aware BM25 over the clone (path and top symbols with signatures), each with
   CodeGraph `impact -d 2` numbers (callers, files spanned) for its 1-2 key symbols. CodeGraph only adds numbers;
   when it fails, times out or isn't installed, the context is built from BM25 alone.
4. A repo outline (top-level folders and file counts).

Every score records the retriever used and the files (path + blob sha) and symbols included. Impact numbers
(symbols matched, callers, files spanned) are stored as features. Max depth and test coverage were dropped after
the benchmark (`docs/archive/plan-stage-1.md`, "Benchmark findings"): CodeGraph's `affected` saturates on big repos (~1,200 test
files for one Django file), so they carry no signal.

## Token estimate precedence

1. Classifier, once its scope is live (stage 6): the repo × main-agent-model classifier, else the pooled one.
   (Stage 3's rule, promotion on held-out tickets, is replaced by stage 6's shadow check.)
2. History: median and p25-p75 of finished tickets in the same `agent_tier`, per repo, across repos when the repo
   has fewer than 5.
3. Decider guess: probability-weighted midpoint of the `agent_tokens` buckets; range = smallest bucket span
   covering 80 % probability.

Every estimate is labelled with its source (`classifier v3 (project)`, `classifier v2 (pooled)`, `history n=12`,
`decider guess`). Estimates are stored as tokens and priced at display time.

Every estimate also has a **suggested budget** in tokens: the history p75; the decider guess's p75; the
classifier's p90 (decided 2026-11-23). For the decider and the classifier the percentile comes from their bucket
distribution, interpolated logarithmically within the bucket (`lo × (hi/lo)^f`, consistent with the geometric
midpoints) on the same closed edges as the range. The estimate names the percentile it used.

## Stages and acceptance criteria

### Stage 1: scoring job

- [ ] A GitHub project can be opted in and out from a project settings page. Opting out stops scanning and deletes
      the clone and index; scores are kept. `unknown` / `local/...` projects cannot be opted in.
- [ ] Settings writes are only possible when `DASHBOARD_PASSWORD` is set, need the dashboard login (session cookie
      or basic auth), and reject cross-origin requests. Without a password the dashboard stays read-only.
- [ ] An admin can set, replace and remove a per-project GitHub token. It is write-only (the page shows a hint
      like `ghp_...a1b2` and when it was set), checked on save against `GET /repos/{repo}` with the permissions
      it lacks reported, rejected if it cannot read the repo, encrypted at rest with `SECRET_KEY`, and unavailable
      (with an explanation) when `SECRET_KEY` is unset.
- [ ] The project token is used for cloning, listing issues and validator lookups, falling back to `GITHUB_TOKEN`.
      It never appears in argv, `.git/config`, logs or error columns.
- [ ] Each pass (every `SCORE_INTERVAL_SECONDS`, default 86400; off without `DECIDER_URL` or at 0) fetches a
      shallow clone of each opted-in repo, syncs its CodeGraph index, lists open issues (excluding PRs) and
      creates ticket rows for issues the server has not seen.
- [ ] Each pass first checks the decider's `/health` (also when `DECIDER_MODEL` is set). While it isn't ready, or
      when it becomes unreachable mid-pass (connect error, timeout, 503 after retries), nothing more is cloned or
      scored, no error rows are written for the issues left, each project's status says "decider not ready", and
      the next pass runs after `SCORE_RETRY_SECONDS` (default 300) instead of the full interval.
- [ ] Repos larger than `SCORE_MAX_REPO_MB` are skipped and flagged on the settings page. The size comes from the
      GitHub API before cloning (the clone, without the CodeGraph index, is measured too); an existing clone over
      the limit is deleted.
- [ ] An open issue without usage is scored when: never scored; its title/body/labels hash changed; a file in its
      last context changed (blob sha); `scorer_version` changed; or its last score is 30+ days old. Never-scored
      issues go first; at most `SCORE_MAX_ISSUES` per pass.
- [ ] A ticket with any usage is never re-scored, and its baseline score is retrievable.
- [ ] An open ticket with usage and no successful score gets one late score (`late = true`), scored after
      untouched never-scored issues; late scores are never baselines and are never re-scored.
- [ ] The server logs each pass's summary and per-project outcome at INFO (`LOG_LEVEL`), never a token.
- [ ] A score stores all question answers with probabilities, features, retriever, context files and symbols,
      repo commit, decider model and `scorer_version`.
- [ ] A failure on one issue (decider error, CodeGraph crash, bad issue text) is saved on that issue's score
      attempt and does not stop the pass; a failure on one project does not stop other projects. The loop
      survives any exception.
- [ ] The settings page shows the last pass time, issues scored, and the last error per project.
- [ ] No issue text or code leaves the server host (decider and CodeGraph run locally).

### Stage 2: portal and API

Decided for stage 2: one dashboard login keeps full access (no viewer/admin split). Money is USD.

Definitions:
- **Expected hours** = Σ p(bucket) × bucket midpoint, midpoints `<1h` 0.5, `1-4h` 2.5, `4h-1d` 6, `1-3d` 16,
  `>3d` 32 (8-hour days).
- **Human cost** = expected implement hours × hourly rate. **Review cost** = expected review hours × hourly rate.
  **Agent cost** = expected tokens × rate. **Net saving** = human cost − agent cost − review cost.
- **Budget pricing**: a budget model and a blended rate in USD per 1M tokens. The rate used is the first of:
  project setting → global setting → the project's observed blended rate (Σ `cost_usd` ÷ Σ tokens over the last
  90 days, needs ≥ 1M priced tokens) → the observed rate across all projects (same rule) → `DEFAULT_USD_PER_MTOK`
  (default 3). The hourly rate is project setting → global setting; when neither is set, cost and saving columns
  say "set an hourly rate" instead of a number.
- **Finished ticket** as defined above, plus: it has a non-late baseline score and ≥ 10K tokens.
- **Decider guess** details: the open buckets are closed at half the first boundary and twice the last, both for
  the geometric midpoints and for the reported range; probabilities are normalized over the known options; ties
  between equally short 80 % spans go to the one with more probability, then the lower one. History quartiles use
  linear interpolation. Most-probable ties go to the smallest option.

Criteria:
- [ ] A global `/settings` page (linked from the dashboard header) and a "Budgeting" section on each project's
      settings page let the dashboard user set budget model, rate and hourly rate. The model field offers the models
      seen in usage (global: all projects; project: that project) and accepts free text; choosing a model prefills
      its observed blended rate, which stays editable. Project fields left blank inherit the global ones. Writes use
      the stage-1 `editor` protection.
      *As built:* prefill only offers rates for models with ≥ 1M priced tokens in the last 90 days, and never
      overwrites a rate the user typed.
      *As built:* the `/settings` link is the `global` entry of the "settings:" line under the dashboard's filters,
      next to the per-project settings and estimates links, not in the page's top bar.
- [ ] A project Estimates view lists the project's open issues (including issues with no usage) with: tiers (most
      probable + probability), expected implement and review hours, human cost, review cost, expected agent tokens
      with range, agent cost, net saving, the token estimate's source (`history n=12` / `decider guess`) and the
      rate's source, and a "late" marker for late scores. Sortable by net saving, agent cost and tier. Issues
      without a successful score show why (not yet scored / last error).
      *As built:* the rate (and hourly rate) and their sources are shown once in the view's header, since one rate
      applies to the whole project; the per-row source column is the token source (`history n=12 (project)` /
      `history n=12 (all projects)` / `decider guess`). The API repeats the rate source at the top level.
- [ ] Expected tokens use history (median and p25-p75 of finished tickets with the same most-probable agent tier:
      project when it has ≥ 5, else all projects when ≥ 5) and fall back to the decider guess (probability-weighted
      geometric midpoints of the token buckets; range = smallest contiguous bucket span covering 80 %).
- [ ] Every ticket page (reachable from the Estimates view, including unworked issues) shows the current estimate.
      For finished tickets it also shows baseline prediction vs actual tokens and cost, and predicted vs measured
      review effort. The Estimates view header shows per-repo accuracy over finished tickets (share whose actual
      token bucket equals the baseline's most probable bucket; median actual ÷ expected tokens).
- [ ] PR signals (linked merged PRs; per PR: review rounds, review comments, lines changed, time from opened to
      first approval) are collected for finished tickets and shown on the ticket page; a token without Pull requests
      read access is reported on the project settings page, not fatal.
      *As built:* "linked" means the issue timeline's `cross-referenced` events, which include merged PRs that
      merely mention the issue, not only those that close it. Only the project's own token is reported on the
      settings page (cleared after a successful fetch with it); a global `GITHUB_TOKEN` without access is logged.
- [ ] Optional hand-entered "actual review hours" and "hours by hand" on the ticket page (editor-protected, with
      entered-at time); hand entries are shown as authoritative over PR signals. The Estimates view shows how many
      finished tickets have them (either field counts).
- [ ] `GET /api/v1/estimates?repo=&ticket=` (dashboard login) returns, per open issue or for one ticket, the
      estimate fields above with sources and ranges, as JSON.

### Stage 3: classifier

Decided (2026-11-23): scikit-learn (multinomial logistic regression on standardized inputs) is added to the
server's requirements. Models are pickled into Postgres together with the scikit-learn version; a model saved by
another version is not loaded (the next training check retrains).

Definitions:
- **Inputs**: the baseline score's answers (every option's probability, in a fixed order from the question set)
  and its numeric features (missing = 0, plus a "missing" indicator). Inputs depend on `scorer_version`: only
  tickets whose baseline has the current `scorer_version` train or are predicted by a model; others fall back.
  The training check knows the current `scorer_version` without the decider: from the question set and
  `DECIDER_MODEL` when set, else the newest successful score's.
- **Labels (tokens)**: actual total tokens (incl. subagents) bucketed by the training set's own quartiles (repo
  model: the repo's; pooled: all repos'); each bucket keeps its median tokens. A model's expected tokens are
  Σ p(bucket) × bucket median; its range is the smallest bucket span covering 80 %; its suggested budget is the
  p90 of the bucket distribution, as above.
- **Held out**: the newest 20 % of the training set by finish time, at least 10 tickets. Error is the median
  |log(expected ÷ actual)|. The candidate (trained on the rest) is compared with the current predictor, i.e.
  what the estimates would otherwise show (repo model: the repo's active model, else the pooled active model;
  pooled model: the pooled active model; else history with the ticket left out, else decider guess; review: the
  active review model, else the decider's expected review hours) on the same tickets, and promoted only when its
  error is lower. An active model may have seen those tickets in training (it was refitted on all of them). A promoted candidate is refitted on all tickets before it is stored as active.
  *Superseded by stage 6:* the held-out comparison (now against the baseline estimate) is stored for information
  only; every successful training becomes the current version, and the shadow check decides what is shown.
- **Finished at**: the ticket's last usage `recorded_at`.

Criteria:
- [ ] Per repo, training starts at `TRAIN_MIN_TICKETS` (50) finished, labelled tickets with a current-version
      baseline and repeats every `TRAIN_EVERY` (20) new ones; a pooled model is trained the same way across repos.
      A training check runs every `TRAIN_CHECK_SECONDS` (default 3600, 0 = off) and does not need the decider.
      *Superseded by stage 6:* per repo × agent model instead of per repo.
- [ ] Precedence of the token estimate: repo model → pooled model (repos without a promoted repo model) → history →
      decider guess. Every estimate names the version that made it.
      *Superseded by stage 6:* only live scopes are shown (repo × main model, then pooled).
- [ ] A new model is promoted only if it beats the current predictor on held-out tickets; every trained model
      version (promoted or not) is stored with its training size, held-out size and both errors, and listed on the
      project settings page (pooled: on `/settings`).
      *Superseded by stage 6:* every successful training becomes current; going live is the shadow check's job.
      Versions are still stored with both sizes and errors and listed per scope.
- [ ] A review-effort classifier trains only on finished tickets with hand-entered review hours, same thresholds;
      labels are the review-hour buckets; it is compared with the decider's expected review hours and, when
      promoted, replaces them (source shown).
      *Superseded by stage 6:* "promoted" now means its scope is live.
- [ ] A "retrain now" action exists on the project settings page and `/settings` (pooled), `editor`-protected. It
      trains regardless of `TRAIN_EVERY` (still needs `TRAIN_MIN_TICKETS`) and reports the outcome. One scope
      trains in one place at a time: while it is being trained (by the training check or another "retrain now"),
      "retrain now" says training is already running, and the training check skips that scope. Reloading the page
      after a retrain shows the outcome again without training again.
- [ ] The first training check runs a short while after start-up, not at start-up; shutdown waits for a check in
      progress to stop after its current scope.
- [ ] A training failure is logged and stored on the model row; it never stops the loop or the dashboard.

### Stage 4: agent budget suggestions

- [ ] The sync response carries estimates for the open issues of the projects in the request (GitHub projects with
      estimates enabled; issues with a successful score, newest first, at most `SYNC_ESTIMATES_MAX` = 2000 per
      project; a failure building them sends `estimates: null`, never fails the sync, and the client then keeps its
      stored estimates): ticket, repo, agent tier with probability, expected tokens, range,
      suggested budget and its percentile, rate and source. A project's list is reused for up to 60 s while its
      scores, active models, budgeting settings and tickets are unchanged (a client's sync pass sends several
      requests); the observed rate and the token history can lag by that long. The client replaces its local `estimates` rows for those repos. Hooks make no network
      calls.
- [ ] Repo-aware matching (decided 2026-11-23: matching only; the local tickets table stays keyed by name). The
      sync response maps each git remote in the request to its server repo; the client caches folder → remote →
      repo, so a session in a folder that has synced before knows its repo without network. Ticket names match
      when equal after trimming, dropping a leading `#` and ignoring case (`12` = `#12`), within the session's
      repo. Only when the repo isn't known yet (a folder never synced, or no remote) is the name matched across
      repos: a single repo matches, several show nothing (as with titles).
- [ ] Choosing a ticket with a stored estimate shows tier, expected tokens and range, cost range (range × rate)
      and its source, and a suggested `budget <N> tokens` (the suggested budget, naming its percentile). Without
      a stored estimate nothing is shown.
- [ ] `auto_budget_from_estimate` (default false) sets the suggested budget automatically (tokens) and says so, and
      never replaces a budget already set (by the user, a configured default or an admin).
- [ ] Works for Claude, Codex and OpenCode; hook failures still never break the agent.

### Stage 5: admin budgets and budget history

Decided (2026-11-23): an admin budget is **locked** on every client, and the server keeps the full budget history.
The dashboard login is the admin (one login, as in stage 2).

- [ ] The ticket page has a "Budget" panel (`editor`-protected writes) where the admin sets a ticket's budget in
      USD and/or tokens (a blank field = no limit of that kind), for any ticket including unworked issues, and can
      clear it. Values must be > 0 and within sane bounds.
- [ ] Clients sync their own budget changes up: every change made with `budget …` or `set-budget` (source `user`),
      from the configured default (`default`) or from the estimate (`auto`), with the resulting USD and token
      values, the time, and the session it applies to (the session that set it, else the ticket's latest session;
      a change with no session yet waits until one exists). Resending is harmless (keyed by client + event id).
- [ ] The server keeps an append-only budget history per ticket: source (`user`, `default`, `auto`, `admin`,
      `admin cleared`), USD, tokens, when, and who (the admin's login name, or the client's user and host).
- [ ] The ticket page shows the budget in force and its source. While an admin budget is active it is marked
      "set by admin" with who and when, and each client budget it replaces is listed as "overridden by admin";
      then the full history. The Estimates view shows each issue's budget with an "admin" marker.
- [ ] The sync response carries the active admin budgets of every ticket in the projects of the request (so a
      ticket not yet worked on is covered), and which projects it covers. The client applies them when it syncs
      and when a ticket is chosen (from its local copy, no network). Matching uses the repos the ticket was worked
      in on this client (its sessions' repos, stage 4 rule): one known repo → that repo's admin budget; several
      repos, or repo not known yet → the lowest of each field over the matching repos,
      resets `last_alert_pct` and any "continue anyway" when the value changes, and records the change locally as
      source `admin` (not sent back up). An admin budget missing from a covered project's list has been cleared:
      the client restores its own latest non-admin budget.
- [ ] While an admin budget is active on a client: `budget …` and `set-budget` are refused with a message naming
      the admin budget; the auto budget and configured defaults never replace it; status lines say "(set by
      admin)"; with `hard_budget`, "continue anyway" is refused and the pause message says to ask the admin.
- [ ] An admin budget takes effect on a client at its next sync (Stop / SessionEnd / OpenCode turn, throttled by
      `sync_interval_seconds`); the panel says so.

### Stage 6: shadow classifiers per repo and agent model

Decided (2026-12-20, replaces stage 3's scopes and promotion rule): estimates start from the decider and history;
classifiers train per repo × agent model and across everything, record their predictions in the background, and
are only shown once they have beaten the non-classifier estimate on tickets that finished after the prediction was
recorded.

Definitions:
- **Agent model** (of a ticket): the normalized `usage.model` with the most tokens among the ticket's usage
  (subagents included). Normalized = lowercased, a `provider/` prefix dropped, a trailing `-YYYYMMDD` date dropped.
  Usage without a model is ignored; a ticket with no modelled usage has no agent model.
- **Main model** (of a repo): the normalized model with the most tokens in the repo's usage of the last 90 days.
  Open issues are predicted for it.
- **Scopes**: one per (repo, agent model) and one pooled scope across all repos and models. Stage 3's per-repo
  scope is retired: its models stay listed but are no longer used.
- **Baseline estimate**: what the estimate is without a classifier: history, else the decider guess (review: the
  decider's expected review hours).
- **Recorded prediction**: a row stored while an issue's latest good, non-late score has no usage yet. Each pass
  records the decider guess, the history estimate and the current version of every applicable classifier
  (pooled, and every repo × model scope of the issue's repo, not only its main model's: each scope needs
  predictions of its own for its shadow check) for that score, once per score and model version. A finished ticket's
  predictions are those of its baseline score recorded before its first usage, the latest per source.
- **Shadow check** (per scope and kind): the last `SHADOW_WINDOW` (10) finished tickets, by finish time, that have
  both a recorded prediction from any version of the scope and a recorded baseline estimate; for a repo × model
  scope only tickets of that repo whose agent model is that model. The scope is **live** when the window is full,
  the classifier's median |log(predicted ÷ actual)| is lower than the baseline estimate's, and the classifier is
  strictly closer (a tie is not a win) on at least `SHADOW_WIN_SHARE` (60 %) of the window's tickets. The check
  runs on every training check; a live scope that stops passing goes back to shadow.

Criteria:
- [x] Token estimate precedence: the repo × main-model classifier when its scope is live → the pooled classifier
      when live → history → decider guess. Source labels name the scope (`classifier v3 (project · claude-opus-4-5)`,
      `classifier v2 (pooled)`). *As built:* pages show them as "(this repo · …)" and "(all projects)"; the JSON
      keeps the stored strings.
- [x] A scope trains at `TRAIN_MIN_TICKETS` (50) finished tickets of that scope with a current-version baseline,
      then every `TRAIN_EVERY` (20) new ones. Every successful training becomes the scope's current version
      (recorded from then on); its held-out errors against the baseline estimate are stored for information only
      and no longer decide anything.
- [x] Predictions are recorded for every open issue with a predictable score, by the scoring pass and the training
      check, without the decider being called again. Recording is idempotent per score, source and model version.
      *As built:* only positive values are recorded, and a history row only when history gives the estimate.
      Every repo × model scope of the issue's repo records (not just the main model's), so a scope whose model
      isn't the repo's main one can still fill its window; precedence still shows only the main model's scope.
      Existing rows are skipped before inserting, so a pass with nothing new draws no ids (`prediction_id` is a
      `bigint`).
- [x] The shadow check is stored per scope and kind (window size, both errors, win share, live, live since) and
      shown with the scope's versions on the project settings page (pooled: `/settings`): "recording, k of 10
      finished tickets", "live since …" or "recording, not ahead of history/AI estimate (errors …)". Going live and
      going back are logged.
      *As built:* one block per scope (the repo's main model first), a status line per kind with a current
      version; the window is `SHADOW_WINDOW` ("k of N"); "recording, no finished tickets yet" before any finished
      ticket counts; "live since …" and "not ahead" add both errors and the win share; review says "not ahead of
      the AI estimate". Held-out columns are labelled "held-out vs baseline, for information". Stage 3's per-repo
      models are listed under a collapsed "earlier per-repo models (no longer used)".
- [x] The review classifier follows the same rule against the decider's expected review hours, on tickets with
      hand-entered review hours.
- [x] "Retrain now" on a project retrains every repo × model scope of that project that has reached the minimum.
      *As built:* it runs the shadow check of the scopes it trained, but doesn't record predictions; the next training check or scoring pass does.
- [x] The Estimates view, the ticket page, `GET /api/v1/estimates` and the sync `estimates` keep using one engine,
      so they agree.

## Risks

- Stage 6 goes live slowly by design: a ticket counts only if a classifier predicted it before work started and it
  then finished (closed, 7 days idle), so the first live scope comes weeks after the first training. Repo × model
  scopes need 50 finished tickets of one model in one repo; most repos will rely on the pooled scope.
- A new model release (a new normalized id) starts a new repo × model scope from zero.
- Decision models can be steered by crafted input; on public repos an issue author could bias a tier. Low impact
  while estimates are advisory, higher with `auto_budget_from_estimate`.
- Admin budgets reach a client only when it syncs; an offline client keeps working under its own budget until then.
- Any API-key holder can name a git remote in a sync request (a session's `repo_remote`) and receive that project's
  open-issue names, estimates and admin budgets, without having worked in it. Acceptable while API keys are
  handed out within one organisation; keys shared across organisations would need per-key project scoping.
- Pickled models run code when loaded; they are only ever written by the server itself into its own database.
- Small data: most repos may never reach 50 finished tickets, so history and decider guesses carry the estimate.
- The decider's token buckets are uncalibrated for these agents; expect 2-3x absolute error until history exists.
- Strands Decider serving, context limit and CPU latency, and CodeGraph's offline behaviour and index time on large
  repos, are unverified (stage 1 spike).
