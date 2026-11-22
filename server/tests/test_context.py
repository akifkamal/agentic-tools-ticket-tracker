"""Context builder tests: a temp git repo for retrieval, CodeGraph mocked through proc.run with the spike's
fixtures. Skipped without git."""
import dataclasses
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app import context, repos, retriever
from app.providers.base import Issue
from tests.test_retriever import make_repo

GIT = shutil.which("git")
FIXTURES = Path(__file__).parent / "fixtures" / "codegraph"
IMPACT = (FIXTURES / "impact.json").read_text(encoding="utf-8")
NOT_FOUND = (FIXTURES / "impact_not_found.txt").read_text(encoding="utf-8")


def impact_numbers(raw):
    data = json.loads(raw)
    key = lambda n: (n["filePath"], n["name"], n["startLine"])  # noqa: E731
    targets = {key(t) for t in data["targets"]}
    callers = {key(a) for a in data["affected"]} - targets
    files = {a["filePath"] for a in data["affected"]}
    return len(callers), len(files)


def completed(argv, stdout, code=0):
    return subprocess.CompletedProcess(argv, code, stdout=stdout, stderr="")


ISSUE = Issue(12, "Invoice total wrong after discount", "The invoice total is off when a discount is applied.\n"
              "compute_total should subtract apply_discount once.", ["bug", "billing"], "open")


@unittest.skipUnless(GIT, "git is not on PATH")
class ContextTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.repo = make_repo(cls.tmp / "repo")
        (cls.repo / ".codegraph").mkdir()
        cls.idx = retriever.index_clone(cls.repo)

    @classmethod
    def tearDownClass(cls):
        repos.remove_tree(cls.tmp)

    def build(self, issue=ISSUE, **kw):
        kw.setdefault("codegraph_bin", "cg")
        kw.setdefault("timeout", 7)
        return context.build(issue, self.repo, index=self.idx, **kw)

    @mock.patch("app.context.proc.run")
    def test_order_files_and_version(self, run):
        run.side_effect = lambda argv, **kw: completed(argv, IMPACT)
        pack = self.build()
        text = pack.text
        self.assertTrue(text.startswith("Issue #12: Invoice total wrong after discount"))
        self.assertIn("Labels: bug, billing", text)
        self.assertLess(text.index("compute_total should subtract"), text.index("app/billing/invoice.py:"))
        self.assertEqual(pack.retriever, retriever.RETRIEVER_VERSION)
        paths = [f["path"] for f in pack.files]
        self.assertEqual(paths[0], "app/billing/invoice.py")
        for f in pack.files:
            self.assertEqual(f["blob"], self.idx.blobs[f["path"]])
            self.assertIn(f["path"] + ":", text)
        self.assertIn("InvoiceCalculator.compute_total", pack.symbols)
        self.assertIn("Repo outline", text)

    @mock.patch("app.context.proc.run")
    def test_impact_parsed_into_features(self, run):
        run.side_effect = lambda argv, **kw: completed(argv, IMPACT)
        pack = self.build()
        callers, files = impact_numbers(IMPACT)
        f = pack.features
        self.assertEqual(f["codegraph"], "ok")
        self.assertEqual(f["impact"]["app/billing/invoice.py"], {"callers": callers, "files": files})
        self.assertEqual(f["callers_max"], callers)
        self.assertEqual(f["files_spanned_max"], files)
        self.assertEqual(f["callers_sum"], callers * len(f["impact"]))
        self.assertEqual(f["files_spanned_sum"], files * len(f["impact"]))
        self.assertEqual(f["n_repo_files"], len(self.idx.paths))
        self.assertEqual(f["n_named_files"], 0)
        self.assertTrue(1 <= len(f["retrieval_scores"]) <= 5)
        self.assertEqual(f["retrieval_scores"], sorted(f["retrieval_scores"], reverse=True))
        self.assertIn(f"{callers} callers in {files} files", pack.text)

        argv, kw = run.call_args_list[0].args[0], run.call_args_list[0].kwargs
        self.assertEqual(argv[:2], ["cg", "impact"])
        for flag in (["-p", str(self.repo)], ["-d", "2"], ["--json"], ["-f", "app/billing/invoice.py"]):
            self.assertTrue(any(argv[i:i + len(flag)] == flag for i in range(len(argv))), flag)
        self.assertEqual(kw["timeout"], 7)
        self.assertFalse(kw.get("shell", False))
        self.assertEqual(kw["env"]["CODEGRAPH_TELEMETRY"], "0")
        self.assertEqual(kw["env"]["CODEGRAPH_NO_DAEMON"], "1")

    @mock.patch("app.context.proc.run")
    def test_not_found_text_is_no_result(self, run):
        run.side_effect = lambda argv, **kw: completed(argv, NOT_FOUND)
        pack = self.build()
        self.assertEqual(pack.features["codegraph"], "ok")
        self.assertEqual(pack.features["impact"], {})
        self.assertIsNone(pack.features["callers_max"])
        self.assertIn("app/billing/invoice.py:", pack.text)

    @mock.patch("app.context.proc.run")
    def test_timeout_falls_back_to_bm25(self, run):
        run.side_effect = subprocess.TimeoutExpired("cg", 7)
        pack = self.build()
        self.assertEqual(pack.features["codegraph"], "unavailable")
        self.assertEqual(run.call_count, 1)  # gives up after the first failure
        self.assertEqual(pack.files[0]["path"], "app/billing/invoice.py")
        self.assertIsNone(pack.features["callers_max"])

    @mock.patch("app.context.proc.run")
    def test_missing_binary_and_error_exit_fall_back(self, run):
        run.side_effect = FileNotFoundError("cg")
        self.assertEqual(self.build().features["codegraph"], "unavailable")
        run.side_effect = lambda argv, **kw: completed(argv, "boom", code=2)
        self.assertEqual(self.build().features["codegraph"], "unavailable")

    def test_no_index_is_unavailable_without_running_codegraph(self):
        repo = make_repo(self.tmp / "plain", {"app/invoice.py": "def compute_total(items):\n    return 0\n"})
        idx = retriever.index_clone(repo)
        with mock.patch("app.context.proc.run") as run:
            pack = context.build(ISSUE, repo, index=idx, codegraph_bin="cg", timeout=5)
        run.assert_not_called()
        self.assertEqual(pack.features["codegraph"], "unavailable")
        self.assertEqual(pack.files[0]["path"], "app/invoice.py")

    def test_builds_its_own_index(self):
        repo = make_repo(self.tmp / "own", {"src/invoice.ts": "export function computeTotal() { return 0; }\n"})
        pack = context.build(ISSUE, repo, codegraph_bin="cg", timeout=5)
        self.assertEqual([f["path"] for f in pack.files], ["src/invoice.ts"])

    @mock.patch("app.context.proc.run")
    def test_named_files_come_first(self, run):
        run.side_effect = lambda argv, **kw: completed(argv, NOT_FOUND)
        issue = Issue(3, "Login never succeeds", "The check in app/users/auth.py compares the wrong hash.", [], "open")
        pack = self.build(issue)
        self.assertEqual(pack.features["n_named_files"], 1)
        self.assertEqual(pack.files[0]["path"], "app/users/auth.py")
        self.assertLess(pack.text.index("Files named in the issue"), pack.text.index("app/users/auth.py:"))

    @mock.patch("app.context.proc.run")
    def test_budget_respected_and_body_capped(self, run):
        run.side_effect = lambda argv, **kw: completed(argv, IMPACT)
        body = "The invoice discount total is wrong. " * 1000 + "TAIL-MARKER"
        issue = Issue(5, "Invoice discount", body, ["bug"], "open")
        pack = self.build(issue)
        self.assertLessEqual(context.estimate_tokens(pack.text), 3600)
        self.assertNotIn("TAIL-MARKER", pack.text)
        self.assertLessEqual(context.estimate_tokens(pack.text), context.ISSUE_BODY_TOKENS + 600)
        self.assertIn("app/billing/invoice.py:", pack.text)  # the cap leaves room for code
        for budget in (400, 120, 20):
            small = self.build(issue, budget_tokens=budget)
            self.assertLessEqual(context.estimate_tokens(small.text), budget)
            self.assertTrue(small.text.startswith("Issue #5"))

    @mock.patch("app.context.proc.run")
    def test_shrink_lowers_size(self, run):
        run.side_effect = lambda argv, **kw: completed(argv, IMPACT)
        pack = self.build(Issue(5, "Invoice discount", "The invoice discount total is wrong. " * 200, [], "open"))
        before, calls = context.estimate_tokens(pack.text), run.call_count
        small = pack.shrink(0.6)
        self.assertLessEqual(context.estimate_tokens(small.text), int(before * 0.6))
        self.assertTrue(small.text.startswith("Issue #5"))
        self.assertEqual(small.features, pack.features)
        self.assertEqual(run.call_count, calls)  # shrink doesn't rerun CodeGraph
        included = [f["path"] for f in small.files]
        self.assertTrue(all(p + ":" in small.text for p in included))

    def test_issue_comments_never_included(self):
        self.assertNotIn("comments", {f.name for f in dataclasses.fields(Issue)})
        issue = Issue(1, "x", "body", [], "open")
        issue.comments = ["SECRET FIX: change line 3"]  # even if someone attaches them
        with mock.patch("app.context.proc.run", side_effect=FileNotFoundError):
            pack = self.build(issue)
        self.assertNotIn("SECRET FIX", pack.text)


class CodegraphSyncTest(unittest.TestCase):
    def setUp(self):
        self.repo = Path(tempfile.mkdtemp())
        self.addCleanup(repos.remove_tree, self.repo)

    @mock.patch("app.context.proc.run")
    def test_init_then_sync(self, run):
        run.side_effect = lambda argv, **kw: completed(argv, "")
        self.assertTrue(context.codegraph_sync(self.repo, "cg", 30))
        argv, kw = run.call_args.args[0], run.call_args.kwargs
        self.assertEqual(argv, ["cg", "init", "-y", str(self.repo)])
        self.assertEqual(kw["timeout"], 30)
        self.assertEqual((kw["env"]["CODEGRAPH_TELEMETRY"], kw["env"]["CODEGRAPH_NO_DAEMON"]), ("0", "1"))
        (self.repo / ".codegraph").mkdir()
        self.assertTrue(context.codegraph_sync(self.repo, "cg", 30))
        self.assertEqual(run.call_args.args[0], ["cg", "sync", "-q", str(self.repo)])

    @mock.patch("app.context.proc.run")
    def test_failures_return_false(self, run):
        for effect in (FileNotFoundError("cg"), subprocess.TimeoutExpired("cg", 30),
                       lambda argv, **kw: completed(argv, "", code=1)):
            run.side_effect = effect
            self.assertFalse(context.codegraph_sync(self.repo, "cg", 30))

    @mock.patch("app.context.proc.run")
    def test_failed_sync_drops_index_for_a_fresh_init(self, run):
        (self.repo / ".codegraph").mkdir()
        run.side_effect = subprocess.TimeoutExpired("cg", 30)
        self.assertFalse(context.codegraph_sync(self.repo, "cg", 30))
        self.assertFalse((self.repo / ".codegraph").exists())


if __name__ == "__main__":
    unittest.main()
