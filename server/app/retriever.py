"""Code-aware BM25 file retriever: ranks a git tree's source files by how likely an issue needs changes in them.

The technique follows soham504/gl-code-search (MIT): identifiers are split (camelCase / snake_case) and lightly
stemmed, BM25 runs over separate path, symbol and body fields, and explicit mentions in the issue (stack-trace
frames, file paths, dotted modules, backticked symbols) add boosts. Test files are penalised. It won the retrieval
benchmark in docs/plan.md ("Benchmark findings") with gl's own weights.

Per-file analysis depends only on the blob content, so `AnalysisCache` keys it by git blob sha and a new commit
only analyses the blobs that changed. `index_clone()` keeps that cache as JSON next to the clone.
Standard library only; the functions are synchronous (call them with `asyncio.to_thread`).
"""
from __future__ import annotations

import ast
import dataclasses
import hashlib
import json
import math
import os
import re
import subprocess
import threading
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

from . import proc

GIT_TIMEOUT = 300  # seconds per git command
MAX_FILE_BYTES = 1 << 20
CACHE_SUFFIX = ".retriever.json"  # <data_dir>/<project_id>.retriever.json, beside the clone

SOURCE_EXT = {
    ".py", ".pyi", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".java", ".go", ".rs", ".rb", ".php", ".c", ".h",
    ".cc", ".cpp", ".hpp", ".kt", ".scala", ".cs", ".swift",
}
SKIP_DIR = re.compile(r"(^|/)(node_modules|vendor|third_party|site-packages|dist|build|target|__pycache__|"
                      r"\.[^/]+)/")
# Minified, generated and vendored copies ("jquery-3.5.1.js", "ask_generated.py", "foo_pb2.py") and lockfiles.
SKIP_FILE = re.compile(r"\.(min\.js|d\.ts|pb\.go|generated\.\w+)$|(^|/)(package-lock|yarn|pnpm-lock)\.|"
                       r"[-.]v?\d+\.\d+(\.\d+)?\.js$|(^|/|_)generated\.py$|_pb2(_grpc)?\.py$")
TEST_RE = re.compile(r"(^|/)(tests?|testing|__tests__|spec|specs|testdata|fixtures?|e2e)/|(^|/)test_[^/]*$|"
                     r"_test\.[a-z]+$|_spec\.rb$|\.(test|spec)\.[a-z]+$|Tests?\.(java|cs|kt|scala)$|"
                     r"(^|/)conftest\.py$")


class RetrieverError(Exception):
    pass


def indexable(path: str) -> bool:
    return os.path.splitext(path)[1] in SOURCE_EXT and not SKIP_DIR.search(path) and not SKIP_FILE.search(path)


def is_test(path: str) -> bool:
    return bool(TEST_RE.search(path))


# Analyzer

STOP = set("""a an and are as at be but by for if in into is it no not of on or such that the their then there these
they this to was will with i we you my our can should would when what which how do does using use get set has have
had been also so any all some one more just like only than other its it's from""".split())
NOISE = set("self def return import from none true false class elif else pass cls arg args kwarg kwargs py lambda "
            "const let var function null undefined this new".split())
WORD_RE = re.compile(r"[A-Za-z0-9_]+")
CAMEL_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|[0-9]+")


def stem(w: str) -> str:
    """Light suffix stripping (plural, -ing, -ed, -ly): enough to join 'fields'/'field', 'saving'/'save'."""
    n = len(w)
    if n <= 3:
        return w
    if w.endswith("ies") and n > 4:
        return w[:-3] + "y"
    if w.endswith("sses"):
        return w[:-2]
    if w.endswith("ing") and n > 5:
        w = w[:-3]
    elif w.endswith("ed") and n > 4:
        w = w[:-2]
    elif w.endswith("ly") and n > 5:
        return w[:-2]
    elif w.endswith("es") and n > 4 and w[-3] in "sxz":
        return w[:-2]
    elif w.endswith("s") and not w.endswith(("ss", "us", "is")):
        return w[:-1]
    else:
        return w
    if len(w) > 3 and w[-1] == w[-2] and w[-1] not in "aeiouls":  # "mapped" -> "map"
        w = w[:-1]
    return w


def split_ident(word: str) -> list[str]:
    parts = []
    for piece in word.split("_"):
        if piece:
            parts.extend(CAMEL_RE.findall(piece) or [piece])
    return parts


def analyze(text: str) -> list[str]:
    """Terms of `text`: each compound identifier's whole lowercased form plus its stemmed camel/snake parts."""
    out = []
    for word in WORD_RE.findall(text):
        lw = word.strip("_").lower()
        if not lw:
            continue
        parts = split_ident(word)
        if len(parts) > 1 and lw not in NOISE:
            out.append(lw)
        for p in parts:
            p = p.lower()
            if len(p) >= 2 and p not in STOP and p not in NOISE:
                out.append(stem(p))
    return out


def term_freqs(terms: list[str]) -> dict[str, int]:
    tf: dict[str, int] = {}
    for t in terms:
        tf[t] = tf.get(t, 0) + 1
    return tf


# Symbols

DEF_RE = re.compile(
    r"^[ \t]*(?:(?:export|default|pub(?:\([a-z]+\))?|public|private|protected|static|final|abstract|async|override|"
    r"internal|open|sealed|data|unsafe|const)[ \t]+)*"
    r"(def|class|function|func|fn|struct|interface|enum|trait|impl|module|type|object)[ \t]+"
    r"(?:\([^)]*\)[ \t]*)?\*?([A-Za-z_$][A-Za-z0-9_$]*)([^\n{:]*)", re.M)
ARROW_RE = re.compile(r"^[ \t]*(?:export[ \t]+)?(?:const|let)[ \t]+([A-Za-z_$][A-Za-z0-9_$]*)[ \t]*(?::[^=\n]+)?="
                      r"[ \t]*(?:async[ \t]*)?(\([^)\n]*\)|[A-Za-z_$][A-Za-z0-9_$]*)[ \t]*(?::[^=\n]+)?=>", re.M)


@dataclass
class Symbol:
    name: str       # qualified within the file for Python ("Class.method"), bare elsewhere
    kind: str
    line: int
    sig: str = ""   # short signature, e.g. "(self, value, connection)"


def _py_symbols(src: str) -> list[Symbol]:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        tree = ast.parse(src)
    out = []

    def args_of(fn) -> str:
        a = fn.args
        names = [x.arg for x in a.posonlyargs + a.args]
        if a.vararg:
            names.append("*" + a.vararg.arg)
        names += [x.arg for x in a.kwonlyargs]
        if a.kwarg:
            names.append("**" + a.kwarg.arg)
        return "(" + ", ".join(names) + ")"

    def walk(nodes, prefix: str, depth: int) -> None:
        for n in nodes:
            if isinstance(n, ast.ClassDef):
                bases = [ast.unparse(b) for b in n.bases][:3]
                out.append(Symbol(prefix + n.name, "class", n.lineno, "(" + ", ".join(bases) + ")" if bases else ""))
                if depth < 2:
                    walk(n.body, prefix + n.name + ".", depth + 1)
            elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                out.append(Symbol(prefix + n.name, "def", n.lineno, args_of(n)))
            elif isinstance(n, (ast.If, ast.Try)) and depth == 0:  # `if TYPE_CHECKING:` / try-import blocks
                walk(n.body, prefix, depth)

    walk(tree.body, "", 0)
    return out


def parse_symbols(path: str, src: str) -> list[Symbol]:
    """Definitions in a file: Python through `ast` (regex when it doesn't parse), other languages by regex."""
    if path.endswith((".py", ".pyi")):
        try:
            return _py_symbols(src)
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            pass
    out = []
    for m in DEF_RE.finditer(src):
        sig = m.group(3).strip()
        sig = sig[:sig.index(")") + 1] if sig.startswith("(") and ")" in sig else ""
        out.append(Symbol(m.group(2), m.group(1), src.count("\n", 0, m.start()) + 1, sig))
    for m in ARROW_RE.finditer(src):
        out.append(Symbol(m.group(1), "const", src.count("\n", 0, m.start()) + 1, m.group(2)))
    out.sort(key=lambda s: s.line)
    return out


# Per-blob analysis and its cache


@dataclass
class Analysis:
    symbols: list[Symbol]
    sym_tf: dict[str, int]    # term -> tf over symbol names
    body_tf: dict[str, int]   # term -> tf over the file content
    body_len: int
    sym_len: int


def analyze_file(path: str, text: str) -> Analysis:
    syms = parse_symbols(path, text)
    sym_terms = analyze(" ".join(s.name.replace(".", " ") for s in syms))
    body_terms = analyze(text)
    return Analysis(syms, term_freqs(sym_terms), term_freqs(body_terms), len(body_terms), len(sym_terms))


class AnalysisCache:
    """blob sha -> Analysis. Path-independent, so it carries across commits and renames."""

    def __init__(self):
        self.entries: dict[str, Analysis] = {}
        self.hits = self.misses = 0

    def get(self, blob: str) -> Analysis | None:
        a = self.entries.get(blob)
        if a is None:
            self.misses += 1
        else:
            self.hits += 1
        return a

    def put(self, blob: str, a: Analysis) -> None:
        self.entries[blob] = a

    def prune(self, live_blobs: set[str]) -> int:
        """Drops entries for blobs no longer in the tree; returns how many were dropped."""
        before = len(self.entries)
        self.entries = {b: a for b, a in self.entries.items() if b in live_blobs}
        return before - len(self.entries)

    def save(self, path: str | Path) -> None:
        data = {b: [[[s.name, s.kind, s.line, s.sig] for s in a.symbols], a.sym_tf, a.body_tf, a.body_len, a.sym_len]
                for b, a in self.entries.items()}
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, separators=(",", ":"))
        os.replace(tmp, path)

    @classmethod
    def load(cls, path: str | Path) -> "AnalysisCache":
        """The saved cache, or an empty one when the file is missing or unreadable (it is only a cache)."""
        c = cls()
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            for b, (syms, stf, btf, bl, sl) in data.items():
                c.entries[b] = Analysis([Symbol(*s) for s in syms], stf, btf, bl, sl)
        except (OSError, ValueError, TypeError):
            c.entries = {}
        return c


# Reading a tree from git


def _git(git_dir: str | Path, args: list[str]) -> bytes:
    try:
        done = proc.run(["git", "--git-dir", str(git_dir), *args], timeout=GIT_TIMEOUT, env=proc.minimal_env("GIT_"))
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RetrieverError(f"git {args[0]} could not run: {exc}") from None
    if done.returncode != 0:
        raise RetrieverError(f"git {args[0]} failed ({done.returncode}): {done.stderr.decode(errors='replace')}")
    return done.stdout


def git_tree(git_dir: str | Path, rev: str) -> list[tuple[str, str]]:
    """[(path, blob sha)] of the indexable files at `rev` (no symlinks, nothing over MAX_FILE_BYTES)."""
    out = _git(git_dir, ["ls-tree", "-r", "-l", "-z", rev]).decode("utf-8", "replace")
    files = []
    for rec in out.split("\0"):
        if not rec:
            continue
        meta, path = rec.split("\t", 1)
        mode, kind, sha, size = meta.split()
        if kind == "blob" and mode != "120000" and size != "-" and int(size) <= MAX_FILE_BYTES and indexable(path):
            files.append((path, sha))
    return files


def iter_blobs(git_dir: str | Path, shas: list[str]) -> Iterator[tuple[str, str]]:
    """(sha, text) per blob, streamed from one `git cat-file --batch` process: one object is read at a time
       (header, then exactly its size in bytes), so a big tree is never buffered whole. Missing objects are skipped."""
    if not shas:
        return
    try:
        child = subprocess.Popen(["git", "--git-dir", str(git_dir), "cat-file", "--batch"], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=proc.minimal_env("GIT_"),
                                 **proc.popen_kwargs())
    except OSError as exc:
        raise RetrieverError(f"git cat-file could not run: {exc}") from None

    def feed():  # a thread, so a full stdout pipe can't block the writes (or the reads)
        try:
            child.stdin.write(("\n".join(shas) + "\n").encode())
            child.stdin.close()
        except OSError:  # git died; the reader reports it
            pass

    writer = threading.Thread(target=feed, daemon=True)
    watchdog = threading.Timer(GIT_TIMEOUT, proc.kill_tree, [child])
    writer.start()
    watchdog.start()
    try:
        for _ in shas:
            hdr = child.stdout.readline().split()
            if not hdr:
                raise RetrieverError("git cat-file " + ("timed out" if not watchdog.is_alive() else "ended early"))
            if len(hdr) < 3 or hdr[1] == b"missing":
                continue
            size = int(hdr[2])
            data = child.stdout.read(size + 1)  # the object and its trailing newline
            if len(data) < size + 1:
                raise RetrieverError("git cat-file ended early")
            yield hdr[0].decode(), data[:size].decode("utf-8", "replace")
    finally:
        watchdog.cancel()
        proc.kill_tree(child)  # a no-op once git has exited; ends it when the reader stops early
        child.stdout.close()
        child.wait()
        writer.join()


def git_blobs(git_dir: str | Path, shas: list[str]) -> dict[str, str]:
    """{sha: text} for the given blobs (see `iter_blobs`)."""
    return dict(iter_blobs(git_dir, shas))


# Index and ranking


@dataclass(frozen=True)
class Weights:
    """gl's field weights and boosts (the benchmark kept them: tuning didn't generalise). BM25 text scores are
       normalised to the best hit (1.0) before the boosts are added."""
    k1: float = 1.2
    w_path: float = 2.0
    w_sym: float = 2.0
    w_body: float = 1.0
    b_path: float = 0.3
    b_sym: float = 0.5
    b_body: float = 0.75
    trace: float = 0.5           # stack-trace frame, + up to the same again for the deepest frame
    path: float = 0.6            # file path mentioned in the issue
    module: float = 0.5          # dotted module (django.db.models.fields) that resolves to the file
    package: float = 0.2         # dotted module that resolves to a package __init__
    backtick: float = 0.4        # `Symbol` defined in <= max_defs files, split across them
    max_defs: int = 8
    test_factor: float = 0.3


WEIGHTS = Weights()
RETRIEVER_VERSION = "bm25-code v1 " + hashlib.sha256(
    json.dumps(dataclasses.asdict(WEIGHTS), sort_keys=True).encode()).hexdigest()[:8]


@dataclass
class Result:
    path: str
    score: float
    reasons: list[str] = field(default_factory=list)


TRACE_RE = re.compile(r'File "([^"]+\.py)", line (\d+)|(?:at |\()([A-Za-z0-9_./@-]+\.(?:js|ts|tsx|jsx|go|rs|rb|php|'
                      r'java|kt|scala|cs|c|cc|cpp)):(\d+)')
DOTTED_RE = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+\b")
PATH_RE = re.compile(r"[A-Za-z0-9_./-]+\.(?:pyi?|jsx?|tsx?|mjs|go|rs|rb|php|java|kt|scala|cs|c|cc|cpp|h|hpp)\b")
TICK_RE = re.compile(r"`([A-Za-z_][A-Za-z0-9_.]*)(?:\(\))?`")


class Index:
    def __init__(self, files: list[tuple[str, Analysis]], weights: Weights = WEIGHTS):
        self.w = weights
        self.paths = [p for p, _ in files]
        self.an = [a for _, a in files]
        self.by_path = {p: i for i, p in enumerate(self.paths)}
        self.blobs: dict[str, str] = {}  # path -> blob sha, filled by from_git
        self.path_tf: list[dict[str, int]] = []
        self.path_len: list[int] = []
        self.defs: dict[str, list[int]] = {}  # lowercased last name segment -> indexes of the files defining it
        for i, (p, a) in enumerate(files):
            terms = analyze(os.path.splitext(p)[0])
            self.path_tf.append(term_freqs(terms))
            self.path_len.append(len(terms))
            for s in a.symbols:
                lst = self.defs.setdefault(s.name.rsplit(".", 1)[-1].lower(), [])
                if not lst or lst[-1] != i:
                    lst.append(i)
        n = max(1, len(files))
        self.avg_path = sum(self.path_len) / n or 1
        self.avg_sym = sum(a.sym_len for a in self.an) / n or 1
        self.avg_body = sum(a.body_len for a in self.an) / n or 1

    @classmethod
    def from_git(cls, git_dir: str | Path, rev: str = "HEAD", cache: AnalysisCache | None = None) -> "Index":
        """Index of the tree at `rev`; only blobs missing from `cache` are read and analysed."""
        tree = git_tree(git_dir, rev)
        cache = cache if cache is not None else AnalysisCache()
        missing = sorted({sha for _, sha in tree if cache.get(sha) is None})
        first_path: dict[str, str] = {}
        for path, sha in tree:
            first_path.setdefault(sha, path)
        for sha, text in iter_blobs(git_dir, missing):  # analysed as they arrive, so no text is kept
            cache.put(sha, analyze_file(first_path[sha], text))
        files = []
        for path, sha in tree:
            a = cache.entries.get(sha)
            if a is None:  # git had no such object
                a = analyze_file(path, "")
                cache.put(sha, a)
            files.append((path, a))
        idx = cls(files)
        idx.blobs = dict(tree)
        return idx

    @classmethod
    def from_texts(cls, items: list[tuple[str, str]]) -> "Index":
        """Index of [(path, text)] without git; skip rules still apply."""
        return cls([(p, analyze_file(p, t)) for p, t in items if indexable(p)])

    def bm25(self, text: str) -> list[float]:
        """BM25F score per file over the path, symbol and body fields."""
        w, n = self.w, len(self.paths)
        scores = [0.0] * n
        for t in dict.fromkeys(analyze(text)):
            hits = []
            for i in range(n):
                tp, ts, tb = self.path_tf[i].get(t, 0), self.an[i].sym_tf.get(t, 0), self.an[i].body_tf.get(t, 0)
                if tp or ts or tb:
                    hits.append((i, tp, ts, tb))
            if not hits:
                continue
            idf = math.log(1 + (n - len(hits) + 0.5) / (len(hits) + 0.5))
            for i, tp, ts, tb in hits:
                a = self.an[i]
                tf = 0.0
                if tp:
                    tf += w.w_path * tp / (1 - w.b_path + w.b_path * self.path_len[i] / self.avg_path)
                if ts:
                    tf += w.w_sym * ts / (1 - w.b_sym + w.b_sym * a.sym_len / self.avg_sym)
                if tb:
                    tf += w.w_body * tb / (1 - w.b_body + w.b_body * a.body_len / self.avg_body)
                scores[i] += idf * tf / (w.k1 + tf)
        return scores

    def path_suffix(self, p: str) -> list[int]:
        """The indexed file whose path ends with `p` (stack traces carry absolute paths), never a bare filename."""
        p = p.replace("\\", "/")
        if p.startswith("./"):
            p = p[2:]
        while True:
            if p in self.by_path:
                return [self.by_path[p]]
            if "/" not in p:
                return []
            p = p.split("/", 1)[1]
            if "/" not in p:
                return []

    def signals(self, issue: str) -> list[tuple[int, float, str]]:
        """[(file index, boost, reason)] from explicit mentions in the issue text."""
        w, out = self.w, []
        frames = TRACE_RE.findall(issue)
        for n, (p1, l1, p2, l2) in enumerate(frames):
            for i in self.path_suffix(p1 or p2):
                out.append((i, w.trace * (1 + (n + 1) / len(frames)), "stack trace line " + (l1 or l2)))
        for p in dict.fromkeys(PATH_RE.findall(issue)):
            out += [(i, w.path, "path mentioned: " + p) for i in self.path_suffix(p)]
        for d in dict.fromkeys(DOTTED_RE.findall(issue)):
            parts = d.split(".")
            for n in range(len(parts), 1, -1):
                cand = "/".join(parts[:n])
                hit = self.path_suffix(cand + ".py")
                if hit:
                    out += [(i, w.module, "module mentioned: " + d) for i in hit]
                    break
                hit = self.path_suffix(cand + "/__init__.py")
                if hit:
                    out += [(i, w.package, "package mentioned: " + d) for i in hit]
                    break
        seen = set()
        for name in TICK_RE.findall(issue):
            last = name.rsplit(".", 1)[-1]
            k = last.lower()
            if k in seen or len(k) < 3:
                continue
            seen.add(k)
            defs = self.defs.get(k, [])
            if 0 < len(defs) <= w.max_defs:
                out += [(i, w.backtick / len(defs), "defines " + last) for i in defs]
        return out

    def named_files(self, issue: str) -> list[str]:
        """Files the issue names explicitly: a path, module or stack frame, or the only definer of a backticked
           symbol."""
        seen: dict[str, str] = {}
        for i, s, why in self.signals(issue):
            if not why.startswith("defines") or s >= self.w.backtick:
                seen.setdefault(self.paths[i], why)
        return list(seen)

    def locate(self, issue: str, k: int = 10) -> list[Result]:
        """The `k` files most likely to need changes, best first."""
        text = self.bm25(issue)
        top = max(text) if text and max(text) > 0 else 1.0
        scores: dict[int, float] = {}
        reasons: dict[int, list[str]] = {}
        for i, s in enumerate(text):
            if s > 0:
                scores[i] = s / top
                reasons[i] = ["text match"]
        for i, s, why in self.signals(issue):
            scores[i] = scores.get(i, 0.0) + s
            r = reasons.setdefault(i, [])
            if len(r) < 4:
                r.append(why)
        for i in scores:
            if is_test(self.paths[i]):
                scores[i] *= self.w.test_factor
        order = sorted(scores, key=lambda i: (-scores[i], self.paths[i]))[:k]
        return [Result(self.paths[i], scores[i], reasons[i]) for i in order]

    def key_symbols(self, path: str, issue: str, n: int = 2) -> list[str]:
        """The file's symbols whose name terms overlap the issue most (CodeGraph `impact` targets); ties go to the
           earlier definition."""
        i = self.by_path.get(path)
        if i is None:
            return []
        q, lowered = set(analyze(issue)), issue.lower()
        scored = []
        for s in self.an[i].symbols:
            last = s.name.rsplit(".", 1)[-1]
            if last.startswith("__"):
                continue
            hit = len(set(analyze(s.name.replace(".", " "))) & q) + (2 if last.lower() in lowered else 0)
            if hit:
                scored.append((-hit, s.line, s.name))
        scored.sort()
        return [name for _, _, name in scored[:n]]

    def summary(self, path: str, max_symbols: int = 8, max_chars: int = 300) -> str:
        """'path: class A(Base); A.save(self, x); helper(y)': the file's top-level and class-level symbols."""
        i = self.by_path.get(path)
        if i is None:
            return path
        syms = [s for s in self.an[i].symbols
                if s.name.count(".") <= 1 and not s.name.rsplit(".", 1)[-1].startswith("__")]
        parts = [("class " + s.name) if s.kind == "class" else s.name + s.sig for s in syms[:max_symbols]]
        line = path + ": " + "; ".join(parts) if parts else path
        if len(syms) > max_symbols:
            line += f"; (+{len(syms) - max_symbols} more)"
        return line[:max_chars]


def cache_path(repo_dir: str | Path) -> Path:
    """Where `index_clone` keeps the analysis cache: beside the clone, so `git clean` in the clone can't drop it."""
    repo_dir = Path(repo_dir).resolve()  # "." or ".." has no usable name of its own
    return repo_dir.with_name(repo_dir.name + CACHE_SUFFIX)


def index_clone(repo_dir: str | Path) -> Index:
    """Index of a clone's HEAD, reusing and updating its persisted analysis cache (pruned to the live blobs)."""
    path = cache_path(repo_dir)
    cache = AnalysisCache.load(path)
    idx = Index.from_git(Path(repo_dir) / ".git", "HEAD", cache)
    if cache.prune(set(idx.blobs.values())) or cache.misses or not path.exists():
        cache.save(path)
    return idx
