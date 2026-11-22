"""Repo mirror tests: a local bare repo stands in for GitHub via file://. Skipped without git."""
import base64
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app import repos

GIT = shutil.which("git")
TOKEN = "ghp_" + "S3cr3tT0k3nValue0123456789abcdefWXYZ"
B64 = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()


def git(cwd, *args):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}
    out = subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True)
    return out.stdout.strip()


def bare_and_work(root: Path, files: dict[str, str]) -> tuple[Path, Path]:
    """A bare repo `root/remote.git` and a work tree `root/work` with `files` committed and pushed to it. The work
       tree has no remote configured (pushes name the bare repo's path), so a copied pair works the same."""
    remote, work = root / "remote.git", root / "work"
    git(root, "init", "-q", "--bare", "-b", "main", str(remote))
    git(root, "init", "-q", "-b", "main", str(work))
    for path, text in files.items():
        (work / path).write_text(text, encoding="utf-8")
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "first")
    git(work, "push", "-q", str(remote), "HEAD:main")
    return remote, work


def copy_tree(src: Path, dest: Path) -> Path:
    """Copies a fixture built once per class (git calls cost about 0.1 s each on Windows)."""
    shutil.copytree(src, dest)
    return dest


@unittest.skipUnless(GIT, "git is not on PATH")
class ReposTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.template = Path(tempfile.mkdtemp())
        cls.addClassCleanup(repos.remove_tree, cls.template)
        bare_and_work(cls.template, {"a.py": "print('a')\n", "b.py": "print('b')\n"})

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(repos.remove_tree, self.tmp)
        self.remote = copy_tree(self.template / "remote.git", self.tmp / "remote.git")
        self.work = copy_tree(self.template / "work", self.tmp / "work")
        self.data = self.tmp / "data"
        self.url = self.remote.as_uri()

    def commit(self, msg):
        git(self.work, "add", "-A")
        git(self.work, "commit", "-q", "-m", msg)
        git(self.work, "push", "-q", str(self.remote), "HEAD:main")
        return git(self.work, "rev-parse", "HEAD")

    def test_clone_then_update(self):
        head = git(self.work, "rev-parse", "HEAD")
        self.assertEqual(repos.sync(7, self.url, None, self.data), head)
        clone = self.data / "7"
        self.assertTrue((clone / "a.py").exists())
        self.assertEqual(git(clone, "rev-parse", "--is-shallow-repository"), "true")

        (self.work / "a.py").write_text("print('changed')\n")
        new = self.commit("second")
        (clone / "b.py").write_text("local edit\n")  # local changes are discarded
        self.assertEqual(repos.sync(7, self.url, None, self.data), new)
        self.assertEqual((clone / "a.py").read_text(), "print('changed')\n")
        self.assertEqual((clone / "b.py").read_text(), "print('b')\n")

    def test_codegraph_index_survives_sync(self):
        repos.sync(1, self.url, None, self.data)
        index = self.data / "1" / ".codegraph"
        index.mkdir()
        (index / "codegraph.db").write_bytes(b"db")
        (self.work / "c.py").write_text("x = 1\n")
        self.commit("second")
        repos.sync(1, self.url, None, self.data)
        self.assertEqual((index / "codegraph.db").read_bytes(), b"db")

    def test_blob_shas(self):
        repos.sync(1, self.url, None, self.data)
        before = repos.blob_shas(1, self.data, ["a.py", "b.py", "missing.py"])
        self.assertEqual(set(before), {"a.py", "b.py"})
        self.assertRegex(before["a.py"], r"^[0-9a-f]{40}$")
        (self.work / "a.py").write_text("print('changed')\n")
        self.commit("second")
        repos.sync(1, self.url, None, self.data)
        after = repos.blob_shas(1, self.data, ["a.py", "b.py"])
        self.assertNotEqual(before["a.py"], after["a.py"])
        self.assertEqual(before["b.py"], after["b.py"])
        self.assertEqual(repos.blob_shas(1, self.data, []), {})

    def test_token_not_in_argv_or_config(self):
        calls = []
        real = repos.proc.run

        def spy(args, **kwargs):
            calls.append((list(args), kwargs.get("env") or {}))
            return real(args, **kwargs)

        with mock.patch.object(repos.proc, "run", side_effect=spy):
            repos.sync(1, self.url, TOKEN, self.data)
            repos.sync(1, self.url, TOKEN, self.data)
        self.assertTrue(calls)
        for args, env in calls:
            self.assertNotIn(TOKEN, " ".join(args))
            self.assertNotIn(B64, " ".join(args))
            self.assertEqual(env.get("GIT_TERMINAL_PROMPT"), "0")
        auth = [env for args, env in calls if env.get("GIT_CONFIG_KEY_0") == "http.extraHeader"]
        self.assertTrue(auth)
        self.assertEqual(auth[0]["GIT_CONFIG_COUNT"], "1")
        self.assertEqual(auth[0]["GIT_CONFIG_VALUE_0"], f"Authorization: Basic {B64}")
        config = (self.data / "1" / ".git" / "config").read_text()
        self.assertNotIn(TOKEN, config)
        self.assertNotIn(B64, config)

    def test_failure_is_scrubbed(self):
        failed = subprocess.CompletedProcess([], 128, stdout="", stderr=f"fatal: bad header {TOKEN} / {B64}")
        with mock.patch.object(repos.proc, "run", return_value=failed):
            with self.assertRaises(repos.RepoError) as ctx:
                repos.sync(1, self.url, TOKEN, self.data)
        self.assertNotIn(TOKEN, str(ctx.exception))
        self.assertNotIn(B64, str(ctx.exception))
        self.assertIn("fatal", str(ctx.exception))

    def test_bad_remote_raises(self):
        with self.assertRaises(repos.RepoError):
            repos.sync(1, (self.tmp / "nope.git").as_uri(), TOKEN, self.data)
        self.assertFalse((self.data / "1").exists())

    def test_size_and_remove(self):
        repos.sync(3, self.url, None, self.data)
        size = repos.size_mb(3, self.data)
        self.assertIsInstance(size, float)
        self.assertGreater(size, 0)
        (self.data / "3" / ".codegraph").mkdir()
        (self.data / "3" / ".codegraph" / "index.db").write_bytes(b"x" * (2 << 20))  # not part of the repo size
        (self.data / "3.retriever.json").write_bytes(b"x" * (2 << 20))
        self.assertEqual(repos.size_mb(3, self.data), size)
        repos.remove(3, self.data)
        self.assertFalse((self.data / "3").exists())
        repos.remove(3, self.data)  # idempotent
        self.assertEqual(repos.size_mb(3, self.data), 0.0)


if __name__ == "__main__":
    unittest.main()
