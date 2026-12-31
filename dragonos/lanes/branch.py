"""Branch discipline: every item lane works on ``dragon/<item-id>`` in its own worktree
(``dragonos.lanes.worktree``); these are the git calls it and the stop path share.

Plain git subprocess calls through one injectable ``run`` (argv, cwd). Nothing here ever runs
``git reset``, forces anything, merges anything but a fast-forward of the lane's own branch, or
pushes anything but ``dragon/<item-id>``.
"""
from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

GIT_TIMEOUT_S = 60

Run = Callable[[list[str], str], subprocess.CompletedProcess]

NO_GIT_NOTE = "no git: branch discipline skipped"
NO_ORIGIN_NOTE = "no origin: work stays local"


def _run(argv: list[str], cwd: str) -> subprocess.CompletedProcess:
    # No prompt of any kind (terminal or Git Credential Manager GUI) may block a lane.
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    return subprocess.run(argv, cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", stdin=subprocess.DEVNULL,
                          timeout=GIT_TIMEOUT_S, env=env)


def branch_name(item_id: str) -> str:
    return f"dragon/{item_id}"


class BranchError(Exception):
    """The lane's worktree cannot be put on the lane's branch (the start is refused)."""


@dataclass
class BranchState:
    git: bool      # False: cwd is not a git work tree, discipline skipped
    branch: str
    head: str
    note: str      # one transcript line, or ""
    origin: bool = False   # the checkout has an origin remote: the stop path pushes to it
    path: str = ""         # the lane's worktree (POSIX) when worktree.ensure made it, else ""
    created: bool = False  # worktree.ensure added the worktree now (False: an existing one reused)
    # Where the lane runs (POSIX): ``path`` plus the project's folder below the repo top, so a
    # project that is a subfolder of its repo runs in that subfolder of the worktree; else "".
    cwd: str = ""


def _git(run: Run, cwd: str, *args: str) -> subprocess.CompletedProcess:
    argv = ["git", *args]
    try:
        return run(argv, cwd)
    except subprocess.TimeoutExpired:
        raise BranchError(f"git {args[0]} timed out after {GIT_TIMEOUT_S}s") from None
    except OSError as e:
        raise BranchError(f"git not runnable: {e}") from None


def _line(p: subprocess.CompletedProcess) -> str:
    """The first non-empty line of a failed call's stderr (else stdout), for a note or error."""
    for text in (p.stderr or "", p.stdout or ""):
        for line in text.splitlines():
            if line.strip():
                return line.strip()
    return f"exit {p.returncode}"


def _ok(run: Run, cwd: str, *args: str) -> subprocess.CompletedProcess:
    p = _git(run, cwd, *args)
    if p.returncode != 0:
        raise BranchError(f"git {' '.join(args)} failed: {_line(p)}")
    return p


def _ref_exists(run: Run, cwd: str, ref: str) -> bool:
    return _git(run, cwd, "rev-parse", "--verify", "-q", ref).returncode == 0


def _current(run: Run, cwd: str) -> str:
    """The checked-out branch's short name; "HEAD" when detached."""
    p = _git(run, cwd, "symbolic-ref", "--short", "-q", "HEAD")
    return p.stdout.strip() if p.returncode == 0 and p.stdout.strip() else "HEAD"


# git-dir entries that mean an operation stopped half way, and the word for each.
IN_PROGRESS = (("MERGE_HEAD", "merge"), ("rebase-merge", "rebase"), ("rebase-apply", "rebase"),
               ("CHERRY_PICK_HEAD", "cherry-pick"), ("REVERT_HEAD", "revert"),
               ("BISECT_LOG", "bisect"))


def _refuse_in_progress(run: Run, cwd: str) -> None:
    for name, operation in IN_PROGRESS:
        p = _ok(run, cwd, "rev-parse", "--git-path", name)
        path = Path(p.stdout.strip())
        if not path.is_absolute():
            path = Path(cwd) / path
        if path.exists():
            raise BranchError(f"lane worktree {Path(cwd).as_posix()} has a {operation} in "
                              "progress; finish or abort it there first")


def current(cwd: str, *, run: Run = _run) -> str:
    """The checked-out branch's short name; "HEAD" when detached."""
    return _current(run, cwd)


def head(cwd: str, *, run: Run = _run) -> str:
    """The commit HEAD points at; "" on an unborn branch."""
    p = _git(run, cwd, "rev-parse", "HEAD")
    return p.stdout.strip() if p.returncode == 0 else ""


def is_dirty(cwd: str, *, run: Run = _run) -> bool:
    """Any tracked change in the work tree (tracked changes only: untracked files never count,
    so they alone ask for no wrap-up turn and no shutdown flag)."""
    return bool(_ok(run, cwd, "status", "--porcelain", "--untracked-files=no").stdout.strip())


def has_untracked(cwd: str, *, run: Run = _run) -> bool:
    """Any untracked (not ignored) file in the work tree."""
    out = _ok(run, cwd, "status", "--porcelain", "--untracked-files=normal").stdout
    return any(line.startswith("??") for line in out.splitlines())


def _fetch(run: Run, cwd: str, notes: list[str]) -> None:
    """``git fetch --all --prune``; a failure is a note (the start goes on from local refs)."""
    try:
        f = _git(run, cwd, "fetch", "--all", "--prune")
        if f.returncode != 0:
            notes.append(f"fetch failed: {_line(f)}; using local refs")
    except BranchError as e:   # timed out or not runnable: still start from local refs
        notes.append(f"fetch failed: {e}; using local refs")


def _sync_with_origin(run: Run, cwd: str, b: str, notes: list[str]) -> None:
    """With ``b`` checked out at ``cwd`` and ``origin/<b>`` present: a branch behind origin is
    fast-forwarded; ahead or diverged is kept as is (noted)."""
    counts = _ok(run, cwd, "rev-list", "--left-right", "--count",
                 f"{b}...origin/{b}").stdout.split()
    ahead, behind = int(counts[0]), int(counts[1])
    if ahead and behind:
        notes.append(f"{b} diverged from origin ({ahead} ahead, {behind} behind); kept local")
    elif ahead:
        notes.append(f"{b} is {ahead} commit(s) ahead of origin; kept local")
    elif behind:
        m = _git(run, cwd, "merge", "--ff-only", f"origin/{b}")
        if m.returncode != 0:
            notes.append(f"{b} is behind origin; fast-forward failed: {_line(m)}")


def push(cwd: str, item_id: str, *, run: Run = _run) -> str | None:
    """Push ``dragon/<item_id>`` (and nothing else) to origin; None when it worked, else the
    error line. Never forced."""
    b = branch_name(item_id)
    p = _git(run, cwd, "push", "--set-upstream", "origin", f"refs/heads/{b}:refs/heads/{b}")
    return None if p.returncode == 0 else _line(p)


def ahead(cwd: str, *, run: Run = _run) -> bool:
    """HEAD has commits its upstream lacks; with no upstream, any commit on no remote ref."""
    u = _git(run, cwd, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    if u.returncode == 0 and u.stdout.strip():
        p = _ok(run, cwd, "rev-list", "--count", "@{u}..HEAD")
    else:
        p = _ok(run, cwd, "rev-list", "--count", "HEAD", "--not", "--remotes")
    return int(p.stdout.strip() or "0") > 0


def wip_commit(cwd: str, item_id: str, note: str, *, run: Run = _run) -> bool:
    """Commit the tracked changes on ``dragon/<item_id>`` as ``WIP dragon/<id>: lane stopped
    (<note>)`` (``git add -u``: untracked files stay on disk). False when the checkout is on another
    branch or nothing tracked changed; BranchError when the commit itself fails."""
    b = branch_name(item_id)
    if _current(run, cwd) != b:
        return False
    if not _ok(run, cwd, "status", "--porcelain", "--untracked-files=no").stdout.strip():
        return False
    _ok(run, cwd, "add", "-u")
    _ok(run, cwd, "commit", "-m", f"WIP {b}: lane stopped ({note})")
    return True
