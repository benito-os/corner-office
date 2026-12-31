"""A small git driver for the box's sync cycle (Plan 5 §5, R8): the store dir and the project clones.

Every call runs ``git_cmd`` in the work tree with a timeout; a failure is a ``GitError`` whose first
argument is git's first stderr line. Nothing here retries on its own except ``push``'s one rebase.
"""
from __future__ import annotations

import contextlib
import subprocess
import time
from collections.abc import Callable, Iterable, Sequence
from typing import ContextManager
from pathlib import Path

PUSH_EVERY = 600.0   # seconds between push attempts of one repo


class GitError(RuntimeError):
    """A git call failed; ``args[0]`` is the first line git wrote on stderr (or a short reason)."""


def _first_line(*texts: str) -> str:
    for text in texts:
        for line in (text or "").splitlines():
            if line.strip():
                return line.strip()
    return ""


class GitRepo:
    """One git work tree at ``path``. ``name`` (the directory name) labels its errors."""

    def __init__(self, path: Path, *, git_cmd: Sequence[str] = ("git",), push_every: float = PUSH_EVERY,
                 clock: Callable[[], float] = time.monotonic, timeout: float = 120.0,
                 lock: ContextManager | None = None):
        self.path = Path(path)
        self.name = self.path.name
        self.git_cmd = tuple(git_cmd)
        self.push_every = push_every
        self.clock = clock
        self.timeout = timeout
        self._last_push: float | None = None
        # Held around the local steps that rewrite the working tree (merge --ff-only, rebase, rebase
        # --abort): serve passes the desk lock, under which answers write queue files. Network steps
        # (fetch, push) run outside it.
        self.lock = lock if lock is not None else contextlib.nullcontext()

    # -- plumbing ---------------------------------------------------------
    def _run(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        try:
            done = subprocess.run([*self.git_cmd, *args], cwd=self.path, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", timeout=self.timeout,
                                  stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            raise GitError(f"git {args[0]} timed out after {self.timeout:g} s") from None
        except OSError as e:
            raise GitError(f"git {args[0]}: {e}") from None
        if check and done.returncode != 0:
            raise GitError(_first_line(done.stderr, done.stdout) or f"git {args[0]} exited {done.returncode}")
        return done

    # -- queries ----------------------------------------------------------
    def is_repo(self) -> bool:
        """``path`` is the top of a work tree (it has ``.git``); a directory inside some other repo is not."""
        return (self.path / ".git").exists()

    def dirty(self, *paths: str) -> list[str]:
        """``status --porcelain`` lines (for ``paths`` only when given)."""
        args = ["status", "--porcelain"] + (["--", *paths] if paths else [])
        return [line for line in self._run(*args).stdout.splitlines() if line.strip()]

    def has_remote(self) -> bool:
        return bool(self._run("remote").stdout.strip())

    def current_branch(self) -> str:
        """The checked-out branch's short name; "" when detached or unreadable."""
        try:
            done = self._run("symbolic-ref", "--short", "-q", "HEAD", check=False)
        except GitError:
            return ""
        return done.stdout.strip() if done.returncode == 0 else ""

    def ahead(self) -> bool:
        """HEAD has commits its upstream lacks. No upstream (or no commit yet) is False."""
        done = self._run("rev-list", "--count", "@{u}..HEAD", check=False)
        if done.returncode != 0:
            return False
        try:
            return int(done.stdout.strip() or "0") > 0
        except ValueError:
            return False

    def push_due(self) -> bool:
        return self._last_push is None or self.clock() - self._last_push >= self.push_every

    def added_lines(self, path: str | Path, marker: str) -> list[str]:
        """The lines ``git diff -U0`` shows as added to ``path`` that contain ``marker``."""
        out = self._run("diff", "-U0", "--", str(path)).stdout
        return [line[1:] for line in out.splitlines()
                if line.startswith("+") and not line.startswith("+++") and marker in line]

    # -- writes -----------------------------------------------------------
    def _commit(self, message: str, body: str, paths: Sequence[str] = ()) -> bool:
        args = ["commit", "-q", "-m", message] + (["-m", body] if body else [])
        if paths:
            args += ["--", *paths]
        done = self._run(*args, check=False)
        if done.returncode == 0:
            return True
        staged = self._run("diff", "--cached", "--quiet", *(["--", *paths] if paths else []), check=False)
        if staged.returncode == 0:
            return False   # nothing staged: nothing to commit
        raise GitError(_first_line(done.stderr, done.stdout) or f"git commit exited {done.returncode}")

    def commit_all(self, message: str, body: str = "") -> bool:
        """``add -A`` then ``commit -q -m message [-m body]``; False when nothing was staged."""
        self._run("add", "-A")
        return self._commit(message, body)

    def commit_paths(self, paths: Iterable[str | Path], message: str, body: str = "") -> bool:
        """Stage and commit only ``paths``; False when none of them changed."""
        names = [str(p) for p in paths]
        self._run("add", "--", *names)
        return self._commit(message, body, names)

    def _fetch(self) -> None:
        """``fetch`` (network, outside the lock)."""
        self._run("fetch", "--quiet")

    def push(self) -> None:
        """Push to the upstream. The attempt counts for ``push_due`` even when it fails. A push rejected as
        non-fast-forward fetches (outside the lock), then rebases on ``@{u}`` once under the lock: a
        conflict aborts the rebase (still under it) and raises ``GitError("<name> diverged")``, else the
        push runs again."""
        self._last_push = self.clock()
        done = self._run("push", check=False)
        if done.returncode == 0:
            return
        if not _rejected(done.stderr):
            raise GitError(_first_line(done.stderr, done.stdout) or f"git push exited {done.returncode}")
        self._fetch()
        with self.lock:
            rebase = self._run("rebase", "@{u}", check=False)
            if rebase.returncode != 0:
                self._run("rebase", "--abort", check=False)
                raise GitError(f"{self.name} diverged")
        self._run("push")

    def pull_ff(self) -> None:
        """``fetch`` (outside the lock), then ``merge --ff-only @{u}`` under it; skipped while the clone is
        ahead (its push rebases instead). A merge that cannot fast-forward raises
        ``GitError("<name> diverged")``."""
        if self.ahead():
            return
        self._fetch()
        with self.lock:
            done = self._run("merge", "--ff-only", "@{u}", check=False)
        if done.returncode == 0:
            return
        text = f"{done.stderr}\n{done.stdout}".lower()
        if "fast-forward" in text or "diverg" in text:
            raise GitError(f"{self.name} diverged")
        raise GitError(_first_line(done.stderr, done.stdout) or f"git merge exited {done.returncode}")


def _rejected(stderr: str) -> bool:
    text = (stderr or "").lower()
    return "[rejected]" in text and ("non-fast-forward" in text or "fetch first" in text)
