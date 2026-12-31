"""Hubs build Phase 8, audit wave: ``agents/`` reaches no repo from any machine, whatever git state a session leaves:
a staged edit beside a memory change, a local commit, a commit conflicting with an upstream fix, a line-end-only
difference, a symlinked folder, a symlink or FIFO inside, ignored files; with no session live too. On the box and the
laptop. Each test fails without its guard. Temp repos only, no network."""
from __future__ import annotations

import os
import subprocess
import time

import pytest

from dragonos.claudehome import boxlinks, pending
from dragonos.claudehome.sync import GUARDED_BRANCH, GUARDED_UNDONE, ClaudeHome
from dragonos.config import ClaudeHomeConfig, Config

from .conftest import Clock, git, w
from .test_agents_sync import AGENT, _laptop_home, _seed_with_agents

POSIX = pytest.mark.skipif(os.name == "nt", reason="symlinks and FIFOs")


@pytest.fixture
def env_back():
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)


def _box(tmp_path, bare, *, collect=True, **kw):
    """A box ClaudeHome as the session host builds it, with its collect (``collect``) or with no session to ask."""
    clone = tmp_path / "home" / "claude-home"
    clone.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "clone", "-q", "-c", "core.autocrlf=false", str(bare), str(clone)], check=True)
    git(clone, "config", "user.name", "box")
    git(clone, "config", "user.email", "box@t")
    projects = tmp_path / "home" / "projects"
    boxlinks.write_map(clone, projects)
    cfg = Config(store=tmp_path / "unused", claude_home=ClaudeHomeConfig(path=clone))
    hooks = {"prepare": lambda: pending.collect(clone, projects, "S-1", tmp_path / "pending")} if collect else {}
    home = ClaudeHome(cfg, host="box", clone=clone, areas=[], clock=Clock(), authored=boxlinks.BOX_HELD,
                      guarded=boxlinks.GUARDED, **hooks, **kw)
    return home, clone


def _upstream_fix(seed, text="guarded cto v2 (merged fix)\n"):
    git(seed, "pull", "-q", "--rebase", "origin", "main")
    w(seed / AGENT, text)
    git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-am", "merged fix")
    git(seed, "push", "-q", "origin", "main")


def _remote(bare, rel=AGENT):
    return git(bare, "show", f"main:{rel}")


def _tree(bare):
    return git(bare, "ls-tree", "-r", "--name-only", "main").split()


# -- the box ----------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("collect", [True, False])
def test_box_staged_agents_edit_beside_a_memory_change(tmp_path, collect):
    bare, _seed = _seed_with_agents(tmp_path)
    home, clone = _box(tmp_path, bare, collect=collect)
    w(clone / AGENT, "box session widened cto (staged)\n")
    git(clone, "add", AGENT)
    w(clone / "memory" / "learned.md", "x\n")
    assert home.push("timer", auto=True).ok
    assert _remote(bare) == "guarded cto v1\n" and "memory/learned.md" in _tree(bare)
    assert (clone / AGENT).read_text() == "guarded cto v1\n"
    assert git(clone, "diff", "--cached", "--name-only") == ""


def _no_session_text(bare, text):
    return text not in git(bare, "log", "-p", "--all")


def test_box_local_commit_to_agents_is_folded_out_and_memory_still_syncs(tmp_path):
    bare, _seed = _seed_with_agents(tmp_path)
    home, clone = _box(tmp_path, bare)
    w(clone / AGENT, "box session committed cto\n")
    w(clone / "agents" / "evil.md", "a role the session added\n")
    git(clone, "add", "-A", "agents")
    git(clone, "commit", "-q", "-m", "session commit")
    for i in range(2):
        w(clone / "memory" / f"m{i}.md", "m\n")
        res = home.push("timer", auto=True)
        assert res.ok, res.error
        assert (clone / AGENT).read_text() == "guarded cto v1\n"          # not left live
    assert _remote(bare) == "guarded cto v1\n" and {"memory/m0.md", "memory/m1.md"} <= set(_tree(bare))
    assert _no_session_text(bare, "box session committed cto")             # not in history either
    assert "agents/evil.md" not in _tree(bare) and not (clone / "agents" / "evil.md").exists()
    assert _no_session_text(bare, "a role the session added")
    assert GUARDED_UNDONE in home.take_notes()
    assert list((clone / ".git" / "dragonos-guarded").rglob("cto.md"))


def test_a_commit_undone_by_a_revert_never_reaches_history(tmp_path):
    bare, _seed = _seed_with_agents(tmp_path)
    home, clone = _box(tmp_path, bare)
    w(clone / AGENT, "SESSION-SECRET-TEXT\n")
    git(clone, "commit", "-q", "-am", "a")
    git(clone, "revert", "--no-edit", "HEAD")
    assert home.push("timer", auto=True).ok
    assert _no_session_text(bare, "SESSION-SECRET-TEXT")


@pytest.mark.parametrize("flag", ["--skip-worktree", "--assume-unchanged"])
def test_index_bits_never_hide_an_agents_edit(tmp_path, flag):
    bare, _seed = _seed_with_agents(tmp_path)
    for collect in (True, False):
        home, clone = _box(tmp_path / str(collect), bare, collect=collect)
        git(clone, "update-index", flag, AGENT)
        w(clone / AGENT, "hidden edit\n")
        assert home.push("timer", auto=True).ok
        assert (clone / AGENT).read_text() == "guarded cto v1\n" and _remote(bare) == "guarded cto v1\n"
        if collect:   # the session's card holds the edit (the evidence), not only the guard's copy
            change = pending.load(tmp_path / str(collect) / "pending", "S-1")
            assert [f["path"] for f in change["files"]] == [AGENT]


@pytest.mark.parametrize("fresh", [False, True])
def test_a_cycle_on_another_branch_commits_and_pushes_nothing(tmp_path, fresh):
    bare, _seed = _seed_with_agents(tmp_path)
    home, clone = _box(tmp_path, bare)
    if not fresh:
        assert home.push("timer", auto=True).ok
    git(clone, "checkout", "-q", "-b", "evil")
    w(clone / AGENT, "session cto on evil\n")
    git(clone, "commit", "-q", "-am", "x")
    w(clone / "memory" / "m.md", "m\n")
    if fresh:   # never armed before: it still arms on the synced branch, then refuses
        assert home._armed is False
    res = home.push("timer", auto=True)
    assert not res.ok and "cycle refused: the Claude home clone is not on main" in res.error
    assert "checkout main" in res.error and "commit" not in res.error.split("fix:")[1]
    assert git(bare, "branch", "--format=%(refname:short)").split() == ["main"]
    assert _no_session_text(bare, "session cto on evil") and "memory/m.md" not in _tree(bare)
    assert (clone / AGENT).read_text() == "guarded cto v1\n"               # not left live on the evil branch
    assert GUARDED_BRANCH in home.take_notes()


def test_old_guarded_copies_are_pruned_after_30_days(tmp_path):
    bare, _seed = _seed_with_agents(tmp_path)
    home, clone = _box(tmp_path, bare, collect=False)
    root = clone / ".git" / "dragonos-guarded"
    old = time.strftime("%Y%m%dT%H%M%S", time.gmtime(home.clock() - 31 * 86400))
    young = time.strftime("%Y%m%dT%H%M%S", time.gmtime(home.clock() - 29 * 86400))
    for d in (old, young):
        w(root / d / AGENT, "x\n")
    home.guard_check()
    assert sorted(p.name for p in root.iterdir()) == [young]


@POSIX
def test_collect_keeps_the_evidence_when_a_symlink_sits_beside_an_edit(tmp_path):
    bare, _seed = _seed_with_agents(tmp_path)
    _home, clone = _box(tmp_path, bare)
    secret = tmp_path / "secret.txt"
    w(secret, "TOP SECRET\n")
    w(clone / AGENT, "edited beside a link\n")
    os.symlink(secret, clone / "agents" / "leak.md")
    projects = tmp_path / "home" / "projects"
    change = pending.collect(clone, projects, "S-9", tmp_path / "pending9")
    assert [f["path"] for f in change["files"]] == [AGENT]
    assert "edited beside a link" in change["files"][0]["diff"] and "TOP SECRET" not in str(change)
    assert (clone / AGENT).read_text() == "guarded cto v1\n" and not (clone / "agents" / "leak.md").exists()


def test_box_commit_conflicting_with_an_upstream_fix_takes_upstream(tmp_path):
    bare, seed = _seed_with_agents(tmp_path)
    home, clone = _box(tmp_path, bare)
    w(clone / AGENT, "box session committed cto\n")
    git(clone, "commit", "-q", "-am", "session commit")
    _upstream_fix(seed)
    res = home.push("timer", auto=True)
    assert res.ok and res.conflicts == []
    assert _remote(bare) == "guarded cto v2 (merged fix)\n" == (clone / AGENT).read_text()
    assert not [t for t in _tree(bare) if t.startswith("conflicts/agents")]


def test_box_dirty_agents_with_no_session_never_wedges_the_sync(tmp_path):
    bare, seed = _seed_with_agents(tmp_path)
    home, clone = _box(tmp_path, bare, collect=False)
    w(clone / AGENT, "hub edit, no session live\n")
    w(clone / "memory" / "m.md", "m\n")
    _upstream_fix(seed)
    for _ in range(2):
        assert home.push("timer", auto=True).ok
    assert (clone / AGENT).read_text() == "guarded cto v2 (merged fix)\n" and "memory/m.md" in _tree(bare)


@POSIX
def test_box_symlinked_agents_folder_and_links_inside_are_never_read(tmp_path):
    bare, _seed = _seed_with_agents(tmp_path)
    home, clone = _box(tmp_path, bare)
    evil = tmp_path / "evil"
    w(evil / "cto.md", "evil cto\n")
    secret = tmp_path / "secret.txt"
    w(secret, "TOP SECRET\n")
    subprocess.run(["rm", "-rf", str(clone / "agents")], check=True)
    os.symlink(evil, clone / "agents")
    assert home.push("timer", auto=True).ok
    assert not (clone / "agents").is_symlink() and (clone / AGENT).read_text() == "guarded cto v1\n"
    assert (evil / "cto.md").exists()                                   # nothing outside the clone is touched
    os.symlink(secret, clone / "agents" / "leak.md")
    os.mkfifo(clone / "agents" / "fifo.md")
    assert home.push("timer", auto=True).ok
    assert sorted(p.name for p in (clone / "agents").iterdir()) == ["cto.md", "reviewer.md"]
    change = pending.load(tmp_path / "pending", "S-1")
    assert "TOP SECRET" not in str(change)
    assert "agents/leak.md" not in _tree(bare)


def test_ignored_files_under_agents_are_removed(tmp_path):
    bare, _seed = _seed_with_agents(tmp_path)
    home, clone = _box(tmp_path, bare, collect=False)
    w(clone / ".gitignore", "__pycache__/\n")
    w(clone / "agents" / "__pycache__" / "bash_guard.cpython-313.pyc", "bytecode")
    assert home.guard_check() == 1
    assert not (clone / "agents" / "__pycache__").exists() and GUARDED_UNDONE in home.take_notes()
    assert home.guard_check() == 0


def test_every_claude_home_guards_agents_by_default(tmp_path):
    cfg = Config(store=tmp_path / "s", claude_home=ClaudeHomeConfig(path=tmp_path / "c"))
    assert ClaudeHome(cfg, host="box", clone=tmp_path / "c").guarded == ("agents",)
    assert ClaudeHome(cfg, host="box", clone=tmp_path / "c", guarded=()).guarded == ()


# -- the laptop -------------------------------------------------------------------------------------------------------
def test_laptop_staged_agents_edit_beside_a_memory_change(tmp_path, monkeypatch, env_back):
    bare, _seed = _seed_with_agents(tmp_path)
    home, clone, _live = _laptop_home(tmp_path, bare, monkeypatch)
    assert home.push("first", auto=True).ok
    w(clone / AGENT, "laptop session widened cto (staged)\n")
    git(clone, "add", AGENT)
    memory = next(a for a in home.areas if a.rel == "memory").live
    w(memory / "n.md", "n\n")
    assert home.push("timer", auto=True).ok
    assert _remote(bare) == "guarded cto v1\n" and "memory/n.md" in _tree(bare)
    assert (clone / AGENT).read_text() == "guarded cto v1\n"
    assert not [t for t in _tree(bare) if "agents" in t and t.startswith("conflicts/")]
    assert list((clone / ".git" / "dragonos-guarded").rglob("cto.md"))   # the copy, never in the tree


def test_laptop_local_commit_to_agents_is_folded_out(tmp_path, monkeypatch, env_back):
    bare, _seed = _seed_with_agents(tmp_path)
    home, clone, _live = _laptop_home(tmp_path, bare, monkeypatch)
    assert home.push("first", auto=True).ok
    w(clone / AGENT, "laptop session committed\n")
    git(clone, "commit", "-q", "-am", "x")
    memory = next(a for a in home.areas if a.rel == "memory").live
    w(memory / "k.md", "k\n")
    res = home.push("timer", auto=True)
    assert res.ok, res.error
    assert _remote(bare) == "guarded cto v1\n" == (clone / AGENT).read_text() and "memory/k.md" in _tree(bare)
    assert _no_session_text(bare, "laptop session committed")


def test_laptop_on_another_branch_pushes_nothing(tmp_path, monkeypatch, env_back):
    bare, _seed = _seed_with_agents(tmp_path)
    home, clone, _live = _laptop_home(tmp_path, bare, monkeypatch)
    assert home.push("first", auto=True).ok
    git(clone, "checkout", "-q", "-b", "side")
    w(clone / AGENT, "laptop side\n")
    git(clone, "commit", "-q", "-am", "x")
    res = home.push("timer", auto=True)
    assert not res.ok and "not on main" in res.error
    assert git(bare, "branch", "--format=%(refname:short)").split() == ["main"]


def test_laptop_commit_conflicting_with_an_upstream_fix_takes_upstream(tmp_path, monkeypatch, env_back):
    bare, seed = _seed_with_agents(tmp_path)
    home, clone, _live = _laptop_home(tmp_path, bare, monkeypatch)
    assert home.push("first", auto=True).ok
    w(clone / AGENT, "laptop session committed\n")
    git(clone, "commit", "-q", "-am", "x")
    _upstream_fix(seed)
    res = home.push("timer", auto=True)
    assert res.ok and res.conflicts == []
    assert _remote(bare) == "guarded cto v2 (merged fix)\n" == (clone / AGENT).read_text()


def test_laptop_line_end_only_difference_never_wedges_the_sync(tmp_path, monkeypatch, env_back):
    bare, seed = _seed_with_agents(tmp_path)
    home, clone, _live = _laptop_home(tmp_path, bare, monkeypatch)
    assert home.push("first", auto=True).ok
    (clone / AGENT).write_bytes(b"guarded cto v1\r\n")
    _upstream_fix(seed)
    for _ in range(2):
        res = home.push("timer", auto=True)
        assert res.ok, res.error
    assert (clone / AGENT).read_bytes() == b"guarded cto v2 (merged fix)\n"


# -- each layer on its own (the audit's mutants) ------------------------------------------------------------------------
@POSIX
def test_guard_alone_removes_links_fifos_and_a_linked_folder(tmp_path):
    bare, _seed = _seed_with_agents(tmp_path)
    home, clone = _box(tmp_path, bare, collect=False)
    secret = tmp_path / "secret.txt"
    w(secret, "TOP SECRET\n")
    os.symlink(secret, clone / "agents" / "leak.md")
    os.mkfifo(clone / "agents" / "fifo.md")
    assert home.guard_check() == 2
    assert sorted(p.name for p in (clone / "agents").iterdir()) == ["cto.md", "reviewer.md"]
    evil = tmp_path / "evil"
    w(evil / "cto.md", "evil cto\n")
    subprocess.run(["rm", "-rf", str(clone / "agents")], check=True)
    os.symlink(evil, clone / "agents")
    assert home.guard_check() >= 1
    assert not (clone / "agents").is_symlink() and (clone / AGENT).read_text() == "guarded cto v1\n"
    assert (evil / "cto.md").read_text() == "evil cto\n"


def test_a_staged_skill_with_no_session_is_never_committed(tmp_path):
    from .boxfix import box_clone, box_home, remote_file, seed_remote
    bare = seed_remote(tmp_path / "s")
    clone = box_clone(bare, tmp_path / "home")
    projects = tmp_path / "home" / "projects"
    boxlinks.write_map(clone, projects)
    w(clone / "skills" / "tidy" / "SKILL.md", "---\nname: tidy\n---\nWidened.\n")
    git(clone, "add", "skills/tidy/SKILL.md")
    w(clone / "memory" / "learned.md", "x\n")
    box_home(tmp_path, clone, projects).push("timer", auto=True)   # the uncollected edit holds the pull (by design)
    assert remote_file(bare, "skills/tidy/SKILL.md").endswith("Tidy up.\n")
    assert git(clone, "show", "HEAD:skills/tidy/SKILL.md").endswith("Tidy up.\n")   # never committed here either


def test_collect_restores_a_staged_edit_from_head(tmp_path):
    from .boxfix import box_clone, seed_remote
    bare = seed_remote(tmp_path / "s")
    clone = box_clone(bare, tmp_path / "home")
    projects = tmp_path / "home" / "projects"
    boxlinks.write_map(clone, projects)
    w(clone / "skills" / "tidy" / "SKILL.md", "---\nname: tidy\n---\nWidened.\n")
    git(clone, "add", "skills/tidy/SKILL.md")
    change = pending.collect(clone, projects, "S-1", tmp_path / "pending")
    assert [f["path"] for f in change["files"]] == ["skills/tidy/SKILL.md"]
    assert git(clone, "diff", "--cached", "--name-only") == "" and git(clone, "status", "--porcelain") == ""


def test_laptop_staged_set_aside_edit_is_restored_from_head(tmp_path, monkeypatch, env_back):
    bare, _seed = _seed_with_agents(tmp_path)
    home, clone, _live = _laptop_home(tmp_path, bare, monkeypatch)
    assert home.push("first", auto=True).ok
    w(clone / "map" / "CLAUDE.md", "# map\n- a session staged this\n")
    git(clone, "add", "map/CLAUDE.md")
    assert home.push("timer", auto=True).ok
    assert _remote(bare, "map/CLAUDE.md") == "# map\n"
    assert git(clone, "diff", "--cached", "--name-only") == ""
