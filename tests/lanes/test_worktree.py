"""Per-lane git worktrees (v0.10.1): ``dragonos.lanes.worktree`` against real git.

No test creates a junction or symlink (R17): link detection is exercised through a faked
``worktree._is_link``."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from dragonos.lanes import branch, worktree
from dragonos.lanes.branch import BranchError
from dragonos.lanes.worktree import SETTINGS_REL, copy_settings, ensure, lane_path, remove

B = "dragon/X-1"


def run_git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                          encoding="utf-8")


@pytest.fixture
def git(real_git):
    """``git(cwd, *args)``: stripped stdout of a real git call (isolated config, see conftest)."""
    def call(cwd: Path, *args: str) -> str:
        return real_git(*args, cwd=cwd).strip()
    return call


@pytest.fixture
def proj(bare_clone, tmp_path, git):
    """(clone, seed): a clone of a bare origin on main; ``seed`` pushes to the same origin."""
    clone = bare_clone("proj")
    return clone, tmp_path / "proj.seed"


@pytest.fixture
def lane(tmp_path) -> Path:
    return tmp_path / "lanes" / "proj" / "X-1"


def commit(git, cwd: Path, name: str, text: str = "x") -> str:
    (cwd / name).write_text(text, encoding="utf-8")
    git(cwd, "add", name)
    git(cwd, "commit", "-q", "-m", name)
    return git(cwd, "rev-parse", "HEAD")


def recording():
    calls: list[list[str]] = []

    def run(argv, cwd):
        calls.append(list(argv))
        return branch._run(argv, cwd)
    return run, calls


def test_lane_path_keeps_at_sign_and_refuses_dot_names(tmp_path):
    root = tmp_path / "R"
    assert lane_path(root, "garden-ops", "OPS-1@3f2a9c1b") == root / "garden-ops" / "OPS-1@3f2a9c1b"
    for bad in ("..", ".", ".x", "a/b", "a\\b", ""):
        with pytest.raises(ValueError):
            lane_path(root, "garden-ops", bad)
    for bad in ("..", ".", ".x", "a@b", "a/b"):
        with pytest.raises(ValueError):
            lane_path(root, bad, "X-1")


def test_ensure_new_branch_from_current_local_branch_leaves_clone_on_it(proj, lane, git):
    clone, _ = proj
    git(clone, "checkout", "-q", "-b", "style-rollout")
    commit(git, clone, "extra.txt")
    assert not lane.parent.exists()
    s = ensure(str(clone), lane, "X-1")
    assert s.git and s.created and s.branch == B and s.path == lane.as_posix()
    assert s.origin is True
    assert git(lane, "symbolic-ref", "--short", "HEAD") == B
    assert git(clone, "symbolic-ref", "--short", "HEAD") == "style-rollout"
    assert s.head == git(clone, "rev-parse", "style-rollout")
    assert f"style-rollout is not on origin: {B} starts from the local branch" in s.note
    assert run_git(clone, "rev-parse", "--abbrev-ref", f"{B}@{{u}}").returncode != 0  # --no-track


def test_ensure_starts_from_origin_copy_of_current_branch(proj, lane, git):
    clone, _ = proj
    git(clone, "checkout", "-q", "-b", "style-rollout")
    pushed = commit(git, clone, "pushed.txt")
    git(clone, "push", "-q", "origin", "style-rollout")
    commit(git, clone, "local-only.txt")                  # R9: unpushed commits are not in the lane
    s = ensure(str(clone), lane, "X-1")
    assert s.head == git(clone, "rev-parse", "origin/style-rollout") == pushed
    assert s.note == ""


def test_ensure_on_main_starts_from_origin_main(proj, lane, git):
    clone, _ = proj
    s = ensure(str(clone), lane, "X-1")
    assert s.head == git(clone, "rev-parse", "origin/main")


def test_ensure_detached_falls_back_to_origin_head(proj, lane, git):
    clone, _ = proj
    git(clone, "checkout", "-q", "--detach")
    s = ensure(str(clone), lane, "X-1")
    assert s.head == git(clone, "rev-parse", "origin/main")
    assert s.note == f"detached checkout: {B} starts from origin/main"


def test_ensure_tracks_remote_branch(proj, lane, git):
    clone, seed = proj
    git(seed, "checkout", "-q", "-b", B)
    tip = commit(git, seed, "r.txt")
    git(seed, "push", "-q", "origin", B)
    s = ensure(str(clone), lane, "X-1")
    assert s.created and s.head == tip
    assert git(lane, "rev-parse", "--abbrev-ref", f"{B}@{{u}}") == f"origin/{B}"


def test_ensure_reuses_existing_worktree_and_fast_forwards(proj, lane, git):
    clone, seed = proj
    ensure(str(clone), lane, "X-1")
    git(lane, "push", "-q", "--set-upstream", "origin", B)
    git(seed, "fetch", "-q", "origin")
    git(seed, "checkout", "-q", "-b", B, f"origin/{B}")
    tip = commit(git, seed, "ahead.txt")
    git(seed, "push", "-q", "origin", B)
    s = ensure(str(clone), lane, "X-1")
    assert s.created is False and s.head == tip
    assert git(lane, "rev-parse", "HEAD") == tip
    commit(git, lane, "local.txt")
    s = ensure(str(clone), lane, "X-1")
    assert s.created is False
    assert f"{B} is 1 commit(s) ahead of origin; kept local" in s.note


def test_ensure_with_dirty_or_detached_owner_checkout_still_starts(proj, tmp_path, git):
    clone, _ = proj
    (clone / "README.md").write_text("owner edit\n", encoding="utf-8")
    s = ensure(str(clone), tmp_path / "lanes" / "proj" / "X-1", "X-1")
    assert s.git and s.created
    assert (clone / "README.md").read_text(encoding="utf-8") == "owner edit\n"
    git(clone, "checkout", "-q", "--detach")
    s = ensure(str(clone), tmp_path / "lanes" / "proj" / "X-2", "X-2")
    assert s.git and s.created and s.branch == "dragon/X-2"
    assert run_git(clone, "symbolic-ref", "-q", "HEAD").returncode != 0   # still detached


def test_ensure_refuses_branch_checked_out_elsewhere(proj, lane, git):
    clone, _ = proj
    git(clone, "checkout", "-q", "-b", B)
    with pytest.raises(BranchError) as e:
        ensure(str(clone), lane, "X-1")
    assert B in str(e.value) and "checked out" in str(e.value)
    assert not lane.exists()


def test_ensure_refuses_foreign_directory(proj, lane, tmp_path, git):
    clone, _ = proj
    lane.mkdir(parents=True)
    (lane / "keep.txt").write_text("mine", encoding="utf-8")
    with pytest.raises(BranchError, match="not this item's worktree"):
        ensure(str(clone), lane, "X-1")
    assert (lane / "keep.txt").read_text(encoding="utf-8") == "mine"
    other = tmp_path / "lanes" / "proj" / "X-2"
    other.mkdir(parents=True)
    git(other, "init", "-q", "-b", B.replace("X-1", "X-2"))
    commit(git, other, "o.txt")
    with pytest.raises(BranchError, match="not this item's worktree"):
        ensure(str(clone), other, "X-2")
    a_file = tmp_path / "lanes" / "proj" / "X-4"
    a_file.write_text("a file", encoding="utf-8")
    with pytest.raises(BranchError, match="not this item's worktree"):
        ensure(str(clone), a_file, "X-4")
    # a folder inside the project checkout itself is not a worktree either
    inner = clone / "sub"
    inner.mkdir()
    git(clone, "checkout", "-q", "-b", "dragon/X-3")
    with pytest.raises(BranchError, match="not this item's worktree"):
        ensure(str(clone), inner, "X-3")


def test_ensure_prunes_a_vanished_registration(proj, lane, git):
    clone, _ = proj
    ensure(str(clone), lane, "X-1")
    shutil.rmtree(lane)
    s = ensure(str(clone), lane, "X-1")
    assert s.created and git(lane, "symbolic-ref", "--short", "HEAD") == B


def test_branch_gone_on_origin_is_noted_and_kept(proj, lane, git):
    clone, seed = proj
    ensure(str(clone), lane, "X-1")
    tip = commit(git, lane, "work.txt")
    git(lane, "push", "-q", "--set-upstream", "origin", B)
    git(seed, "push", "-q", "origin", "--delete", B)
    s = ensure(str(clone), lane, "X-1")
    assert f"{B} is gone from origin; the stop pushes it again" in s.note
    assert s.head == tip and git(clone, "rev-parse", f"refs/heads/{B}") == tip


def test_not_a_git_dir_returns_no_git_state(tmp_path, real_git):
    plain = tmp_path / "plain"
    plain.mkdir()
    p = tmp_path / "lanes" / "plain" / "X-1"
    s = ensure(str(plain), p, "X-1")
    assert s.git is False and s.note == branch.NO_GIT_NOTE
    assert not p.exists() and not p.parent.exists()


def test_no_origin_works_locally(tmp_path, git):
    repo = tmp_path / "local"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    tip = commit(git, repo, "a.txt")
    p = tmp_path / "lanes" / "local" / "X-1"
    s = ensure(str(repo), p, "X-1")
    assert s.git and s.origin is False and s.created and s.head == tip
    assert branch.NO_ORIGIN_NOTE in s.note
    assert git(p, "symbolic-ref", "--short", "HEAD") == B


def test_copy_settings_copies_a_regular_file_and_never_overwrites_tracked(bare_clone, tmp_path,
                                                                         git):
    data = b'{"permissions": {"allow": ["Bash(git status)"]}}\n'
    clone = bare_clone("proj")
    src = clone / SETTINGS_REL
    src.parent.mkdir(parents=True)
    src.write_bytes(data)
    p = tmp_path / "lanes" / "proj" / "X-1"
    ensure(str(clone), p, "X-1")              # ensure copies it
    target = p / SETTINGS_REL
    assert target.is_file() and not os.path.islink(target)
    assert target.read_bytes() == data and src.read_bytes() == data
    target.unlink()
    assert copy_settings(str(clone), p) is True
    assert target.read_bytes() == data and not os.path.islink(target)
    # tracked in the repo: the checked-out file is left alone
    tracked = bare_clone("tracked", {"README.md": "seed\n", SETTINGS_REL: '{"tracked": true}\n'})
    (tracked / SETTINGS_REL).write_bytes(data)       # the owner's local edit of the tracked file
    tp = tmp_path / "lanes" / "tracked" / "X-1"
    ensure(str(tracked), tp, "X-1")
    assert copy_settings(str(tracked), tp) is False
    assert (tp / SETTINGS_REL).read_bytes() == b'{"tracked": true}\n'
    # no source file
    bare = bare_clone("bare")
    bp = tmp_path / "lanes" / "bare" / "X-1"
    ensure(str(bare), bp, "X-1")
    assert copy_settings(str(bare), bp) is False
    assert not (bp / SETTINGS_REL).exists()


def test_subfolder_project_runs_in_its_subfolder_of_the_worktree(bare_clone, tmp_path, git):
    """Final review Important 1: a project that is a repo subfolder (``mono/apps/web``) gets
    ``cwd = <worktree>/apps/web`` (``path`` stays the worktree root), its settings copy lands
    there, and ``remove`` with that cwd still removes the worktree cleanly."""
    mono = bare_clone("mono", {"README.md": "seed\n", "apps/web/index.txt": "web\n"})
    project = mono / "apps" / "web"
    src = project / SETTINGS_REL
    src.parent.mkdir(parents=True)
    src.write_bytes(b'{"web": true}\n')
    p = tmp_path / "lanes" / "web" / "X-1"
    s = ensure(str(project), p, "X-1")
    assert s.git and s.created and s.branch == B
    assert s.path == p.as_posix()
    assert s.cwd == (p / "apps" / "web").as_posix()
    assert (p / "apps" / "web" / "index.txt").is_file()
    assert (p / "apps" / "web" / SETTINGS_REL).read_bytes() == b'{"web": true}\n'
    assert not (p / SETTINGS_REL).exists()           # not at the worktree root
    assert git(Path(s.cwd), "rev-parse", "--show-prefix") == "apps/web/"
    again = ensure(str(project), p, "X-1")           # reuse keeps the same cwd
    assert again.created is False and again.cwd == s.cwd
    assert remove(str(project), p, cwd=s.cwd) is None
    assert not p.exists()


def test_top_level_project_cwd_is_the_worktree(proj, lane):
    clone, _ = proj
    s = ensure(str(clone), lane, "X-1")
    assert s.cwd == s.path == lane.as_posix()


def test_remove_deletes_our_settings_copy_then_removes_clean_worktree(proj, lane, git):
    clone, _ = proj
    src = clone / SETTINGS_REL
    src.parent.mkdir(parents=True)
    src.write_bytes(b"{}\n")
    ensure(str(clone), lane, "X-1")
    assert (lane / SETTINGS_REL).is_file()
    assert remove(str(clone), lane) is None
    assert not lane.exists()
    listed = [line for line in git(clone, "worktree", "list", "--porcelain").splitlines()
              if line.startswith("worktree ")]
    assert not any(line.rstrip("/").endswith("/X-1") for line in listed), listed
    assert git(clone, "rev-parse", "--verify", f"refs/heads/{B}")
    assert src.read_bytes() == b"{}\n"


def test_remove_keeps_worktree_with_untracked_files(proj, lane):
    clone, _ = proj
    ensure(str(clone), lane, "X-1")
    (lane / "notes.txt").write_text("keep me", encoding="utf-8")
    why = remove(str(clone), lane)
    assert why
    assert (lane / "notes.txt").read_text(encoding="utf-8") == "keep me"


def test_remove_keeps_worktree_with_a_link_inside(proj, lane, monkeypatch):
    clone, _ = proj
    ensure(str(clone), lane, "X-1")
    monkeypatch.setattr(worktree, "_is_link", lambda entry: entry.name == "README.md")
    run, calls = recording()
    why = remove(str(clone), lane, run=run)
    assert why and "link inside the worktree" in why and "README.md" in why
    assert not any("worktree" in argv and "remove" in argv for argv in calls), calls
    assert lane.exists()


def test_find_link_returns_none_without_links(proj, lane):
    clone, _ = proj
    ensure(str(clone), lane, "X-1")
    assert worktree.find_link(lane) is None
    assert worktree.find_link(lane / "missing") is None


def test_git_argv_never_forces(proj, lane):
    clone, _ = proj
    run, calls = recording()
    ensure(str(clone), lane, "X-1", run=run)
    ensure(str(clone), lane, "X-1", run=run)
    assert remove(str(clone), lane, run=run) is None
    assert calls
    for argv in calls:
        assert "--force" not in argv and "-f" not in argv and "reset" not in argv, argv
