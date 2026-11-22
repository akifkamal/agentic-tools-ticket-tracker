"""Code-aware BM25 retriever tests. The git-backed ones build a small temp repo and are skipped without git."""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from app import repos, retriever
from app.retriever import AnalysisCache, Index

GIT = shutil.which("git")

FILES = {
    "app/billing/invoice.py": (
        "class InvoiceCalculator:\n"
        "    def compute_total(self, items):\n"
        "        return sum(i.price for i in items) - self.apply_discount(items)\n\n"
        "    def apply_discount(self, items, rate=0.1):\n"
        "        # discount applied to the invoice total\n"
        "        return rate * sum(i.price for i in items)\n"),
    "app/users/auth.py": (
        "def login(user, password):\n"
        "    return hash_password(password) == user.password_hash\n\n"
        "def hash_password(password):\n"
        "    return password[::-1]\n"),
    "app/users/models.py": "class User:\n    def __init__(self, name, email):\n        self.name = name\n",
    "web/src/components/LoginForm.tsx": (
        "export const LoginForm = (props: Props) => {\n"
        "  return <form onSubmit={props.onSubmit} />;\n"
        "};\n\n"
        "export function validateEmail(value: string): boolean {\n"
        "  return /@/.test(value);\n"
        "}\n"),
    "web/src/api/client.ts": "export async function fetchInvoices(page: number) {\n  return fetch('/invoices');\n}\n",
    "tests/test_invoice.py": (
        "from app.billing.invoice import InvoiceCalculator\n\n"
        "def test_invoice_discount_total():\n"
        "    assert InvoiceCalculator().compute_total([]) == 0  # invoice discount total\n"),
    # skipped: minified, vendored, generated, lockfile
    "web/static/app.min.js": "function invoiceDiscountTotal(){return invoice.discount.total}",
    "web/vendor/jquery-3.5.1.js": "function invoice_discount_total() { return 1; }",
    "app/billing/invoice_pb2.py": "INVOICE_DISCOUNT_TOTAL = 1\n",
    "package-lock.json": '{"invoice": "discount total"}',
}


def git(cwd, *args):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout


def make_repo(root: Path, files=FILES) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    git(root, "init", "-q", "-b", "main")
    for path, text in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text, encoding="utf-8")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "init")
    return root


class AnalyzerTest(unittest.TestCase):
    def test_identifiers_split_and_stemmed(self):
        terms = retriever.analyze("computeTotal apply_discount fields")
        self.assertIn("computetotal", terms)
        self.assertIn("compute", terms)
        self.assertIn("total", terms)
        self.assertIn("discount", terms)
        self.assertIn("field", terms)

    def test_skip_rules(self):
        for path in ("package-lock.json", "yarn.lock", "web/static/app.min.js", "web/vendor/jquery-3.5.1.js",
                     "lib/jquery-3.5.1.js", "app/invoice_pb2.py", "types/index.d.ts", "node_modules/x/index.js",
                     "pkg/ask_generated.py", ".github/scripts/x.py", "logo.png"):
            self.assertFalse(retriever.indexable(path), path)
        for path in ("app/billing/invoice.py", "web/src/components/LoginForm.tsx", "src/main.go"):
            self.assertTrue(retriever.indexable(path), path)

    def test_version_names_retriever_and_weights(self):
        self.assertRegex(retriever.RETRIEVER_VERSION, r"^bm25-code v1 [0-9a-f]{8}$")


class InMemoryIndexTest(unittest.TestCase):
    def setUp(self):
        self.idx = Index.from_texts(list(FILES.items()))

    def test_skipped_files_not_indexed(self):
        self.assertNotIn("web/static/app.min.js", self.idx.paths)
        self.assertNotIn("web/vendor/jquery-3.5.1.js", self.idx.paths)
        self.assertNotIn("app/billing/invoice_pb2.py", self.idx.paths)
        self.assertNotIn("package-lock.json", self.idx.paths)

    def test_prose_issue_ranks_relevant_file_first(self):
        hits = self.idx.locate("Invoice total is wrong when a discount is applied to an invoice", k=5)
        self.assertEqual(hits[0].path, "app/billing/invoice.py")
        # the test file matches the words too, but is penalised below the source
        paths = [h.path for h in hits]
        if "tests/test_invoice.py" in paths:
            self.assertGreater(paths.index("tests/test_invoice.py"), 0)

    def test_named_path_ranks_first_and_is_named(self):
        issue = "Login breaks.\n\nSee app/users/auth.py, the check never matches."
        self.assertEqual(self.idx.locate(issue)[0].path, "app/users/auth.py")
        self.assertEqual(self.idx.named_files(issue), ["app/users/auth.py"])

    def test_backticked_symbol_ranks_definer_first(self):
        issue = "`validateEmail` rejects addresses with a plus sign"
        self.assertEqual(self.idx.locate(issue)[0].path, "web/src/components/LoginForm.tsx")
        self.assertEqual(self.idx.named_files(issue), ["web/src/components/LoginForm.tsx"])

    def test_key_symbols_and_summary(self):
        issue = "apply_discount ignores the rate"
        self.assertEqual(self.idx.key_symbols("app/billing/invoice.py", issue, n=1),
                         ["InvoiceCalculator.apply_discount"])
        self.assertEqual(self.idx.key_symbols("missing.py", issue), [])
        summary = self.idx.summary("app/billing/invoice.py")
        self.assertTrue(summary.startswith("app/billing/invoice.py: class InvoiceCalculator"))
        self.assertIn("InvoiceCalculator.apply_discount(self, items, rate)", summary)
        self.assertIn("LoginForm(props: Props)", self.idx.summary("web/src/components/LoginForm.tsx"))


@unittest.skipUnless(GIT, "git is not on PATH")
class GitIndexTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.template = Path(tempfile.mkdtemp())
        cls.addClassCleanup(repos.remove_tree, cls.template)
        make_repo(cls.template / "repo")

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(repos.remove_tree, self.tmp)
        self.repo = self.tmp / "repo"
        shutil.copytree(self.template / "repo", self.repo)  # built once: git calls are slow on Windows

    def commit(self):
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "change")

    def test_from_git_indexes_and_records_blobs(self):
        idx = Index.from_git(self.repo / ".git", "HEAD")
        self.assertIn("app/billing/invoice.py", idx.paths)
        self.assertNotIn("web/static/app.min.js", idx.paths)
        self.assertEqual(set(idx.blobs), set(idx.paths))
        sha = git(self.repo, "rev-parse", "HEAD:app/billing/invoice.py").strip()
        self.assertEqual(idx.blobs["app/billing/invoice.py"], sha)
        self.assertEqual(idx.locate("discount on the invoice total")[0].path, "app/billing/invoice.py")

    def test_cache_reuses_unchanged_blobs_and_prunes_removed(self):
        cache = AnalysisCache()
        first = Index.from_git(self.repo / ".git", "HEAD", cache)
        n = len(first.paths)
        self.assertEqual((cache.hits, cache.misses), (0, n))

        (self.repo / "app/users/auth.py").write_text("def login(user):\n    return True\n")
        (self.repo / "app/users/models.py").unlink()
        self.commit()
        cache.hits = cache.misses = 0
        second = Index.from_git(self.repo / ".git", "HEAD", cache)
        self.assertEqual(cache.misses, 1)  # only the edited file is analysed again
        self.assertEqual(cache.hits, n - 2)
        cache.prune(set(second.blobs.values()))
        self.assertEqual(set(cache.entries), set(second.blobs.values()))
        self.assertNotIn(first.blobs["app/users/models.py"], cache.entries)
        self.assertNotIn(first.blobs["app/users/auth.py"], cache.entries)

    def test_cache_save_load_roundtrip(self):
        cache = AnalysisCache()
        idx = Index.from_git(self.repo / ".git", "HEAD", cache)
        path = self.tmp / "cache.json"
        cache.save(path)
        loaded = AnalysisCache.load(path)
        self.assertEqual(set(loaded.entries), set(cache.entries))
        blob = idx.blobs["app/billing/invoice.py"]
        self.assertEqual(loaded.entries[blob].symbols, cache.entries[blob].symbols)
        self.assertEqual(AnalysisCache.load(self.tmp / "missing.json").entries, {})
        (self.tmp / "bad.json").write_text("{not json")
        self.assertEqual(AnalysisCache.load(self.tmp / "bad.json").entries, {})

    def test_index_clone_persists_pruned_cache_next_to_clone(self):
        idx = retriever.index_clone(self.repo)
        path = retriever.cache_path(self.repo)
        self.assertEqual(path.parent, self.repo.parent)
        self.assertEqual(retriever.cache_path(self.repo / "app" / ".."), path)
        self.assertEqual(set(AnalysisCache.load(path).entries), set(idx.blobs.values()))
        old = idx.blobs["app/users/models.py"]
        (self.repo / "app/users/models.py").unlink()
        self.commit()
        idx2 = retriever.index_clone(self.repo)
        self.assertNotIn(old, AnalysisCache.load(path).entries)
        self.assertNotIn("app/users/models.py", idx2.paths)

    def test_many_blobs_are_streamed_with_identical_results(self):
        files = {f"pkg/mod_{i:03}.py": f"def handler_{i}(request):\n    return {i}\n" for i in range(400)}
        big = "".join(f"def big_{i}():\n    return '{'x' * 60}'\n" for i in range(4000))  # ~330 KB, > a pipe buffer
        files.update({f"pkg/big_{i}.py": big + f"# {i}\n" for i in range(3)})
        files["pkg/dup.py"] = files["pkg/mod_000.py"]  # same blob under two paths
        repo = make_repo(self.tmp / "many", files)
        tree = retriever.git_tree(repo / ".git", "HEAD")
        shas = sorted({sha for _, sha in tree})
        stream = retriever.iter_blobs(repo / ".git", shas + ["0" * 40])  # a missing object is skipped
        self.assertFalse(isinstance(stream, (dict, list)))  # a lazy stream, not one buffer
        texts = dict(stream)
        self.assertEqual(texts, {sha: files[path] for path, sha in tree})
        self.assertEqual(retriever.git_blobs(repo / ".git", shas), texts)
        idx = Index.from_git(repo / ".git", "HEAD")
        self.assertEqual(len(idx.paths), len(files))
        for path in ("pkg/mod_007.py", "pkg/big_2.py", "pkg/dup.py"):
            self.assertEqual(idx.an[idx.by_path[path]], retriever.analyze_file(path, files[path]))

    def test_repos_remove_deletes_cache(self):
        data = self.tmp / "data"
        clone = repos.clone_dir(3, data)
        make_repo(clone, {"a.py": "def a():\n    pass\n"})
        retriever.index_clone(clone)
        self.assertTrue(retriever.cache_path(clone).exists())
        repos.remove(3, data)
        self.assertFalse(retriever.cache_path(clone).exists())


if __name__ == "__main__":
    unittest.main()
