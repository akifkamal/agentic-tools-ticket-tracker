"""Child processes for git and CodeGraph: a minimal environment, and a timeout that kills the whole process tree.

Children never inherit the server's environment (SECRET_KEY, DATABASE_URL, API_KEYS, GITHUB_TOKEN, ...): they get
an allowlist plus their own variables. A timeout kills the child's whole process group (POSIX) or tree (Windows),
since a grandchild still holding the output pipe would otherwise keep the read hanging after the child is gone.
"""
from __future__ import annotations

import os
import signal
import subprocess

SAFE_ENV = {"PATH", "HOME", "LANG", "TMPDIR", "TEMP", "TMP",
            "SYSTEMROOT", "COMSPEC", "USERPROFILE"}  # the last three: Windows can't start processes without them
SAFE_PREFIXES = ("LC_",)
REAP_TIMEOUT = 5


def minimal_env(*prefixes: str, **extra: str) -> dict[str, str]:
    """The allowlisted variables, those starting with one of `prefixes` (e.g. "GIT_"), then `extra`."""
    allowed = SAFE_PREFIXES + prefixes
    env = {k: v for k, v in os.environ.items() if k.upper() in SAFE_ENV or k.upper().startswith(allowed)}
    env.update(extra)
    return env


def popen_kwargs() -> dict:
    """Puts the child in its own process group on POSIX, so `kill_tree` reaches its children too."""
    return {"start_new_session": True} if os.name == "posix" else {}


def kill_tree(proc: subprocess.Popen) -> None:
    """Kills the child and everything it started. Safe to call on a process that has already exited."""
    if os.name == "posix":
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
    elif proc.poll() is None:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    try:
        proc.kill()
    except OSError:
        pass


def run(argv: list[str], *, timeout: float, env: dict[str, str], cwd=None, input=None,
        text: bool = False) -> subprocess.CompletedProcess:
    """`subprocess.run(argv, capture_output=True, ...)` that kills the process tree on timeout (then re-raises
       TimeoutExpired). `text` decodes as UTF-8, replacing bad bytes."""
    codec = {"encoding": "utf-8", "errors": "replace"} if text else {}
    with subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, **codec, **popen_kwargs()) as proc:
        try:
            out, err = proc.communicate(input, timeout=timeout)
        except BaseException:  # TimeoutExpired, or the thread being interrupted
            kill_tree(proc)
            try:
                proc.communicate(timeout=REAP_TIMEOUT)  # reap; the pipes close once the tree is gone
            except subprocess.TimeoutExpired:
                pass
            raise
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)
