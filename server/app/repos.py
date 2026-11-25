"""Shallow mirror of an opted-in project's repo, one clone per project under <data_dir>/<project_id>.

The token is passed to git as an `http.extraHeader` through GIT_CONFIG_* environment variables, so it never
appears in argv, the remote URL or `.git/config`, and git's output is scrubbed of it before it is raised.
The functions are synchronous; call them from async code with `asyncio.to_thread`.
"""
from __future__ import annotations

import base64
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

from . import proc
from .retriever import cache_path

GIT_TIMEOUT = 600  # seconds per git command
INDEX_DIR = ".codegraph"  # CodeGraph's index lives inside the clone and must survive a sync
LS_TREE_CHUNK = 200


class RepoError(Exception):
    pass


def clone_dir(project_id: int, data_dir: str | Path) -> Path:
    return Path(data_dir) / str(project_id)


def _git(args: list[str], token: str | None, cwd: Path | None = None) -> str:
    env = proc.minimal_env("GIT_", GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")  # no server secrets
    secrets = []
    if token:
        b64 = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.extraHeader",
                   GIT_CONFIG_VALUE_0=f"Authorization: Basic {b64}")
        secrets = [token, b64]
    # No credential helper: a bad token must fail, not open a prompt or read stored credentials.
    argv = ["git", "-c", "credential.helper=", *args]
    cmd = next(a for a in args if not a.startswith("-"))
    try:
        done = proc.run(argv, cwd=cwd, env=env, text=True, timeout=GIT_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise RepoError(f"git {cmd} timed out after {GIT_TIMEOUT}s") from None
    except OSError as exc:
        raise RepoError(f"git {cmd} could not run: {exc}") from None
    if done.returncode != 0:
        msg = f"git {cmd} failed ({done.returncode}): {(done.stderr or done.stdout or '').strip()}"
        for secret in secrets:
            msg = msg.replace(secret, "***")
        raise RepoError(msg)
    return done.stdout


def sync(project_id: int, clone_url: str, token: str | None, data_dir: str | Path) -> str:
    """Clone or update the project's default branch (depth 1); returns the checked-out commit sha.
       Local changes are discarded, but untracked `.codegraph/` is kept."""
    dest = clone_dir(project_id, data_dir)
    if not (dest / ".git").is_dir():
        remove_tree(dest)  # a leftover from an interrupted clone
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            _git(["clone", "-q", "--depth", "1", "--single-branch", "--no-tags", clone_url, str(dest)], token)
        except RepoError:
            remove_tree(dest)
            raise
    else:
        _git(["fetch", "-q", "--depth", "1", "--no-tags", clone_url, "HEAD"], token, cwd=dest)
        _git(["reset", "-q", "--hard", "FETCH_HEAD"], None, cwd=dest)
        _git(["clean", "-q", "-fd", "-e", INDEX_DIR], None, cwd=dest)
    return _git(["rev-parse", "HEAD"], None, cwd=dest).strip()


def size_mb(project_id: int, data_dir: str | Path) -> float:
    """Disk size of the clone (including `.git`, not our own `.codegraph` index or the retriever cache beside it)
       in MB; 0.0 when absent."""
    root = clone_dir(project_id, data_dir)
    total = 0
    for dirpath, dirs, files in os.walk(root):
        if Path(dirpath) == root and INDEX_DIR in dirs:
            dirs.remove(INDEX_DIR)
        for name in files:
            try:
                total += os.lstat(os.path.join(dirpath, name)).st_size
            except OSError:
                pass
    return total / (1024 * 1024)


def remove(project_id: int, data_dir: str | Path) -> None:
    """Delete the clone, its CodeGraph index and its retriever cache; a no-op when they are already gone. A
       `project_id` that isn't a positive int is refused (ValueError): `Path(data_dir) / "/"` is the root."""
    if not isinstance(project_id, int) or isinstance(project_id, bool) or project_id < 1:
        raise ValueError(f"not a project id: {project_id!r}")
    dest = clone_dir(project_id, data_dir)
    remove_tree(dest)
    cache_path(dest).unlink(missing_ok=True)


def remove_tree(path: str | Path) -> None:
    """rmtree that also clears read-only files (git's pack files on Windows); missing paths are fine."""
    def retry(func, target, _exc):
        os.chmod(target, stat.S_IWRITE)
        func(target)

    if not os.path.lexists(path):
        return
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=retry)
    else:
        shutil.rmtree(path, onerror=retry)


def blob_shas(project_id: int, data_dir: str | Path, paths: list[str]) -> dict[str, str]:
    """{path: blob sha} at HEAD for repo-relative `paths`; paths not in HEAD (or not files) are left out."""
    shas: dict[str, str] = {}
    cwd = clone_dir(project_id, data_dir)
    for i in range(0, len(paths), LS_TREE_CHUNK):  # chunked to stay under Windows' command-line limit
        out = _git(["--literal-pathspecs", "ls-tree", "-z", "HEAD", "--", *paths[i:i + LS_TREE_CHUNK]], None, cwd=cwd)
        for entry in out.split("\0"):
            if not entry:
                continue
            meta, _, path = entry.partition("\t")
            _mode, kind, sha = meta.split()
            if kind == "blob":
                shas[path] = sha
    return shas
