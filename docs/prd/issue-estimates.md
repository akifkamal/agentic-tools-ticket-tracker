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
- [ ] A score stores all question answers with probabilities, features, retriever, context files and symbols,
      repo commit, decider model and `scorer_version`.
- [ ] A failure on one issue (decider error, CodeGraph crash, bad issue text) is saved on that issue's score
      attempt and does not stop the pass; a failure on one project does not stop other projects. The loop
      survives any exception.
- [ ] The settings page shows the last pass time, issues scored, and the last error per project.
- [ ] No issue text or code leaves the server host (decider and CodeGraph run locally).

### Stage 2: portal and API

- [ ] An Estimates view lists open issues of a project with tiers, implement/review hours, human cost (hours ×
      `HOURLY_RATE`, per project, global default), expected agent cost with range and source, and net saving
      (human cost − agent cost − review cost), sortable by net saving.
- [ ] The ticket page shows an estimate-vs-actual panel for finished tickets: baseline prediction vs actual tokens,
      predicted vs measured review effort, plus per-repo accuracy.
- [ ] PR signals (review rounds, review comments, lines changed, time to first approval) are collected for finished
      tickets via linked PRs; a missing PR-read permission is reported, not fatal.
- [ ] Optional hand-entered "actual review hours" and "hours by hand" fields on the ticket page (write-protected
      like stage 1); hand entries override PR signals. The portal shows how many finished tickets have them.
- [ ] `GET /api/v1/estimates?repo=&ticket=` returns the estimate, its source and range.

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
