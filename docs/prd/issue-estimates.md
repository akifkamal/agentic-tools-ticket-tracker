# PRD: Issue complexity and cost estimates

Status: draft, 2026-11-21. Stage 1 is planned in `docs/plan.md`; stages 2-4 get their own plan once the previous
stage ships.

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
the benchmark (`docs/plan.md`, "Benchmark findings"): CodeGraph's `affected` saturates on big repos (~1,200 test
files for one Django file), so they carry no signal.

## Token estimate precedence

1. Repo classifier, once trained and better than the next option on held-out tickets (pooled cross-repo model
   for repos below the threshold).
2. History: median and p25-p75 of finished tickets in the same `agent_tier`, per repo, across repos when the repo
   has fewer than 5.
3. Decider guess: probability-weighted midpoint of the `agent_tokens` buckets; range = smallest bucket span
   covering 80 % probability.

Every estimate is labelled with its source (`classifier vN`, `history n=12`, `decider guess`). Estimates are
stored as tokens and priced at display time.

## Stages and acceptance criteria

### Stage 1: scoring job

- [ ] A GitHub project can be opted in and out from a project settings page. Opting out stops scanning and deletes
      the clone and index; scores are kept. `unknown` / `local/...` projects cannot be opted in.
- [ ] Settings writes are only possible when `DASHBOARD_PASSWORD` is set, need the basic-auth login, and reject
      cross-origin requests. Without a password the dashboard stays read-only.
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

- [ ] Per repo, training starts at `TRAIN_MIN_TICKETS` (50) finished, labelled tickets and repeats every
      `TRAIN_EVERY` (20) new ones; a pooled model is trained across repos.
- [ ] Inputs: baseline score answers and features; label: actual total tokens (incl. subagents) bucketed by the
      repo's own quartiles, each bucket with its median tokens.
- [ ] A new model is promoted only if it beats the current predictor on held-out tickets; each model version is
      stored and every estimate names the version that made it.
- [ ] A review-effort classifier trains only on tickets with hand-entered review hours, same thresholds.
- [ ] A "retrain now" action exists (write-protected).

### Stage 4: agent budget suggestions

- [ ] The sync response carries estimates for the open issues of the projects in the request; the client stores
      them in a local `estimates` table. Hooks make no network calls.
- [ ] Choosing a ticket with a stored estimate shows tier, expected tokens and cost range, and a suggested
      `budget` at p75. Without a stored estimate nothing is shown.
- [ ] `auto_budget_from_estimate` (default false) sets the p75 budget automatically and says so, and never
      replaces a budget already set.
- [ ] Works for Claude, Codex and OpenCode; hook failures still never break the agent.

## Risks

- Decision models can be steered by crafted input; on public repos an issue author could bias a tier. Low impact
  while estimates are advisory, higher with `auto_budget_from_estimate`.
- Small data: most repos may never reach 50 finished tickets, so history and decider guesses carry the estimate.
- The decider's token buckets are uncalibrated for these agents; expect 2-3x absolute error until history exists.
- Strands Decider serving, context limit and CPU latency, and CodeGraph's offline behaviour and index time on large
  repos, are unverified (stage 1 spike).
