# Plan: issue estimates, stage 1 (scoring job)

Spec: `docs/prd/issue-estimates.md`, "Stage 1". All changes are in `server/` plus docs; the client is untouched.

Tests follow the existing style: `unittest`, `httpx.MockTransport` for GitHub and the decider, DB tests gated on
`TEST_DATABASE_URL`. Run with `cd server && python -m unittest discover -s tests -t .`.

## Task 0: spike (no TDD, findings recorded below before Task 1 starts)

- Serve Strands Decider 2B locally. Record: how it is served (bundled server? `systemone`-compatible endpoint?
  SGLang `/v1/score`?), request/response shape, context limit, CPU latency per decision, image size.
  **Gate:** if it cannot be served over HTTP from a container, stop and revisit the backend choice.
- CodeGraph 1.6.x on a fresh clone of this repo: confirm `init`/`sync`/`context --format json --no-code`/
  `impact --json`/`affected` work with no network access (run in a container with `--network none`), whether it
  starts background daemons (and how to stop them), index time and size, and the JSON shapes. Save sample outputs
  as test fixtures in `server/tests/fixtures/codegraph/`.
- Try 5 real issues end to end by hand; note whether `context` finds the right code.

### Spike findings

Run 2026-11-21 on Windows 11 + Docker 29 (WSL2 engine), RTX 4070 Laptop 8 GB. Throwaway files lived in the session
scratchpad; nothing under `server/app` changed.

**Gate: PASS.** Strands Decider ships its own HTTP server (`strands-decider serve`, FastAPI/uvicorn) and the repo has
a Dockerfile for it (`deploy/sagemaker/Dockerfile`, a generic `pytorch/pytorch:2.7.1-cuda12.6` image, `DEVICE=cuda|cpu`
build arg). It ran unchanged from a container. No wrapper service is needed.

#### Strands Decider

- Source: `strands-labs/strands-decider` at `main` (PyPI 0.4.0). Models are on HF under `StrandsAgents/`. The
  smallest model that fits 8 GB of VRAM is **`StrandsAgents/strands-decider-2B-qwen3.5-v1-2610`** (1.9B, Qwen3.5-2B-Base
  torso + LoRA + pointer head, Apache-2.0). The Gemma 4 models (E2B v1/v2 and up) need 9 GB or more of GPU memory in bf16,
  and 19 GB or more of RAM on CPU (fp32). E2B v2 (`-2611`) has a 16,384-token window, but its Gemma 4 support isn't on
  PyPI yet.
- No SGLang `/v1/score`, no Ollama, no OpenAI-style API: the repo doesn't mention either. llama.cpp shows up only inside
  the AWS Lambda image, behind a custom C shim. The one HTTP API is "System One" (the Jev API shape):
  - `POST /v1/systemone` (alias `POST /invocations`), `GET /health` (alias `/ping`; returns the model, `max_length`,
    device, temperature). The server has no auth and binds to 127.0.0.1 unless you pass `--host 0.0.0.0`.
  - Request: `{"state": str|dict|list, "questions": {"<key>": Question, ...}, "model"?: str, "images"?: [b64]}`.
    Question types:
    - `{"type":"noul","instructions":str,"criteria"?:{"true":..,"false":..}}` → `{"type":"noul","noul":P(yes)}`
    - `{"type":"choice","instructions":str,"criteria":{"opt":desc|null,...}}` (2-255 options) →
      `{"type":"choice","choice":"opt","probabilities":{"opt":p,...},"confidence":c}`
    - `{"type":"score","instructions":str,"criteria":["low",...,"high"]}` (2-10 ordered levels) →
      `{"type":"score","score":expected_index,"legend":{"0":"low",...},"probabilities":{"0":p,...},"confidence":c}`.
      Score probabilities are keyed by **level index as a string**, not by label.
  - Response: `{"model":"strands-decider-2B-qwen3.5-v1-2610","answers":{"<key>":Answer},"usage":{"input_tokens":n,
    "output_tokens":1},"latency_ms":x}`.
  - Errors: 422 for a malformed request or for a prompt longer than the window ("... exceeds the context window of
    4096 tokens"). The server **refuses an over-long prompt and never truncates it**. 503 when the engine is busy.
- **Context: 4,096 tokens** per (state + question + options) for the 2B v1. No tokenizer or token-count endpoint is
  exposed; `usage.input_tokens` in the response is the only count you get.
  Measured on issue text + Python source: 14,250 chars → 3,622 tokens, 15,250 → 3,899, 16,250 → 4,156 (refused) ≈
  **3.9 chars/token**. The 422 detail names the split: `prompt of 4156 tokens (4074 state + 82 question) exceeds the
  context window of 4096 tokens`.
- **Many questions in one request are nearly free.** The state is encoded once and each question adds only its own
  tokens (the prefix KV cache is shared). Measured below: 11 questions vs 1.
- Commands:
  ```
  docker build -f deploy/sagemaker/Dockerfile --build-arg DEVICE=cuda -t decider:cuda .   # from the decider repo
  docker run --gpus all -p 127.0.0.1:8800:8080 -v hf:/opt/hf -e HF_HUB_OFFLINE=0 \
    -e DECIDER_CHECKPOINT=StrandsAgents/strands-decider-2B-qwen3.5-v1-2610 -e DECIDER_DEVICE=cuda decider:cuda
  ```
  The image sets `HF_HUB_OFFLINE=1`, so the first run needs `HF_HUB_OFFLINE=0` (or pre-downloaded weights mounted as
  `DECIDER_CHECKPOINT`). The checkpoint pulls the base model `Qwen/Qwen3.5-2B-Base` (4.55 GB) plus the LoRA/head/
  tokenizer (~235 MB). Startup runs a warm-up, and `/health` fails until the warm-up has finished.
- Sizes: the image is **11 GB** uncompressed, and the same image serves CPU with `DECIDER_DEVICE=cpu`. A `DEVICE=cpu` build
  only drops flash-linear-attention and causal-conv1d (same pytorch CUDA base). A slimmer CPU image would need its own
  Dockerfile on CPU-only torch, like the Lambda one. Weights: **4.5 GB** in the HF cache volume. Memory: GPU ~4.2 GB VRAM
  during warm-up; CPU ~10 GB RAM (fp32).
- Startup: weight load + warm-up ≈ 1 min on GPU (torch inductor compile), **≈ 6.3 min on CPU**. The healthcheck
  `start_period` must cover it.
- Latency, state ≈ 3,770 tokens (`usage.input_tokens`), server `latency_ms`, median of 3-5 warm runs:

  | device | 1 question | 11 questions in one request (4,500 tokens) |
  |---|---|---|
  | RTX 4070 Laptop 8 GB, CUDA | 1.03 s | 1.11-1.25 s |
  | CPU, 20 logical cores (Docker VM, 15 GB RAM) | 32 s | 41 s |

  Short states (~200 tokens): 0.13-0.45 s on GPU. So one issue with all 11 questions costs about 1.2 s on GPU or 41 s
  on CPU. 100 issues per pass ≈ 2 min GPU / ≈ 70 min CPU: fine for a nightly job on either. Python clients: use
  `127.0.0.1`, not `localhost`. On Windows, urllib's `localhost` tried `::1` first and added ~2 s per request.
- Sanity test, "Complexity for a human developer", 3 made-up issues (README typo / pagination on one endpoint with tests
  / multi-tenant Postgres schemas with migration):

  | issue | `score`, labels `1`..`5`: E[index], P(1..5) | `choice`, same labels: P(1..5) | `choice`, descriptive labels* |
  |---|---|---|---|
  | easy | 1.45: .34 .24 .17 .13 .12 | .74 .10 .07 .05 .04 | .78 .13 .05 .02 .02 |
  | medium | 2.12: .13 .21 .26 .23 .18 | .10 .21 .36 .24 .08 | .17 .39 .31 .10 .04 |
  | hard | 2.42: .10 .15 .23 .27 .26 | .07 .15 .30 .31 .17 | .02 .05 .31 .42 .20 |

  \*`"1 trivial (minutes)"`, `"2 easy (an hour or two)"`, `"3 moderate (about a day)"`, `"4 hard (several days)"`,
  `"5 very hard (weeks)"`. The ordering is right in every variant, but `score` is very flat: its calibration temperature
  is 1.83 vs 0.86 for `choice`. **`choice` with descriptive option text is clearly sharper.** On the 4K-token
  real-code state, all 11 questions came back near-uniform (scores 0.33-0.40 confidence, nouls 0.29-0.47), so long
  code context dilutes the signal. Expect weak, low-confidence answers. Task 8 should keep the issue text at the start
  of the state and test whether less code helps.

#### CodeGraph 1.6.2

- Test repo: `fastapi/full-stack-fastapi-template` @ `77e550a` (252 files, Python + TSX). Index: 175 files, 2,076
  nodes, 4,642 edges, **`.codegraph/` 5.1 MB** (a single `codegraph.db` SQLite in WAL mode, plus a `.gitignore` of `*`).
  Times on Linux container fs: `init` 3.4-4.5 s, `context` 0.6-0.9 s, `impact` 0.55-0.75 s, `affected` 0.5 s,
  `sync` after a one-file edit 1.5-1.8 s, no-op `sync` 0.85-1.0 s. Larger repo `fastapi/fastapi` (3,279 files, 42 MB):
  `init` 23 s including the copy, 15,848 nodes, `.codegraph/` 35 MB, `context` 0.8 s. A Windows bind mount is 10x
  slower (`init` 55 s), so keep `/data/repos` on a Docker volume, not a host bind mount.
- **Offline: works.** `node:24-slim` + `npm i -g @colbymchenry/codegraph@1.6.2` (image 967 MB, of which 288 MB is
  codegraph, bundling its own node + `codegraph-linux-x64`). With `--network none`, `init -y`, `context`, `impact`,
  `affected`, `sync`, `status` all succeed with exit code 0. Nothing failed.
- **Telemetry is ON by default** and posts to `https://telemetry.getcodegraph.com/v1/events`: it queues to
  `~/.codegraph/telemetry-queue.jsonl` and flushes after `init`/`index`. Offline it fails silently. The server container
  does have network (for GitHub), so **set `CODEGRAPH_TELEMETRY=0`** (or `DO_NOT_TRACK=1`) in the Dockerfile/compose. The
  update check (`api.github.com/repos/.../releases/latest`) runs only in the MCP server and `codegraph upgrade`, never
  in the CLI commands we use.
- **Daemons: none from the CLI.** The detached daemon belongs to the MCP mode (`codegraph serve --mcp`) only;
  `CODEGRAPH_NO_DAEMON=1` forces direct mode there. After `init`/`sync`/queries in the container, `ps` showed nothing but
  the shell. `codegraph daemon` is an interactive picker (not for scripts). `init` doesn't touch git hooks or any file
  outside `.codegraph/`. Set `CODEGRAPH_NO_DAEMON=1` anyway as a belt-and-braces measure; nothing to stop.
- Commands and output shapes (fixtures in `server/tests/fixtures/codegraph/`; all paths are repo-relative, nothing to
  strip):
  - `codegraph init -y <dir>` (non-interactive). `codegraph sync -q <dir>` (quiet, exit 0).
  - `codegraph context "<text>" -p <dir> --format json --no-code -n 20` → `context.json`: keys `query`, `summary`,
    `entryPoints[]`, `nodes[]` (`id, kind, name, qualifiedName, filePath, language, startLine, endLine, signature?,
    isExported, isAsync, ...`), `edges[]` (`source, target, kind[contains|calls|references|...], line?`),
    `codeBlocks[]` (empty with `--no-code`), `relatedFiles[]`, `stats{nodeCount, edgeCount, fileCount, ...}`. `-n` is
    a cap: 20 asked, 11 returned. No match → same shape, all empty, exit 0 (`context_empty.json`). Multi-line issue
    text works as one argv element (via `execFile`/`subprocess` without a shell).
  - `codegraph impact <symbol> -p <dir> --json [-f <file>] [-d 2]` → `impact.json`: `symbol, depth, targets[],
    ambiguous, aggregation ("definition"|"union"), definitions[{definition, roots, nodeCount, edgeCount, affected[],
    edges[]}], nodeCount, edgeCount, affected[{id,name,kind,filePath,startLine}]`. An ambiguous name gives
    `ambiguous:true, aggregation:"union"` (`impact_ambiguous.json`). **Unknown symbol: exit 0 and plain text on
    stdout** (`ℹ Symbol "x" not found — did you mean: ...`, `impact_not_found.txt`). The parser must treat non-JSON
    stdout as "no result", not as an error. Use qualified names from `context` nodes, plus `-f filePath` to pin them.
  - `codegraph affected <files...> -p <dir> --json [--stdin] [-d 5] [-f <glob>]` → `affected.json`:
    `{changedFiles[], affectedTests[], totalDependentsTraversed}`. `-q` prints only paths (`affected_quiet.txt`).
    Unknown files → empty list, exit 0. Note `affectedTests` includes test helpers (`tests/utils/*.py`, `conftest.py`).
- Retrieval quality, issue title+body (body ≤ 6K chars), `-n 20`. The repo has no open issues (it uses Discussions),
  so these are real closed issues plus one written by hand:
  - #2486 "template ships CORS only, no rate limiting": `main.py`, `core/config.py`. Right (the middleware goes in
    `main.py`).
  - #2252 "rate limiting on registration and password recovery": only frontend password components. Misses
    `api/routes/login.py`/`users.py`.
  - #2387 "default SECRET_KEY enables JWT forgery; no auth rate limiting": theme/dialog components. Wrong (misses
    `core/config.py`, `core/security.py`).
  - #2504 "docker compose port conflict, document TDK": unrelated models/tests/UI files. Wrong, though there's no
    code to find (compose/docs).
  - hand-written "rate limit POST /login/access-token and /password-recovery in routes/login.py": `routes/login.py`,
    `main.py`. Right. Explicit paths and identifiers drive it.
  Verdict: `context` is keyword-driven and noisy on prose-heavy issues (it is biased towards TSX components whose
  names match words). Task 6's "explicitly named files/identifiers first" step and BM25 matter. Consider merging
  BM25 hits with CodeGraph hits instead of using BM25 only as a fallback.

#### Changes for later tasks

- **Task 6:** count tokens with chars/3.5 (measured 3.9), which leaves a safety margin. The decider's hard limit is 4,096 tokens
  for state + longest question + options, and over-long requests are refused (422), so budget the state at about
  3,600 tokens and retry once with a smaller budget on a 422 "context window" error. Run CodeGraph through argv
  (no shell), with `CODEGRAPH_TELEMETRY=0` and `CODEGRAPH_NO_DAEMON=1` in the env. Treat non-JSON stdout from `impact`
  as "not found". `context` returns `relatedFiles` directly. `affected --json` gives test coverage.
- **Task 7:** send **all 11 questions in one request** (`questions` map keyed by question key) instead of one call
  per question. The cost is ~1 call. `Decider.decide(state, questions) -> {key: {option: p}}`. Use `choice` with a
  short description per option for the ordered questions (tiers, hour and token buckets). It was sharper than
  `score` in the sanity test. `score` returns probabilities keyed by level index, so they'd have to be mapped back.
  Use `noul` for yes/no (`{"yes": p, "no": 1-p}`) and `choice` for `auto`/`manual`. Store the option descriptions in
  `questions.py`, since they feed `scorer_version`. Validate: every key
  answered, probabilities cover exactly the options, sum ≈ 1. `decider_model` comes from the response `model` (or
  `/health`). Treat 503 as retryable.
- **Task 10:** the decider is a separate compose service built from the decider repo's
  `deploy/sagemaker/Dockerfile` (pin a commit), listening on `--host 0.0.0.0 --port 8080`, with an `hf` volume for
  weights and a long healthcheck `start_period` (first start downloads ~4.8 GB; the warm-up follows). Keep it on the
  internal compose network only, since it has no auth. GPU via `deploy.resources.reservations.devices` (optional);
  CPU otherwise (see latency). API image: add `CODEGRAPH_TELEMETRY=0`, `CODEGRAPH_NO_DAEMON=1`; codegraph adds about
  290 MB. Put `/data/repos` on a named volume. Tell Task 5 not to run `git clean -x` (it would delete `.codegraph/`).

## Task 0b: retrieval and context benchmark (no production code; findings recorded below before Task 6)

Added after the spike: CodeGraph `context` found the right files for 2 of 5 prose issues, and the decider's 4,096-token
window fits only ~5 file summaries, so file selection decides the score quality. CodeGraph stays for impact /
callers / test-coverage features; this task picks the retriever.

- Data: ~100 SWE-bench Verified instances (issue text + gold patch files), repos checked out at `base_commit`.
- Retrievers, measured by Acc@1 / Acc@5 / Recall@10 at file level, plus run time:
  1. plain BM25 (baseline);
  2. code-aware BM25 in pure Python: identifier splitting (camelCase/snake_case), stemming, separate path and symbol
     fields, boosts for stack-trace frames, file paths, dotted modules and backticked symbols, test-file penalty
     (the technique of `soham504/gl-code-search`);
  3. the `gl` binary itself (reference only, to check the port; not a dependency);
  4. CodeGraph `context`;
  5. optional: decider rerank of retriever 2's top 30 (`choice`, path + one-line summary per option).
- Then, with the winner's top files: decider sharpness and ordering for three states (issue only; issue + named
  files; issue + top-5 file summaries with CodeGraph impact numbers), using SWE-bench Verified's difficulty labels
  as the reference ordering.
- Embeddings only if every lexical retriever stays below Acc@5 60 %.
- Output: findings table in "Benchmark findings" below, the chosen retriever and state layout, and the prototype
  code-aware BM25 kept in the scratchpad for Task 6 to start from.

### Benchmark findings

Run 2026-11-21/22, same machine as the spike. Scripts, data and per-instance outputs are in the session scratchpad
`bench/` folder (`scripts/`, `out/`). Nothing under `server/` changed.

**Data.**
- SWE-bench Verified: 105 instances, stratified by repo (sqrt-weighted, so Django has 24 and not 46) and by
  `difficulty`, with the rare buckets over-sampled (36 `<15 min`, 50 `15 min-1 h`, 16 `1-4 h`, 3 `>4 h`, 12 repos).
  Split into dev (30, the only set used for tuning) and test (75). The issue text is `problem_statement` only. Gold =
  non-test files in `patch`.
- urban-initiative-reviewer (private, TS + Python, ~520 source files): 33 squash merges `(#N)` from `origin/main`.
  Dropped: deps/CI/infra (3), no source files (2), and 23 with more than 25 non-test source files. The 25-file cap
  was applied to non-test source files rather than to all files, because a cap on all files left only 17. Those 17
  are reported separately. The issue text is the **commit subject only**. That is harsher than a real issue (median
  ~10 words, never names a path), and the gold sets are large (median 11 files), so Recall@10 is low by construction.
  Held-out only. Its repo state is the first parent, read from a bare clone in the scratchpad; the user's clone and
  its `.codegraph/` were not touched.

**Retrievers** (file level, best possible = 1.0). b-first = gl's weights. b-final = b-first plus the bare-identifier
signal (`ident=0.2`), chosen on dev. CodeGraph files are ranked by first appearance in `nodes`, then `relatedFiles`.

| retriever | SWE dev Acc@1 / @5 / R@10 | **SWE test** Acc@1 / @5 / R@10 | uir (33) Acc@1 / @5 / R@10 | uir ≤25 files (17) @1 / @5 |
|---|---|---|---|---|
| a. plain BM25 | .43 / .57 / .65 | .28 / .55 / .65 | .42 / .67 / .20 | .41 / .76 |
| **b. code-aware BM25, first** | .57 / .77 / .72 | **.52 / .77 / .84** | .52 / .73 / .31 | .59 / .82 |
| b. code-aware BM25, final | .60 / .80 / .72 | .51 / .76 / .88 | .52 / .73 / .31 | .59 / .82 |
| c. `gl` binary (reference) | .57 / .77 / .72 | .51 / .76 / .82 | .42 / .73 / .30 | .41 / .82 |
| d. CodeGraph `context` | .03 / .23 / .20 | .15 / .41 / .41 | .27 / .61 / .14 | .35 / .71 |
| d. CodeGraph, tests removed | .07 / .27 / .20 | .16 / .41 / .41 | .27 / .61 / .14 | |
| e. decider rerank of b top 30 (alone) | .33 / .50 / .55 | .28 / .41 / .52 | .39 / .64 / .20 | |
| e'. RRF(b, e) | .57 / .80 / .76 | .44 / .83 / .86 | .55 / .76 / .28 | |

- The Python port matches `gl` (gl published 49.2 / 76.0 on all 500 Verified; here b gets .52 / .77 on test). On the
  TS-heavy private repo it beats gl at Acc@1 (.52 vs .42). The likely reasons: `const X = (...) =>` symbols and
  `ast`-based Python methods.
- Tuning didn't generalise. Dev grid (w_path, w_sym, b_body, ident, backtick: 162 configs) was flat within one issue
  (±.03), and `ident=0.2` lost one net Acc@1 flip on test (+1 / -2). **Keep gl's weights (b-first) with `ident=0`.**
- Decider rerank: the gold file is in b's top 30 for 95 % of test issues, but the decider's choice over 30 paths is
  near-flat (mean max p = 0.17) and worse than BM25 on its own. RRF raises Acc@5 but lowers Acc@1. Not worth a call.
- Lexical methods clear the 60 % Acc@5 gate easily, so **no embeddings**.
- Time per issue (SWE, median 1,114 indexable files, max 2,796):
  - b: query 0.08 s (max 0.8 s). Index 2.9 s cold (max 13.6 s, sympy). Incremental re-index from the blob-sha cache
    takes 0.4 s on uir, where consecutive merges share 92 % of blobs.
  - a: 0.3 s index.
  - gl: 1.9 s, uncached.
  - CodeGraph: `init` median 15 s (max 199 s on sympy), `sync` after a checkout median 10 s, `context` 1.3 s. On
    sympy snapshots, `sync` hung for more than 4 min, so the runner needed `timeout` + re-`init`.

**State layouts** (step 3; retriever b-final top 5). Questions in one request: `human_tier` and `agent_tier` as
`choice` with descriptive options (`"1 trivial (minutes)"`…`"5 very hard (weeks)"`, and agent variants), plus `noul`
`spec_clear`, `multi_module` and `needs_tests`. ρ = Spearman of E[tier] vs SWE-bench `difficulty` (4 levels). AUC =
P(`multi_module`) separating multi-file from single-file gold patches. Uniform would be pmax 0.20 and noul sharpness
0.50. Layout (iii) needs a CodeGraph `impact`/`affected` pass per instance, so it ran on a 33-instance stratified
subset (sympy excluded for index time). The paired rows are that subset.

| layout | n | tokens | human pmax | agent pmax | noul sharp | ρ human | ρ agent | AUC multi |
|---|---|---|---|---|---|---|---|---|
| (i) issue only | 105 | 937 | .330 | .398 | .62 | +.37 | +.37 | .49 |
| (ii) + named files | 105 | 1,020 | .323 | .421 | .62 | +.38 | +.35 | .54 |
| (i) issue only, paired | 33 | 1,007 | .331 | .394 | .62 | +.40 | +.36 | .44 |
| (ii) + named files, paired | 33 | 1,094 | .325 | .416 | .61 | +.43 | +.37 | .44 |
| (iii) + top-5 summaries + impact, paired | 33 | 1,437 | .335 | .427 | .62 | +.42 | +.40 | .54 |
| uir (i) / (ii) / (iii, no impact) | 33 | 452 / 463 / 669 | .40 / .39 / .40 | .45 / .43 / .52 | .66 / .65 / .60 | n/a | n/a | .48 / .61 / .77 |

- The ordering is real but compressed. Mean E[human_tier] is 2.31 / 2.43 / 2.55 / 2.66 across the four difficulty
  buckets (issue only, n=105), monotone in every layout. ρ ≈ 0.37 at n=105 is significant (p < 0.001). The answers
  stay soft: pmax is about 0.33 on 5 options.
- Adding code context at ~1-1.5K tokens neither dilutes nor sharpens the tiers. All layout differences in ρ and pmax
  are within noise at n=33. The only consistent gain is `multi_module`, where top-5 summaries help (AUC .44 → .54
  SWE, .48 → .77 uir).
- `affected -d 5` saturates on big repos: Django files show ~1,200 covering test files, so it carries no signal.
  Callers and files spanned from `impact -d 2` vary usefully (2-53 callers).
- chars/3.5 under-counts code-heavy issues. One rerank state at an estimated 3,600 tokens was 4,250 tokens (422);
  a retry at 60 % of the state fixed it.

**Chosen: retriever b (code-aware BM25, gl weights, `ident=0`), no decider rerank. State layout: issue (capped
~1.5K tokens) → explicitly named files → top-5 file summaries (path, top symbols with signatures, `impact` callers /
files spanned), ~1-1.5K tokens in total, without filling the window.** Rationale: b is the most accurate retriever on
both datasets (Acc@5 .77 on SWE test, 3x CodeGraph `context` at Acc@1), and it runs in pure stdlib in under 0.1 s per
query with a blob-sha cache that makes nightly re-indexing nearly free. CodeGraph `context` is the weakest signal
here, so it shouldn't choose files. CodeGraph is still useful for impact numbers on files that BM25 picked. On the
layout, extra context costs ~500 tokens and ~0 latency, keeps the paired ρ at least as good as issue-only, and
clearly helps `multi_module`. Code beyond the top-5 summaries isn't needed. Expect the decider's tier signal to be
weak and coarse (ρ ≈ 0.4) and treat it as advisory until the stage-3 classifier exists.

Prototype: `C:\Users\akifk\AppData\Local\Temp\claude\C--Users-akifk-Documents-Projects-ticket-tracker\29ec51de-da74-4192-a4e2-c5a25d9bf10c\scratchpad\bench\retriever.py`
(stdlib only, ~500 lines: `AnalysisCache` keyed by blob sha with `save`/`load`, `Index.from_git(git_dir, rev,
cache)`, `locate(issue, k)`, `named_files(issue)`, `key_symbols(path, issue)` to choose `impact` targets, and
`summary(path)`). Its skip rules for vendored/minified/generated files (`jquery-3.5.1.js`, `*_generated.py`, `*_pb2.py`,
`.d.ts`, lockfiles) are in `SKIP_FILE`/`SKIP_DIR`.

**Changes for later tasks.**
- **Task 6:** invert the retrieval order. `BM25Retriever` (from `retriever.py`) is the primary file selector, not
  a fallback. `named_files()` comes first: 46 of 105 SWE issues name a gold file explicitly, and none of the
  commit-subject proxies do. CodeGraph is used only for `impact -d 2` on 1-2 `key_symbols()` per top-5 file (callers,
  files spanned) and drops `context`. Use `affected` with a shallow depth (`-d 1`), or record only direct test files,
  because `-d 5` saturates. Persist `AnalysisCache` per project (JSON next to the clone) and prune it to live blobs.
  Wrap every CodeGraph call in a timeout (sync/init can take minutes on sympy-sized repos). On timeout, score
  with BM25-only features, not an error. Keep the 422 retry, with the state shrunk to 60 %.
- **Task 7:** the descriptive `choice` options above work. Keep all questions in one request (~0.3 s on GPU at ~1K
  tokens). Tier distributions are compressed (E ≈ 2.3-2.7), so later stages should use the probabilities, not argmax.
- **Task 8:** per pass, BM25 re-index plus queries cost seconds per repo. The CodeGraph `sync` (median 10 s, up to
  minutes) dominates, so run it once per pass, before scoring, with a timeout. `ticket_scores.retriever` =
  `"bm25-code v1"` + weights hash.

## Task 1: settings and schema (done)

- `app/config.py`: `decider_url`, `decider_model`, `score_interval` (86400), `score_max_issues` (100),
  `score_max_repo_mb` (500), `score_data_dir` (`/data/repos`), `secret_key`, `codegraph_bin` (`codegraph`),
  `agent_token_buckets`. Read in `from_env()`.
- `app/schema.sql` (idempotent):
  - `projects`: `ADD COLUMN IF NOT EXISTS estimates_enabled boolean NOT NULL DEFAULT false`, `token_enc bytea`,
    `token_hint text`, `token_set_at timestamptz`, `scan_status jsonb` (last pass time, counts, error, skipped
    reason).
  - `tickets`: `issue_hash text` (hash of title/body/labels as last seen by the scorer).
  - New `ticket_scores`: `score_id serial`, `ticket_id`, `scored_at`, `scorer_version`, `decider_model`,
    `retriever`, `repo_commit`, `issue_hash`, `context jsonb` (files with blob shas, symbols), `answers jsonb`
    (`{question: {option: p}}`), `features jsonb`, `error text`. Index on `(ticket_id, scored_at)`.
- Tests: env parsing; schema applied twice is a no-op (DB).

## Task 2: token encryption (done)

- `app/secrets.py`: `encrypt(key, token)`, `decrypt(key, blob)`, `hint(token)` using Fernet. Add `cryptography`
  to `requirements.txt`.
- Tests: round trip, wrong key fails, hint never contains more than the prefix and last 4 characters.

## Task 3: GitHub provider additions (done)

- `GitHub.list_open_issues(repo, http, token=None)`: paginated `GET /repos/{repo}/issues?state=open`, skips
  entries with `pull_request`, returns number/title/body/labels/state; stops and reports on rate limit.
- `GitHub.check_token(repo, token, http)`: `GET /repos/{repo}` → readable or not, plus which of contents / issues /
  pull requests the token can read (from response permissions or probe calls; decide in the task).
- `lookup()` accepts an optional per-call token; `validator.py` passes the project's decrypted token.
- Tests: pagination, PR filtering, rate limit, token override reaches the request, permission report.

## Task 4: project settings page (done)

- `GET /projects/{id}/settings` and `POST` actions: enable/disable estimates, set/replace/remove token.
  Template `templates/project.html`; link from the dashboard's project filter.
- New dependency `editor`: 403 unless `dashboard_password` is set and basic auth passes; rejects a POST whose
  `Origin` (or `Referer`) is not this host (basic auth is sent automatically by browsers, so CSRF must be blocked).
- Token save: `check_token()` first; reject unreadable, store encrypted with hint and time, show missing
  permissions. Disabled with a message when `SECRET_KEY` is unset.
- Disable: clears `estimates_enabled` and deletes the clone (Task 5's `remove()`); scores remain.
- Non-GitHub projects: toggle not offered, POST rejected.
- Tests: read-only without a password, 401/403 cases, cross-origin rejected, token never in any response body,
  disable keeps scores, non-GitHub rejected.

## Task 5: repo mirror (done)

- `app/repos.py`: `sync(project, token) -> commit` (shallow clone or `fetch --depth 1` + reset into
  `<score_data_dir>/<project_id>`), `size_mb()`, `remove()`, `blob_shas(paths)` (`git ls-tree`).
- Token goes through `GIT_CONFIG_COUNT`/`GIT_CONFIG_KEY_0=http.extraHeader`/`GIT_CONFIG_VALUE_0` env vars, so it
  is not in argv or `.git/config`. Git output is scrubbed of the token before logging or saving.
- Tests (need `git`): clone and update from a local bare repo via `file://`, blob shas change when a file changes,
  `.git/config` has no token, size cap reported, remove deletes the folder.

## Task 6: context builder (done)

Superseded by "Benchmark findings" → Task 6. As built:

- `app/retriever.py`: the benchmark's code-aware BM25 (gl weights, no `ident` signal), `SKIP_FILE`/`SKIP_DIR`,
  `AnalysisCache` keyed by blob sha. `index_clone(repo_dir)` persists it as `<data_dir>/<project_id>.retriever.json`
  (beside the clone, so `git clean` can't drop it), pruned to live blobs; `repos.remove()` deletes it too.
  `RETRIEVER_VERSION` = `"bm25-code v1 "` + 8 hex of the weights hash.
- `app/context.py`: `build(issue, repo_dir, *, budget_tokens=3600, codegraph_bin, timeout, index=None) ->
  ContextPack(text, files [{path, blob}], symbols, features, retriever)`. Order: issue (title, labels, body capped
  at 1.5K tokens and at 60 % of the budget) → named files (≤5) → top-5 BM25 summaries not already named, each with
  `impact <bare name> -f <file> -d 2 --json` over its 2 `key_symbols()` (callers = affected nodes minus targets,
  files spanned = distinct affected files, unioned per file) → repo outline. Lines that don't fit end their section.
  `pack.shrink(0.6)` re-assembles without rerunning retrieval or CodeGraph. Pass one `index` per pass to `build`.
- CodeGraph: no `.codegraph/`, missing binary, timeout or non-zero exit → `features["codegraph"]="unavailable"`
  and no further calls in that build; non-JSON `impact` stdout = not found. `affected` is not used (saturates).
  `codegraph_sync(repo_dir, bin, timeout)` runs `init -y` or `sync -q`, and drops `.codegraph/` after a timeout or
  failure so the next pass re-inits.
- Features: `retrieval_scores` (top 5), `n_named_files`, `n_repo_files`, `codegraph`, `impact {path: {callers,
  files}}`, `callers_max/sum`, `files_spanned_max/sum` (None without impact data).
- Tests: `tests/test_retriever.py`, `tests/test_context.py` (git-dependent ones skip without git).

## Task 7: decider adapter and questions (done)

- `app/questions.py`: the question set from the PRD (key, prompt, options), and `scorer_version()`.
- `app/decider.py`: `Decider.decide(state, questions) -> Answers` (`{key: {option: p}}`, one request for all
  questions) over HTTP (shape from the spike),
  timeout, validation that probabilities cover exactly the options.
- Tests (MockTransport): request shape, probabilities parsed, malformed or partial responses raise, version
  changes when a question or the model changes.

## Task 8: scoring job (done)

As built (`app/scorer.py`, `tests/test_scorer.py`):

- A pass first prepares every opted-in GitHub project (decrypted token or global, `repos.sync`, size check →
  `scan_status.skipped`, `codegraph_sync` once with a 900 s timeout, `index_clone` once, `list_open_issues`, ticket
  upsert as `#N` with `validation_status='valid'`; existing rows only get title/url/state filled and
  `issue_hash` updated), then orders the due issues of all projects together and scores the first
  `score_max_issues` (the cap is per pass across projects).
- Due: no usage, and never successfully scored, `issue_hash` (title + body + sorted labels) changed, `scorer_version`
  changed, a context file's blob changed or vanished, or the last good score is 30+ days old. Error rows are ignored
  for all of these, so a ticket with only failed scores counts as never scored; it is tried once per pass, after
  never-attempted issues. Then the oldest good score.
- Model id for `scorer_version`: `DECIDER_MODEL` when set (also sent to the decider), else `/health`'s `model`; with
  neither the pass is skipped. The row's `decider_model` is the model named in the response.
- `ContextTooLong` retries once with `pack.shrink(0.6)`; any other per-issue exception becomes a score row with
  `error` (token scrubbed, 1,000 chars). Project failures go to `scan_status.last_error`. `scan_status` keys:
  `last_pass_at`, `issues_listed`, `due`, `scored`, `errors`, `last_error`, `skipped`.
- `main.py` starts `run_scorer` when `DECIDER_URL` is set and `SCORE_INTERVAL_SECONDS > 0`; the decider client has a
  600 s timeout.

Original plan:

- `app/scorer.py`: `score_due(pool, registry, decider, settings, http)` and `run_scorer(...)` loop (same shape as
  `run_validator`). Per opted-in project: decrypt token, `repos.sync`, size check, `codegraph sync`, list open
  issues, upsert ticket rows (`validation_status='valid'`, title/url/state from the listing), update
  `issue_hash`. Pick due issues per the PRD (skip any ticket with usage), never-scored first, capped. Score each:
  `context.build` → all questions → insert `ticket_scores`. Per-issue errors saved as a score row with `error`;
  per-project errors saved in `scan_status`.
- `main.py` lifespan starts it when `decider_url` is set and `score_interval > 0`.
- Tests (DB, fakes for decider/CodeGraph, local git repo): new issues get rows and scores; re-score triggers each
  fire and nothing else re-scores; tickets with usage skipped; cap and ordering; one failing issue does not stop
  the pass; disabled projects untouched.

## Task 9: baseline score query (done)

- `queries.baseline_score(conn, ticket_id)`: latest non-error score with `scored_at` < the ticket's first usage
  `recorded_at` (or latest score when there is no usage).
- Tests: before/after usage, error rows ignored.

## Task 10: deployment and docs (done)

As built: the API image copies only CodeGraph's per-platform bundle (it carries its own Node 24) from a pinned
`node:24.11.1-slim` stage, plus `git`; 799 MB. The decider service builds from the decider repo's git URL at
commit `c3c8457` (or `DECIDER_CONTEXT`), behind the `estimates` profile; GPU via `docker-compose.gpu.yml`.
`FORWARDED_ALLOW_IPS` defaults to localhost plus the Docker bridge ranges (CIDR, hence `uvicorn>=0.34`).
A pass that finds the decider still warming up used to wait a full `SCORE_INTERVAL_SECONDS`; the review fixes
below replace that with a `SCORE_RETRY_SECONDS` retry.

Original plan:

- `Dockerfile`: install `git`, Node and a pinned `@colbymchenry/codegraph`.
- `docker-compose.yml`: `repos` volume at `/data/repos`; `decider` service (per spike) or `DECIDER_URL` defaulting to
  `http://host.docker.internal:<port>` with `extra_hosts: host-gateway`; new env vars. Note the extra token
  permissions (Contents: read; Pull requests: read for stage 2).
- Behind the TLS reverse proxy, `editor`'s same-origin check compares the browser's `https://` Origin with
  `request.url`, which is only `https` if uvicorn trusts the proxy's `X-Forwarded-Proto`. Set
  `FORWARDED_ALLOW_IPS` (compose) to the proxy's address and document it, or every settings write gets a 403.
- README server section, `CLAUDE.md` server bullet, `gotchas.md` (token never in clone config, comments excluded
  from scoring context, baseline = last score before first usage).

## Order and dependencies

0 → 1 → 2 → 3 → 4 → 5 → 6 → 7 → 8 → 9 → 10. Tasks 5, 6 and 7 are independent after Task 1 and could run in
parallel; 8 needs all of them.

## Risks

- Spike gate: Strands Decider might only be usable as a Python library (would need a small wrapper service we own)
  or be too slow on CPU for ~13 calls per issue.
- CodeGraph might reach the network, leave daemons running in the container, or index large repos slowly.
- Basic auth makes the new POST endpoints CSRF-prone; the Origin check in Task 4 is what prevents it.
- Image size grows (Node, git, CodeGraph); the decider should stay a separate service so the API image stays small.
- New issue rows inflate `tickets`; dashboard queries join from `usage`, so unworked issues don't appear there,
  but any query that scans `tickets` directly must be checked.

## Review fixes (done)

Decider readiness check before any clone with a `SCORE_RETRY_SECONDS` retry (also on `DeciderUnavailable`
mid-pass); minimal env and process-group kill on timeout for git/CodeGraph (`app/proc.py`); disabled projects get no
more scores or status writes, and orphaned clones/caches are swept each pass; repo size from the GitHub API before
cloning (`.codegraph` excluded from the clone measurement); ticket upserts in `sync.ingest` order; streamed
`git cat-file`; score-insert failures isolated per issue; `scan_status` saved after each prepare step; dashboard
settings links for every GitHub project; token check without a held DB connection; non-root API image.

## Late scores and logging (done)

- Schema: `ticket_scores.late boolean NOT NULL DEFAULT false` (idempotent).
- Scorer: an open listed ticket with usage and no successful score is due once as `late`, ordered after untouched
  never-scored issues and before re-scores; its row has `late = true`; once it has a successful score it is never
  due again. Error handling as for other scores.
- `queries.baseline_score()` ignores late rows explicitly. `scan_status` counts late scores separately; the settings
  page shows the count.
- Logging: configure the `ticket_tracker` logger tree at `LOG_LEVEL` (default INFO) at app start, so the scorer's and
  validator's INFO lines reach the container log; per-project prepare outcome and per-pass summary at INFO.
