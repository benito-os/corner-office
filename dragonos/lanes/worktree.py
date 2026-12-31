"""Per-lane git worktrees: every item lane works in its own ``git worktree`` on ``dragon/<item-id>``,
at ``<lanes_root>/<slug>/<item-id>``, so the owner's checkout is never switched, stashed or touched.

Plain git through the same injectable ``run`` as ``branch``. Nothing here runs ``git reset`` or
forces anything (``worktree add``/``remove`` included), and nothing creates a junction or symlink:
the project's ``.claude/settings.local.json`` is copied as a regular file.
"""
from __future__ import annotations

import os
import shutil
import stat
from pathlib import Path

from dragonos.lanes.branch import (NO_GIT_NOTE, NO_ORIGIN_NOTE, BranchError, BranchState, Run,
                                   _current, _fetch, _git, _line, _ok, _ref_exists,
                                   _refuse_in_progress, _run, _sync_with_origin, ahead,
                                   branch_name, head, is_dirty)
from dragonos.store.projects import path_key
from dragonos.store.store import _ID_RE, _ITEM_ID_RE

SETTINGS_REL = ".claude/settings.local.json"

# git's words for "this branch is the HEAD of another work tree" (older, then 2.4x wording).
_CHECKED_OUT = ("already checked out", "already used by worktree")


def lane_path(root: Path, slug: str, item_id: str) -> Path:
    """``root / slug / item_id``, the id verbatim (``@`` included, R1). ValueError for a name that
    is ``.``/``..``, starts with ``.`` or is not a store slug / item id."""
    for what, name, pattern in (("project slug", slug, _ID_RE), ("item id", item_id, _ITEM_ID_RE)):
        if not isinstance(name, str) or name.startswith(".") or not pattern.fullmatch(name):
            raise ValueError(f"{what} {name!r} cannot name a lane worktree")
    return Path(root) / slug / item_id


def _common_dir(run: Run, cwd: str) -> str | None:
    """The repository's shared git dir as seen from ``cwd`` (a path_key), else None."""
    p = _git(run, cwd, "rev-parse", "--git-common-dir")
    if p.returncode != 0 or not p.stdout.strip():
        return None
    d = Path(p.stdout.strip())
    return path_key(d if d.is_absolute() else Path(cwd) / d)


def _is_repo_worktree(run: Run, project_dir: str, path: Path) -> bool:
    """``path`` is the top of a work tree of the project's repository."""
    cwd = str(path)
    top = _git(run, cwd, "rev-parse", "--show-toplevel")
    if top.returncode != 0 or path_key(top.stdout.strip()) != path_key(path):
        return False
    mine = _common_dir(run, cwd)
    return mine is not None and mine == _common_dir(run, project_dir)


def _add(run: Run, project_dir: str, b: str, *args: str) -> None:
    p = _git(run, project_dir, "worktree", "add", *args)
    if p.returncode == 0:
        return
    if any(w in (p.stderr or "") for w in _CHECKED_OUT):
        raise BranchError(f"{b} is checked out in another work tree; "
                          "check out another branch there first")
    raise BranchError(f"git worktree add {' '.join(args)} failed: {_line(p)}")


def _start_ref(run: Run, project_dir: str, b: str, origin: bool, notes: list[str]) -> str | None:
    """Where a brand-new lane branch starts: the project's current branch (``origin/<cur>`` when
    origin has it, else the local branch, noted). A detached checkout falls back to origin/HEAD
    (noted), else HEAD (None, noted). No origin: HEAD (None)."""
    if not origin:
        notes.append(NO_ORIGIN_NOTE)
        return None
    current = _current(run, project_dir)
    if current != "HEAD":
        if _ref_exists(run, project_dir, f"refs/remotes/origin/{current}"):
            return f"origin/{current}"
        notes.append(f"{current} is not on origin: {b} starts from the local branch")
        return current
    s = _git(run, project_dir, "symbolic-ref", "-q", "refs/remotes/origin/HEAD")
    ref = s.stdout.strip() if s.returncode == 0 else ""
    if ref.startswith("refs/remotes/"):
        start = ref[len("refs/remotes/"):]          # e.g. origin/main
        notes.append(f"detached checkout: {b} starts from {start}")
        return start
    notes.append(f"detached checkout: {b} starts from HEAD")
    return None


def ensure(project_dir: str, path: Path, item_id: str, *, run: Run = _run) -> BranchState:
    """Make (or reuse) the lane's worktree at ``path`` on ``dragon/<item_id>``.

    The owner's checkout at ``project_dir`` is only read: its branch, changes or detached HEAD never
    refuse a start (R2). Refuses (BranchError) when ``path`` holds something else, the branch is
    checked out in another work tree, or the worktree has an operation in progress. A branch behind
    origin is fast-forwarded; ahead or diverged is kept (noted); a branch deleted on origin is kept
    and noted (R3). ``cwd`` in the result is where the lane runs: the worktree plus the project's
    folder below the repo top (a project that is a repo subfolder runs in that subfolder)."""
    path = Path(path)
    p = _git(run, project_dir, "rev-parse", "--is-inside-work-tree")
    if p.returncode != 0 or p.stdout.strip() != "true":
        return BranchState(git=False, branch="", head="", note=NO_GIT_NOTE)
    b = branch_name(item_id)
    notes: list[str] = []
    origin = "origin" in _ok(run, project_dir, "remote").stdout.split()
    if origin:
        _fetch(run, project_dir, notes)
    _ok(run, project_dir, "worktree", "prune")     # forget worktrees whose folder is gone
    # The project's folder below the repo top ("" at the top): the lane runs there in its worktree.
    prefix = _git(run, project_dir, "rev-parse", "--show-prefix")
    rel = prefix.stdout.strip().strip("/") if prefix.returncode == 0 else ""
    if rel and any(part in ("", ".", "..") for part in rel.split("/")):
        raise BranchError(f"cannot place the project folder {rel!r} inside a lane worktree")
    lane_cwd = path / rel if rel else path
    cwd = str(path)
    if path.exists():
        foreign = BranchError(f"{path} exists and is not this item's worktree; move it away")
        if not path.is_dir() or not _is_repo_worktree(run, project_dir, path):
            raise foreign
        # Before the branch check: a rebase stopped half way leaves HEAD detached, and that is
        # the lane's own work to finish, not a folder to move away.
        _refuse_in_progress(run, cwd)
        if _current(run, cwd) != b:
            raise foreign
        if origin and _ref_exists(run, cwd, f"refs/remotes/origin/{b}"):
            _sync_with_origin(run, cwd, b, notes)
        created = False
    else:
        local = _ref_exists(run, project_dir, f"refs/heads/{b}")
        remote = origin and _ref_exists(run, project_dir, f"refs/remotes/origin/{b}")
        start = None if local or remote else _start_ref(run, project_dir, b, origin, notes)
        path.parent.mkdir(parents=True, exist_ok=True)
        if local:
            _add(run, project_dir, b, path.as_posix(), b)
            if remote:
                _sync_with_origin(run, cwd, b, notes)
        elif remote:
            _add(run, project_dir, b, "--track", "-b", b, path.as_posix(), f"origin/{b}")
        else:
            # --no-track: the lane's branch never gets the default branch as its upstream.
            _add(run, project_dir, b, "--no-track", "-b", b, path.as_posix(),
                 *([start] if start else []))
        created = True
    track = _git(run, project_dir, "for-each-ref", "--format=%(upstream:track)", f"refs/heads/{b}")
    if track.returncode == 0 and track.stdout.strip() == "[gone]":
        notes.append(f"{b} is gone from origin; the stop pushes it again")
    lane_cwd.mkdir(parents=True, exist_ok=True)   # a subfolder the lane's branch does not have yet
    copy_settings(project_dir, lane_cwd, run=run)
    return BranchState(git=True, branch=b, head=head(cwd, run=run), note="; ".join(notes),
                       origin=origin, path=path.as_posix(), created=created,
                       cwd=lane_cwd.as_posix())


def _tracked_settings(run: Run, path: Path) -> bool:
    return _git(run, str(path), "ls-files", "--error-unmatch", SETTINGS_REL).returncode == 0


def copy_settings(project_dir: str, path: Path, *, run: Run = _run) -> bool:
    """Copy the project's untracked ``.claude/settings.local.json`` into ``path`` (the lane's cwd in
    the worktree: its root, or the project's subfolder of it) as a regular file (never a link).
    False, and nothing written, when there is no source, the file is tracked
    in the repo (the worktree's checked-out copy wins), or the target is a link."""
    src = Path(project_dir) / SETTINGS_REL
    if not src.is_file() or _tracked_settings(run, path):
        return False
    dst = Path(path) / SETTINGS_REL
    if os.path.islink(dst):
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)
    return True


def _is_link(entry: os.DirEntry) -> bool:
    """A symlink, or on Windows any reparse point (a junction included)."""
    if entry.is_symlink():
        return True
    if os.name == "nt":
        attrs = getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0)
        return bool(attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    return False


def find_link(path: Path) -> str | None:
    """The first junction or symlink below ``path`` (relative POSIX path, sorted walk), else None.
    Links are never followed."""
    root = Path(path)
    stack = [root]
    while stack:
        folder = stack.pop()
        try:
            with os.scandir(folder) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            continue
        subdirs = []
        for entry in entries:
            if _is_link(entry):
                return Path(entry.path).relative_to(root).as_posix()
            if entry.is_dir(follow_symlinks=False):
                subdirs.append(Path(entry.path))
        stack.extend(reversed(subdirs))
    return None


def _untracked_besides_settings(run: Run, cwd: str) -> bool:
    """Any untracked (not ignored) file in the work tree other than our copy of the owner's
    ``.claude/settings.local.json`` (``copy_settings``; ``remove`` deletes it before git runs)."""
    out = _ok(run, cwd, "status", "--porcelain", "--untracked-files=all").stdout
    for line in out.splitlines():
        if not line.startswith("??"):
            continue
        name = line[3:].strip().strip('"')
        if name != SETTINGS_REL and not name.endswith("/" + SETTINGS_REL):
            return True
    return False


def leftover(path: Path, item_id: str, *, origin: bool, run: Run = _run) -> str | None:
    """A leftover lane worktree (v0.12.1 G2, R7): None when it is safe to remove (nothing of the
    lane's work would be lost), else why it is kept. Checked in order: HEAD off ``dragon/<id>``, a
    link inside, tracked changes, untracked files, then commits not on origin (only with an origin:
    without one, committed work counts as safe, 0.10.1 R15). Reads only; never commits or pushes."""
    path = Path(path)
    cwd, b = str(path), branch_name(item_id)
    on = _current(run, cwd)
    if on != b:
        return f"HEAD is on {on}, not {b}"
    rel = find_link(path)
    if rel is not None:
        return f"link inside the worktree ({rel}); left in place"
    if is_dirty(cwd, run=run):
        return f"uncommitted changes left in {path.as_posix()}"
    if _untracked_besides_settings(run, cwd):
        return f"untracked files left in {path.as_posix()}"
    if origin and ahead(cwd, run=run):
        return f"unpushed commits on {b} in {path.as_posix()}"
    return None


def remove(project_dir: str, path: Path, *, run: Run = _run, cwd: str | Path = "") -> str | None:
    """Remove the lane's worktree (never forced; the branch stays). None when removed, else why it
    was kept: a link inside it (no git call at all), or git's refusal (changes, untracked files).
    ``cwd`` is the lane's cwd inside it (``BranchState.cwd``; default the root), where our copy of
    the settings file sits."""
    path = Path(path)
    rel = find_link(path)
    if rel is not None:
        return f"link inside the worktree ({rel}); left in place"
    where = Path(cwd) if cwd else path
    ours = where / SETTINGS_REL
    if ours.is_file() and not _tracked_settings(run, where):
        ours.unlink()        # our copy of the owner's settings; it would block a clean remove
    p = _git(run, project_dir, "worktree", "remove", path.as_posix())
    return None if p.returncode == 0 else _line(p)
