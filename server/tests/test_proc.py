"""Child process tests: the minimal environment git and CodeGraph get, and timeouts that kill the whole tree."""
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from app import context, repos

GIT = shutil.which("git")
SERVER_SECRETS = {"SECRET_KEY": "server-secret-key", "DATABASE_URL": "postgresql://u:pw@db/x",
                  "API_KEYS": "alice:k1", "GITHUB_TOKEN": "ghp_servertoken", "DASHBOARD_PASSWORD": "pw"}
# A child that starts a sleeping grandchild sharing its stdout, then sleeps itself: killing only the child leaves
# the pipe open until the grandchild exits.
SPAWNER = ("import subprocess, sys, time; "
           "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); time.sleep(30)")


class EnvSpy:
    """Records the env of every Popen while running the real thing."""

    def __init__(self):
        self.envs = []
        self.real = subprocess.Popen

    def __call__(self, *args, **kwargs):
        self.envs.append(kwargs.get("env"))
        return self.real(*args, **kwargs)


class MinimalEnvTest(unittest.TestCase):
    def assert_clean(self, envs):
        self.assertTrue(envs)
        for env in envs:
            self.assertIsNotNone(env, "a child inherited the whole server environment")
            for key in SERVER_SECRETS:
                self.assertNotIn(key, env)
            self.assertIn("PATH", env)

    def test_codegraph_gets_no_server_secrets(self):
        spy = EnvSpy()
        with mock.patch.dict(os.environ, {**SERVER_SECRETS, "CODEGRAPH_HOME": "/cg"}), \
                mock.patch("subprocess.Popen", spy), tempfile.TemporaryDirectory() as repo:
            context.codegraph_sync(repo, "no-such-codegraph-binary", 5)
        self.assert_clean(spy.envs)
        self.assertEqual(spy.envs[0]["CODEGRAPH_TELEMETRY"], "0")
        self.assertEqual(spy.envs[0]["CODEGRAPH_HOME"], "/cg")  # its own settings still pass through

    @unittest.skipUnless(GIT, "git is not on PATH")
    def test_git_gets_no_server_secrets(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(repos.remove_tree, tmp)
        subprocess.run(["git", "init", "-q", "--bare", str(tmp / "remote.git")], check=True)
        spy = EnvSpy()
        with mock.patch.dict(os.environ, {**SERVER_SECRETS, "GIT_TRACE": "0"}), mock.patch("subprocess.Popen", spy):
            with self.assertRaises(repos.RepoError):  # an empty remote has no HEAD to check out
                repos.sync(1, (tmp / "remote.git").as_uri(), "ghp_projecttoken", tmp / "data")
        self.assert_clean(spy.envs)
        self.assertEqual(spy.envs[0]["GIT_TRACE"], "0")
        self.assertEqual(spy.envs[0]["GIT_CONFIG_KEY_0"], "http.extraHeader")


class TimeoutTest(unittest.TestCase):
    def test_timeout_kills_grandchildren_holding_the_pipe(self):
        start = time.monotonic()
        out, status = context._run([sys.executable, "-c", SPAWNER], timeout=1)
        self.assertEqual((out, status), (None, "timeout"))
        self.assertLess(time.monotonic() - start, 15)  # not the grandchild's 30 s

    def test_run_returns_output_and_exit_code(self):
        from app import proc
        done = proc.run([sys.executable, "-c", "import sys; print('hi'); sys.exit(3)"], timeout=30,
                        env=proc.minimal_env(), text=True)
        self.assertEqual((done.returncode, done.stdout.strip()), (3, "hi"))


if __name__ == "__main__":
    unittest.main()
