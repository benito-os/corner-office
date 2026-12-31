"""Hubs build Phase 8 (the claude-home agents README, "Sync gap"; by design): ``agents/`` flows one way, from
the Claude home repo to each machine, and is never collected from any machine. The box links ``~/.claude/agents`` to
the clone's ``agents/`` only with config ``roles.agents_sync`` (off by default); a box edit there is never committed
or pushed (a home-change card that cannot be accepted); the laptop has no ``agents`` area and never commits it."""
from __future__ import annotations

import os
import subprocess

import pytest

from dragonos.claudehome import boxlinks, layout, pending
from dragonos.claudehome.sync import GUARDED_UNDONE
from dragonos.config import ClaudeHomeConfig, Config, RolesConfig, SessionsConfig

from .boxfix import box_clone, box_home, remote_file, seed_remote
from .conftest import git, w
from .test_sync import _Accepted

POSIX = pytest.mark.skipif(os.name == "nt", reason="symlinks are made on the box (Linux) only; never on Windows")
AGENT = "agents/cto.md"


@pytest.fixture
def env_back():
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)


def test_agents_folder_is_guarded_not_laptop_authored():
    assert "agents/" not in boxlinks.LAPTOP_AUTHORED and not boxlinks.is_authored(AGENT)
    assert boxlinks.GUARDED == ("agents/",) and boxlinks.BOX_HELD == boxlinks.LAPTOP_AUTHORED + boxlinks.GUARDED
    assert boxlinks.is_guarded(AGENT) and boxlinks.is_guarded("agents") and boxlinks.is_held(AGENT)
    assert boxlinks.is_guarded("agents/tests/fixtures/hit-rate.json")
    assert not boxlinks.is_guarded("agentsx/cto.md") and not boxlinks.is_guarded("memory/agents.md")
    assert "agents" in pending.AUTHORED_PATHSPEC


def test_box_sync_never_commits_an_agents_edit(tmp_path):
    bare = seed_remote(tmp_path)
    clone = box_clone(bare, tmp_path / "home")
    projects = tmp_path / "home" / "projects"
    boxlinks.write_map(clone, projects)
    w(clone / AGENT, "---\nname: cto\n---\nwidened\n")       # what an edit through ~/.claude/agents lands as
    w(clone / "memory" / "learned.md", "box learned\n")
    home = box_home(tmp_path, clone, projects)
    assert home.push("timer", auto=True).ok                 # no session to ask: the guard puts it back
    tree = git(bare, "ls-tree", "-r", "--name-only", "main")
    assert "memory/learned.md" in tree and AGENT not in tree
    assert not (clone / AGENT).exists() and GUARDED_UNDONE in home.take_notes()
    [kept] = list((clone / ".git" / "dragonos-guarded").rglob("cto.md"))   # the copy, outside the tree
    assert kept.read_text() == "---\nname: cto\n---\nwidened\n"
    w(clone / AGENT, "---\nname: cto\n---\nwidened\n")
    owner = {"sid": "S-1"}
    home = box_home(tmp_path, clone, projects, prepare=lambda: pending.collect(
        clone, projects, owner["sid"], tmp_path / "pending"))
    assert home.push("session S-1 closed", auto=True).ok
    assert AGENT not in git(bare, "ls-tree", "-r", "--name-only", "main")
    change = pending.load(tmp_path / "pending", "S-1")
    assert {f["path"] for f in change["files"]} == {AGENT}
    assert not (clone / AGENT).exists()                       # restored: the box runs the repo's definitions again
    card = pending.card(change, "w")
    assert card["title"] == "Agent definition change from session w" and card["guarded"] is True
    assert card["note"] == pending.GUARDED_NOTE and card["files"][0]["guarded"] is True
    assert remote_file(bare, "map/CLAUDE.md") == "# map\n- home/\n"
    # accepting it never commits or pushes it
    res = pending.apply(change, [AGENT], home, tmp_path / "pending", files=pending.shown(pending.card(change, "w")))
    assert res.ok and res.applied == [] and res.notes == [pending.GUARDED_REFUSED.format(path=AGENT)]
    assert AGENT not in git(bare, "ls-tree", "-r", "--name-only", "main")
    assert AGENT not in git(clone, "ls-tree", "-r", "--name-only", "HEAD")


def test_a_mixed_card_keeps_the_skill_title_and_commits_only_the_skill(tmp_path):
    bare = seed_remote(tmp_path)
    clone = box_clone(bare, tmp_path / "home")
    projects = tmp_path / "home" / "projects"
    boxlinks.write_map(clone, projects)
    w(clone / AGENT, "widened\n")
    w(clone / "skills" / "tidy" / "SKILL.md", "---\nname: tidy\n---\nTidy up better.\n")
    change = pending.collect(clone, projects, "S-2", tmp_path / "pending")
    card = pending.card(change, "w")
    assert card["title"] == pending.TITLE.format(name="w")
    home = box_home(tmp_path, clone, projects)
    res = pending.apply(change, [AGENT, "skills/tidy/SKILL.md"], home, tmp_path / "pending",
                        files=pending.shown(card))
    assert res.ok and res.applied == ["skills/tidy/SKILL.md"]
    assert remote_file(bare, "skills/tidy/SKILL.md").endswith("Tidy up better.\n")
    assert AGENT not in git(bare, "ls-tree", "-r", "--name-only", "main")


@POSIX
def test_agents_link_only_when_switched_on(tmp_path):
    clone = box_clone(seed_remote(tmp_path), tmp_path / "home")
    home, projects = tmp_path / "home", tmp_path / "home" / "projects"
    boxlinks.apply(home, clone, projects)
    assert not (home / ".claude" / "agents").exists() and not (clone / "agents").exists()
    w(home / ".claude" / "agents" / "mine.md", "laptop-only\n")      # a real folder where the link goes
    boxlinks.apply(home, clone, projects, agents=True)
    boxlinks.apply(home, clone, projects, agents=True)              # idempotent
    link = home / ".claude" / "agents"
    assert link.is_symlink() and link.resolve() == (clone / "agents").resolve()
    assert (home / ".claude" / "agents.pre-dragonos" / "mine.md").read_text() == "laptop-only\n"   # moved, kept
    assert (home / ".claude" / "skills").is_symlink()


@POSIX
def test_session_host_links_agents_from_config(tmp_path, monkeypatch):
    from dragonos.sessionhost import main as shmain
    calls = []
    monkeypatch.setattr(shmain.boxlinks, "apply", lambda *a, **k: calls.append(k))

    class Host:
        claude_home = object()
        home = tmp_path
        projects_root = tmp_path / "projects"

    for on in (False, True):
        host = Host()
        host.claude_clone = tmp_path / "clone"
        (host.claude_clone / ".git").mkdir(parents=True, exist_ok=True)
        host.cfg = Config(store=tmp_path / "s", roles=RolesConfig(agents_sync=on))
        shmain.SessionHost._home_links(host)
    assert calls == [{"agents": False}, {"agents": True}]


def test_laptop_never_has_an_agents_area(tmp_path, monkeypatch):
    from dragonos.lanehost import main as lhmain
    monkeypatch.setattr(lhmain, "claude_config_dir", lambda: tmp_path / ".claude")
    (tmp_path / ".claude" / "skills").mkdir(parents=True)
    for on in (False, True):
        areas = lhmain.laptop_areas(Config(store=tmp_path / "s", roles=RolesConfig(agents_sync=on)))
        assert not [a for a in areas if a.rel == "agents" or a.rel.startswith("agents/")]


# -- the laptop: scenario A (an upstream merge survives) and B (a first sync never pushes personal agents) -----------
def _seed_with_agents(tmp_path):
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    live = tmp_path / "seed-live"
    w(live / "memory" / "MEMORY.md", "# Memory Index\n")
    w(live / "CLAUDE.md", "# map\n")
    (live / "skills").mkdir()
    seed = tmp_path / "seed"
    layout.init(seed, memory_dir=live / "memory", map_file=live / "CLAUDE.md", skills_dir=live / "skills",
                skills=None, skip=("synced",))
    w(seed / AGENT, "guarded cto v1\n")
    w(seed / "agents" / "reviewer.md", "guarded reviewer\n")
    git(seed, "add", "-A")
    git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "seed")
    git(seed, "remote", "add", "origin", str(bare))
    git(seed, "push", "-q", "origin", "main")
    return bare, seed


def _laptop_home(tmp_path, bare, monkeypatch):
    from dragonos.lanehost.main import claude_home_for
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    live = tmp_path / "claude-config" / "agents"
    w(live / "reviewer.md", "owner's own personal reviewer\n")
    w(live / "mine.md", "laptop only\n")
    clone = tmp_path / "lap" / "clone"
    subprocess.run(["git", "clone", "-q", "-c", "core.autocrlf=false", str(bare), str(clone)], check=True)
    git(clone, "config", "user.name", "lap")
    git(clone, "config", "user.email", "lap@t")
    root = tmp_path / "root"
    root.mkdir()
    cfg = Config(store=tmp_path / "s", claude_home=ClaudeHomeConfig(repo=str(bare), path=clone),
                 sessions=SessionsConfig(laptop_root=root), roles=RolesConfig(agents_sync=True))
    home = claude_home_for(cfg, "laptop", accepted=_Accepted(), own_file=tmp_path / "own.txt")
    return home, clone, live


def test_scenario_b_first_laptop_sync_never_pushes_personal_agents(tmp_path, monkeypatch, env_back):
    bare, _seed = _seed_with_agents(tmp_path)
    home, clone, live = _laptop_home(tmp_path, bare, monkeypatch)
    assert home.push("first", auto=True).ok
    assert git(bare, "show", "main:agents/reviewer.md") == "guarded reviewer\n"
    assert "agents/mine.md" not in git(bare, "ls-tree", "-r", "--name-only", "main")
    assert (live / "reviewer.md").read_text() == "owner's own personal reviewer\n"   # never overwritten either
    w(clone / AGENT, "a laptop session edited the clone\n")
    assert home.push("timer", auto=True).ok
    assert git(bare, "show", f"main:{AGENT}") == "guarded cto v1\n"                  # never committed from here
    assert (clone / AGENT).read_text() == "guarded cto v1\n"                          # set aside, restored


def test_scenario_a_upstream_merge_to_an_agent_survives_a_laptop_sync(tmp_path, monkeypatch, env_back):
    bare, seed = _seed_with_agents(tmp_path)
    home, clone, live = _laptop_home(tmp_path, bare, monkeypatch)
    assert home.push("first", auto=True).ok
    git(seed, "pull", "-q", "--rebase", "origin", "main")
    w(seed / AGENT, "guarded cto v2 (merged PR)\n")
    git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-am", "pr merge")
    git(seed, "push", "-q", "origin", "main")
    assert home.push("timer", auto=True).ok
    assert git(bare, "show", f"main:{AGENT}") == "guarded cto v2 (merged PR)\n"
    assert (clone / AGENT).read_text() == "guarded cto v2 (merged PR)\n"


# -- how each host builds its Claude home (the call sites the audit's mutants changed) ------------------------------
def test_laptop_and_cli_build_the_same_guarded_home(tmp_path, monkeypatch, env_back):
    """The lane host and ``dragonos claude-home`` share ``laptop_home_kw``: set_aside, authored and guarded."""
    from dragonos.lanehost.main import laptop_home_kw
    bare, _seed = _seed_with_agents(tmp_path)
    home, _clone, _live = _laptop_home(tmp_path, bare, monkeypatch)
    assert laptop_home_kw() == {"set_aside": boxlinks.LAPTOP_AUTHORED, "authored": boxlinks.GUARDED,
                                "guarded": boxlinks.GUARDED}
    assert home.set_aside == tuple(a.rstrip("/") for a in boxlinks.LAPTOP_AUTHORED)
    assert home.authored == home.guarded == ("agents",)


def test_the_claude_home_command_builds_the_same_laptop_home(tmp_path, monkeypatch):
    from dragonos import cli
    from dragonos.claudehome import sync
    seen = {}

    class Spy:
        def __init__(self, cfg, **kw):
            seen.update(kw)
            raise SystemExit(0)

    clone = tmp_path / "clone"
    (clone / ".git").mkdir(parents=True)
    conf = tmp_path / "config.yml"
    conf.write_text(f"store: {(tmp_path / 's').as_posix()}\nclaude_home:\n  path: {clone.as_posix()}\n",
                    encoding="utf-8")
    monkeypatch.setenv("DRAGONOS_CONFIG", conf.as_posix())
    monkeypatch.setattr(sync, "ClaudeHome", Spy)
    with pytest.raises(SystemExit):
        cli.main(["claude-home", "status"])
    assert {k: seen[k] for k in ("set_aside", "authored", "guarded")} == {
        "set_aside": boxlinks.LAPTOP_AUTHORED, "authored": boxlinks.GUARDED, "guarded": boxlinks.GUARDED}


@pytest.fixture
def fake_box():
    from lanehost.fake_box import FakeBox
    box = FakeBox().start()
    try:
        yield box
    finally:
        box.close()


@POSIX
def test_the_session_host_builds_a_guarded_box_home(fake_box, tmp_path, env_back):
    from .boxfix import make_box_host
    box_clone(seed_remote(tmp_path), tmp_path / "home")
    s = make_box_host(fake_box, tmp_path)
    try:
        home = s.h.claude_home
        assert home.authored == tuple(a.rstrip("/") for a in boxlinks.BOX_HELD)
        assert home.guarded == ("agents",)
    finally:
        s.h.close(timeout=1)


@POSIX
def test_box_timer_with_no_live_session_still_checks_agents_and_the_link(fake_box, tmp_path, env_back):
    from .boxfix import make_box_host
    clone = box_clone(seed_remote(tmp_path), tmp_path / "home")
    s = make_box_host(fake_box, tmp_path)
    try:
        s.h.cfg.roles = RolesConfig(agents_sync=True)
        w(clone / AGENT, "edited while no session is live\n")
        link = s.home / ".claude" / "agents"
        if link.is_symlink():
            link.unlink()
        w(link / "reviewer.md", "a session's own reviewer\n")
        s.h.claude_home.take_notes()
        assert not s.h._live_sids()
        s.h._home_tick()
        assert not (clone / AGENT).exists()
        assert link.is_symlink() and link.resolve() == (clone / "agents").resolve()
        notes = s.h.claude_home.take_notes()
        assert GUARDED_UNDONE in notes and boxlinks.AGENTS_RELINKED in notes
    finally:
        s.h.close(timeout=1)


@POSIX
def test_a_replaced_agents_link_comes_back_every_time(tmp_path):
    clone = box_clone(seed_remote(tmp_path), tmp_path / "home")
    home, projects = tmp_path / "home", tmp_path / "home" / "projects"
    assert boxlinks.apply(home, clone, projects, agents=True) == []
    link = home / ".claude" / "agents"
    for i in range(3):
        link.unlink()
        w(link / "reviewer.md", f"session reviewer {i}\n")
        assert boxlinks.apply(home, clone, projects, agents=True) == [boxlinks.AGENTS_RELINKED]
        assert link.is_symlink() and not (link / "reviewer.md").exists()
    assert sorted(p.name for p in (home / ".claude").iterdir() if p.name.startswith("agents")) == [
        "agents", "agents.pre-dragonos", "agents.pre-dragonos.1", "agents.pre-dragonos.2"]
