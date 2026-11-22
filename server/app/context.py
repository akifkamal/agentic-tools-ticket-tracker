"""The decider's state for one issue: the issue, then the files it names, then the files code search ranks highest
(with CodeGraph impact numbers), then a repo outline, within a token budget.

Layout and limits come from the benchmark in docs/plan.md ("Benchmark findings"): BM25 (`retriever.py`) picks the
files and CodeGraph only adds `impact` numbers for them. CodeGraph is optional: when it is missing, fails or times
out, the context is built from BM25 alone and `features["codegraph"]` says "unavailable". Issue comments are never
included, since they leak the solution once work starts. The functions are synchronous and spawn processes; call
them with `asyncio.to_thread`.
"""
from __future__ import annotations

import json
import logging
import math
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from . import proc
from .providers.base import Issue
from .repos import INDEX_DIR, remove_tree
from .retriever import RETRIEVER_VERSION, Index, index_clone

log = logging.getLogger("ticket_tracker.context")

CHARS_PER_TOKEN = 3.5       # measured ~3.9 on the decider; the gap is the safety margin
ISSUE_BODY_TOKENS = 1500    # cap on the issue body
ISSUE_SHARE = 0.6           # the issue body never takes more than this share of a small budget
TOP_FILES = 5               # file summaries from code search
MAX_NAMED = 5
KEY_SYMBOLS = 2             # `impact` targets per top file
IMPACT_DEPTH = 2            # deeper traversals saturate on big repos
OUTLINE_DIRS = 12
TRUNCATED = " [...]"
CODEGRAPH_ENV = {"CODEGRAPH_TELEMETRY": "0", "CODEGRAPH_NO_DAEMON": "1"}


def estimate_tokens(text: str) -> int:
    return math.ceil(len(text) / CHARS_PER_TOKEN)


@dataclass
class _Line:
    path: str | None        # None for outline lines
    text: str
    symbols: list[str] = field(default_factory=list)


@dataclass
class _Parts:
    """Everything a budget can choose from, kept so `shrink` doesn't rerun retrieval or CodeGraph."""
    header: str
    body: str
    sections: list[tuple[str, list[_Line]]]
    blobs: dict[str, str]


@dataclass
class ContextPack:
    text: str
    files: list[dict]       # [{"path", "blob"}] of the files in `text`, so a code change can trigger a rescore
    symbols: list[str]      # key symbols of those files
    features: dict          # retrieval and impact numbers (classifier inputs)
    retriever: str
    parts: _Parts | None = field(default=None, repr=False, compare=False)

    def shrink(self, factor: float) -> "ContextPack":
        """The same context cut to `factor` of its current size (the retry after a decider 422)."""
        budget = max(1, int(estimate_tokens(self.text) * factor))
        return _assemble(self.parts, budget, self.features, self.retriever)


def _run(argv: list[str], timeout: float) -> tuple[str | None, str]:
    """(stdout, "ok") or (None, "missing" | "timeout" | "failed"). argv only, never a shell, and none of the
       server's environment beyond `proc.minimal_env`."""
    try:
        done = proc.run(argv, timeout=timeout, text=True, env=proc.minimal_env("CODEGRAPH_", **CODEGRAPH_ENV))
    except subprocess.TimeoutExpired:
        log.warning("codegraph %s timed out after %ss", argv[1], timeout)
        return None, "timeout"
    except OSError as exc:
        log.warning("codegraph could not run: %s", exc)
        return None, "missing"
    if done.returncode != 0:
        log.warning("codegraph %s failed (%s): %s", argv[1], done.returncode, (done.stderr or done.stdout)[:500])
        return None, "failed"
    return done.stdout, "ok"


def codegraph_sync(repo_dir: str | Path, codegraph_bin: str, timeout: float) -> bool:
    """Brings the clone's CodeGraph index up to date (`init` the first time, then `sync`); once per scoring pass.
       A failed or hung run drops the index, so the next pass starts from a fresh `init`."""
    repo_dir = Path(repo_dir)
    index = repo_dir / INDEX_DIR
    argv = ([codegraph_bin, "sync", "-q", str(repo_dir)] if index.is_dir()
            else [codegraph_bin, "init", "-y", str(repo_dir)])
    _out, status = _run(argv, timeout)
    if status in ("timeout", "failed"):
        remove_tree(index)
    return status == "ok"


def _node(n: dict) -> tuple:
    return n.get("filePath"), n.get("name"), n.get("startLine")  # top-level `affected` entries carry no id


def _parse_impact(stdout: str) -> tuple[set[tuple], set[str]] | None:
    """(callers, files spanned) from `impact --json`; None for its plain-text "not found" answer."""
    try:
        data = json.loads(stdout)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    targets = {_node(t) for t in data.get("targets") or [] if isinstance(t, dict)}
    affected = [a for a in data.get("affected") or [] if isinstance(a, dict)]
    return ({_node(a) for a in affected} - targets, {a["filePath"] for a in affected if a.get("filePath")})


class _CodeGraph:
    """`impact` lookups for one build; the first failure turns it off for the rest of the build."""

    def __init__(self, repo_dir: Path, codegraph_bin: str, timeout: float):
        self.repo_dir, self.bin, self.timeout = repo_dir, codegraph_bin, timeout
        self.available = (repo_dir / INDEX_DIR).is_dir()

    def impact(self, path: str, symbols: list[str]) -> dict | None:
        """{"callers", "files"} over the union of the symbols' impact sets; None when nothing was found."""
        callers: set[tuple] = set()
        files: set[str] = set()
        found = False
        for symbol in symbols:
            if not self.available:
                return None
            name = symbol.rsplit(".", 1)[-1]  # pinned to the file by -f, so the bare name is unambiguous enough
            argv = [self.bin, "impact", name, "-p", str(self.repo_dir), "--json", "-d", str(IMPACT_DEPTH), "-f", path]
            out, _status = _run(argv, self.timeout)
            if out is None:
                self.available = False
                return None
            result = _parse_impact(out)
            if result is not None:
                found = True
                callers |= result[0]
                files |= result[1]
        return {"callers": len(callers), "files": len(files)} if found else None


def _outline(paths: list[str]) -> list[_Line]:
    counts: dict[str, int] = {}
    for p in paths:
        top = p.split("/", 1)[0] + "/" if "/" in p else "(root)"
        counts[top] = counts.get(top, 0) + 1
    order = sorted(counts, key=lambda d: (-counts[d], d))[:OUTLINE_DIRS]
    return [_Line(None, f"{d} {counts[d]} files") for d in order]


def _file_line(index: Index, path: str, symbols: list[str], impact: dict | None) -> _Line:
    summary = index.summary(path)
    text = summary if summary != path else f"{path}: (no symbols found)"
    if impact:
        names = ", ".join(s.rsplit(".", 1)[-1] for s in symbols)
        text += f" [impact of {names}: {impact['callers']} callers in {impact['files']} files]"
    return _Line(path, text, symbols)


def _assemble(parts: _Parts, budget_tokens: int, features: dict, retriever: str) -> ContextPack:
    """Fills the budget in order; a line that doesn't fit ends its section."""
    limit = int(budget_tokens * CHARS_PER_TOKEN)  # estimate_tokens(text) <= budget_tokens <=> len(text) <= limit
    text = parts.header[:limit]
    cap = max(0, min(int(ISSUE_BODY_TOKENS * CHARS_PER_TOKEN), int(limit * ISSUE_SHARE) - len(text) - 2))
    body = parts.body
    if len(body) > cap:
        body = body[:cap - len(TRUNCATED)].rstrip() + TRUNCATED if cap > 2 * len(TRUNCATED) else ""
    if body:
        text += "\n\n" + body
    files: list[dict] = []
    symbols: list[str] = []
    for title, lines in parts.sections:
        started = False
        for line in lines:
            add = ("" if started else f"\n\n{title}") + "\n- " + line.text
            if len(text) + len(add) > limit:
                break
            text += add
            started = True
            if line.path:
                files.append({"path": line.path, "blob": parts.blobs.get(line.path)})
                symbols += [s for s in line.symbols if s not in symbols]
    return ContextPack(text, files, symbols, features, retriever, parts)


def build(issue: Issue, repo_dir: str | Path, *, budget_tokens: int = 3600, codegraph_bin: str = "codegraph",
          timeout: float = 60, index: Index | None = None) -> ContextPack:
    """The decider state for `issue` against the clone at `repo_dir`. Pass `index` (from `retriever.index_clone`)
       to reuse one index for every issue in a pass. Typical size is 1-1.5K tokens; `budget_tokens` is a hard cap.
       Raises retriever.RetrieverError when the clone can't be read; CodeGraph problems never raise."""
    repo_dir = Path(repo_dir)
    index = index if index is not None else index_clone(repo_dir)
    body = (issue.body or "").strip()
    query = f"{issue.title}\n{body}"

    named = index.named_files(query)
    top = index.locate(query, k=TOP_FILES)
    codegraph = _CodeGraph(repo_dir, codegraph_bin, timeout)
    impacts: dict[str, dict] = {}
    top_lines = []
    for r in top:
        symbols = index.key_symbols(r.path, query, n=KEY_SYMBOLS)
        impact = codegraph.impact(r.path, symbols) if symbols else None
        if impact:
            impacts[r.path] = impact
        top_lines.append(_file_line(index, r.path, symbols, impact))
    named_lines = [_file_line(index, p, index.key_symbols(p, query, n=KEY_SYMBOLS), impacts.get(p))
                   for p in named[:MAX_NAMED]]
    shown = {line.path for line in named_lines}
    top_lines = [line for line in top_lines if line.path not in shown]

    callers = [v["callers"] for v in impacts.values()]
    spanned = [v["files"] for v in impacts.values()]
    features = {
        "retrieval_scores": [round(r.score, 4) for r in top],
        "n_named_files": len(named),
        "n_repo_files": len(index.paths),
        "codegraph": "ok" if codegraph.available else "unavailable",
        "impact": impacts,
        "callers_max": max(callers) if callers else None,
        "callers_sum": sum(callers) if callers else None,
        "files_spanned_max": max(spanned) if spanned else None,
        "files_spanned_sum": sum(spanned) if spanned else None,
    }
    header = f"Issue #{issue.number}: {issue.title}"
    if issue.labels:
        header += "\nLabels: " + ", ".join(issue.labels)
    parts = _Parts(header, body, [
        ("Files named in the issue:", named_lines),
        ("Most relevant files (code search):", top_lines),
        ("Repo outline (top-level folders, source files):", _outline(index.paths)),
    ], index.blobs)
    return _assemble(parts, budget_tokens, features, RETRIEVER_VERSION)
