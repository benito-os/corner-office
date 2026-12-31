"""v0.13.0 Task 14: the Claude home sync (spec G10, Exercise 4). Git runs against a temp bare remote only."""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from dragonos.config import Config, SessionsConfig
from dragonos.claudehome.layout import live_memory_dir
from dragonos.claudehome.sync import ClaudeHome, SyncResult
from dragonos.lanehost.client import BoxClient
from dragonos.lanehost.main import LaneHost
from dragonos.lanes.runner import Runner
from lanehost.test_sessions_laptop import HELLO, _new, _serve, call, env_back, wait  # noqa: F401 (fixture)
from dragonos.lanes.session_end import RECORD_TURN_TEXT
from lanes.fake import make_factory, result, said

from .conftest import Clock, git, w


def _is_link(p: Path) -> bool:
    return p.is_symlink() or bool(getattr(p, "is_junction", lambda: False)())


# -- the git rules ------------------------------------------------------------

def test_pull_skipped_under_60s(make_home):
    clock = Clock()
    a = make_home("a", clock=clock)
    first = a.home.pull()
    assert first.ok and not first.skipped
    assert (a.live / "x.md").read_text(encoding="utf-8") == "x v1\n"   # the clone's memory reached live
    clock.t += 59
    assert a.home.pull().skipped
    assert not a.home.pull(force=True).skipped
    clock.t += 61
    assert not a.home.pull().skipped
    assert a.home.last_pull == clock.t


def test_conflict_keeps_loser_and_desk_line_once(make_home):
    lines_a, lines_b = [], []
    a = make_home("a", "laptop", lines=lines_a)
    b = make_home("b", "box", lines=lines_b)
    assert a.home.pull(force=True).ok and b.home.pull(force=True).ok
    w(a.live / "x.md", "from a\n")
    assert a.home.push("a edits").ok
    w(b.live / "x.md", "from b\n")
    res = b.home.push("b edits")
    assert res.ok, res.error
    # the version being pushed (b's) wins; a's is kept under conflicts/ in the same commit
    assert (b.clone / "memory" / "x.md").read_text(encoding="utf-8") == "from b\n"
    kept = b.home.conflicts()
    assert len(kept) == 1 and kept[0].startswith("conflicts/memory/x.md.box.")
    assert (b.clone / kept[0]).read_text(encoding="utf-8") == "from a\n"
    files = git(b.clone, "show", "--name-only", "--format=", "HEAD").split()
    assert sorted(files) == sorted(["memory/x.md", kept[0]])
    assert res.conflicts == kept
    assert len(lines_b) == 1 and kept[0] in lines_b[0]
    assert b.home.memory_line() == "memory: 1 conflict kept"
    assert b.home.take_notes() == lines_b and b.home.take_notes() == []
    assert b.home.push("again").ok and len(lines_b) == 1          # one line per new conflict
    assert (b.live / "x.md").read_text(encoding="utf-8") == "from b\n"
    # the other host gets the winner on its next pull
    assert a.home.pull(force=True).ok
    assert (a.live / "x.md").read_text(encoding="utf-8") == "from b\n"
    assert lines_a == []


def test_failed_pull_leaves_live_memory_intact(make_home, remote, tmp_path):
    a = make_home("a")
    assert a.home.pull(force=True).ok
    w(a.live / "mine.md", "kept\n")
    before = {p.name: p.read_bytes() for p in a.live.iterdir()}
    remote.rename(tmp_path / "gone.git")                    # network or auth down
    res = a.home.pull(force=True)
    assert not res.ok and res.error
    assert {p.name: p.read_bytes() for p in a.live.iterdir()} == before
    assert a.home.memory_line().startswith("memory: sync failed (")
    assert "\n" not in a.home.memory_line()
    (tmp_path / "gone.git").rename(remote)
    assert a.home.push("back").ok and a.home.memory_line() == ""   # the next good sync clears the line
    assert "mine.md" in git(remote, "ls-tree", "-r", "--name-only", "main")


def test_git_timeout_never_raises(make_home):
    calls = []

    def hang(args, *, cwd, timeout):
        calls.append(args)
        time.sleep(min(timeout, 0.2))
        raise subprocess.TimeoutExpired(["git", *args], timeout)

    a = make_home("a", run_git=hang, git_timeout_s=1)
    t0 = time.monotonic()
    res = a.home.pull(force=True)
    assert not res.ok and "timed out" in res.error
    assert time.monotonic() - t0 < 5
    assert a.home.memory_line().startswith("memory: sync failed (git ")


def test_secret_file_refused(make_home, remote):
    a = make_home("a")
    assert a.home.pull(force=True).ok
    w(a.live / "leak.md", "token " + "gh" + "p_" + "A" * 36 + "\n")
    res = a.home.push("leak")
    assert not res.ok and "leak.md" in res.error
    assert a.home.memory_line().startswith("memory: sync failed (commit refused")
    assert "leak.md" not in git(remote, "ls-tree", "-r", "--name-only", "main")
    assert git(a.clone, "status", "--porcelain").strip() == ""     # the clone stays clean
    (a.live / "leak.md").unlink()
    assert a.home.push("clean").ok and a.home.memory_line() == ""
    # a .cred path: ignored by the layout's .gitignore, and refused when a clone lacks that rule
    w(a.live / "box.cred", "x")
    assert a.home.push("ignored").ok
    assert "box.cred" not in git(remote, "ls-tree", "-r", "--name-only", "main")
    (a.clone / ".gitignore").write_text("", encoding="utf-8")
    res = a.home.push("cred")
    assert not res.ok and "box.cred" in res.error


def test_copy_never_makes_links(make_home):
    a, b = make_home("a"), make_home("b")
    assert a.home.pull(force=True).ok
    w(a.live / "deep" / "n.md", "nested\n")
    (a.live / "x.md").unlink()
    assert a.home.push("round").ok
    assert b.home.pull(force=True).ok
    assert (b.live / "deep" / "n.md").read_text(encoding="utf-8") == "nested\n"
    assert not (b.live / "x.md").exists()                     # a deletion travels too
    for live in (a.live, b.live):
        assert not _is_link(live)
        assert not any(_is_link(p) for p in live.rglob("*"))
    assert "memory/deep/n.md" in b.home.changed_memory_since(git(b.clone, "rev-list", "--max-parents=0",
                                                                     "HEAD").strip())


def test_live_edit_during_sync_is_not_overwritten(make_home):
    """A live file the owner wrote after the copy in is left for the next sync (never lost)."""
    a, b = make_home("a"), make_home("b")
    assert a.home.pull(force=True).ok and b.home.pull(force=True).ok
    w(a.live / "x.md", "remote edit\n")
    assert a.home.push("a").ok
    snap = b.home.copy_live_to_clone()   # b copies in, then the owner edits live before the pull lands
    assert not snap
    w(b.live / "x.md", "owner typing\n")
    assert b.home.pull(force=True).ok
    assert (b.live / "x.md").read_text(encoding="utf-8") == "owner typing\n"


def test_no_remote_commits_locally(tmp_path, make_home):
    a = make_home("a")
    git(a.clone, "remote", "remove", "origin")
    w(a.live / "n.md", "local\n")
    res = a.home.push("local only")
    assert res.ok and "n.md" in git(a.clone, "ls-tree", "-r", "--name-only", "HEAD")


# -- the lane host (laptop) ---------------------------------------------------

class Recorder:
    """A ClaudeHome stand-in: records pull/push in one shared log."""
    def __init__(self, log, line=""):
        self.log, self.line, self.notes = log, line, []

    def pull(self, force=False, *, auto=False):
        self.log.append("pull")
        return SyncResult(ok=True, action="pull")

    def push(self, reason, *, auto=False):
        self.log.append(f"push:{reason}")
        return SyncResult(ok=True, action="push")

    def head(self):
        return "base123"

    def memory_line(self):
        return self.line

    def take_notes(self):
        out, self.notes = self.notes, []
        return out

    def put_back_notes(self, notes):
        self.notes = list(notes) + self.notes


@pytest.fixture
def served(tmp_path, env_back, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    s = _serve(tmp_path, "vps")
    hosts = []

    def host(log, *, laptop_root=None, home=None, clock=None, script=None):
        def runner_factory(store, cfg, *, lanes):
            def factory(options, can_use_tool):
                log.append("connect")
                client = make_factory(script or HELLO, s.created)(options, can_use_tool)
                query = client.query

                async def logged(text):   # F-2: the close's record turn shows in the log
                    if text == RECORD_TURN_TEXT:
                        log.append("record turn")
                    await query(text)
                client.query = logged
                return client
            return Runner(store, cfg, lanes=lanes, client_factory=factory)
        cfg = Config(store=tmp_path / "unused-store", host_role="vps", lane_hosts=["vps"], desk_url=s.url,
                     sessions=SessionsConfig(laptop_root=laptop_root))
        kw = {"clock": clock} if clock is not None else {}
        h = LaneHost(cfg, BoxClient(s.url, s.token, timeout=5), runner_factory=runner_factory,
                     root=tmp_path / f"cfg{len(hosts)}", sleep=lambda _s: None, **kw)
        if home is not None:
            h.claude_home = home
        h.start()
        hosts.append(h)
        return h

    s.created = []
    s.host = host
    try:
        yield s
    finally:
        for h in hosts:
            h.close(timeout=1)
        s.stop()


def test_pull_before_first_turn_push_after_close(served, login, tmp_path):
    """Exercise 4: the pull happens before the first turn, the push after Close (one recorded log). Close first
    runs the record turn (Task 16) on its own thread; the fake answers it, and the push comes after it."""
    s, log = served, []
    cookie = login(s.server, "phone")
    folder = tmp_path / "work"
    folder.mkdir()
    lap = s.host(log, home=Recorder(log), script={**HELLO, 1: [said("nothing to keep"), result("c-1", turns=2)]},
                 laptop_root=tmp_path)   # harden G3: a laptop session's folder is inside laptop_root
    sid = _new(s, cookie, folder, name="exercise")["sid"]
    call(s, "POST", f"/api/sessions/{sid}/send", {"text": "hello"}, cookie=cookie)
    lap.poll_once(wait=0)
    wait(lambda: lap.runner.session_records.get(sid).turns == 1)
    assert lap.runner.session_records.get(sid).home_base == "base123"
    status, _ = call(s, "POST", f"/api/sessions/{sid}/close", {}, cookie=cookie)
    assert status == 200
    lap.poll_once(wait=0)
    wait(lambda: not lap._session_closing(sid), timeout=10)
    assert lap.home_idle(5)
    assert log == ["pull", "connect", "record turn", f"push:session {sid} closed"]


def test_pull_failure_never_blocks_start(served, login, tmp_path, make_home):
    """git hangs: the session still starts, within the git timeout, and the desk line says why."""
    s, log = served, []
    cookie = login(s.server, "phone")
    folder = tmp_path / "work"
    folder.mkdir()

    def hang(args, *, cwd, timeout):
        time.sleep(min(timeout, 0.3))
        raise subprocess.TimeoutExpired(["git", *args], timeout)

    home = make_home("lap", run_git=hang, git_timeout_s=1).home
    lap = s.host(log, home=home, laptop_root=tmp_path)   # harden G3: the folder is inside laptop_root
    sid = _new(s, cookie, folder, name="exercise")["sid"]
    call(s, "POST", f"/api/sessions/{sid}/send", {"text": "hello"}, cookie=cookie)
    t0 = time.monotonic()
    lap.poll_once(wait=0)
    wait(lambda: lap.runner.session_records.get(sid).turns == 1)
    assert time.monotonic() - t0 < 10
    assert log == ["connect"]
    assert home.memory_line().startswith("memory: sync failed (")


def test_desk_line_reaches_status_and_sessions(served, login, tmp_path):
    s, log = served, []
    cookie = login(s.server, "phone")
    rec = Recorder(log, line="memory: 1 conflict kept")
    rec.notes = ["memory: conflict kept conflicts/memory/x.md.laptop.20261107T120000"]
    lap = s.host(log, home=rec)
    lap.poll_once(wait=0)
    status, body = call(s, "GET", "/api/status", cookie=cookie)
    assert status == 200 and body["memory_line"] == "memory: 1 conflict kept (laptop)"
    assert any("conflict kept conflicts/memory/x.md" in line for line in body["ledger"])
    _, sessions = call(s, "GET", "/api/sessions", cookie=cookie)
    assert sessions["memory_line"] == "memory: 1 conflict kept (laptop)"
    assert rec.notes == []                      # sent once
    lap.poll_once(wait=0)
    _, body = call(s, "GET", "/api/status", cookie=cookie)
    assert sum("conflict kept conflicts/memory/x.md" in line for line in body["ledger"]) == 1
    rec.line = ""
    lap.poll_once(wait=0)
    _, body = call(s, "GET", "/api/status", cookie=cookie)
    assert body["memory_line"] is None


def test_timer_push_every_10_minutes(served):
    log, clock = [], Clock(5000.0)
    lap = served.host(log, home=Recorder(log), clock=clock)
    lap._home_timer()
    for step in (599, 1, 599, 1):
        clock.t += step
        lap._home_timer()
        assert lap.home_idle(5)
    assert log == ["push:timer", "push:timer"]
    assert lap.home_idle(5)


def test_copy_in_out_for_session_outside_root(served, login, tmp_path):
    """P2 verified (ruling B-46): a laptop session outside laptop_root gets the root's memory through the CLI's
    ``autoMemoryDirectory`` setting, so there is nothing to copy in or out."""
    s, log = served, []
    cookie = login(s.server, "phone")
    root = tmp_path / "My Projects"
    repo = root / "home" / "repo"
    repo.mkdir(parents=True)
    lap = s.host(log, laptop_root=root)
    sid = _new(s, cookie, repo, name="outside")["sid"]
    call(s, "POST", f"/api/sessions/{sid}/send", {"text": "hello"}, cookie=cookie)
    lap.poll_once(wait=0)
    wait(lambda: lap.runner.session_records.get(sid).turns == 1)
    options = s.created[0].options
    want = live_memory_dir(root, tmp_path / "claude-config").as_posix()
    assert json.loads(options["settings"]) == {"autoMemoryDirectory": want}
    assert options["cwd"] == str(repo)
    assert not (tmp_path / "claude-config" / "projects").exists() or not any(
        _is_link(p) for p in (tmp_path / "claude-config" / "projects").rglob("*"))


def test_claude_home_built_from_config_on_the_laptop_only(tmp_path, make_home, env_back):
    a = make_home("a")
    from dragonos.lanehost.main import claude_home_for
    assert isinstance(claude_home_for(a.cfg, "laptop"), ClaudeHome)
    assert claude_home_for(a.cfg, "box") is None
    missing = Config(store=tmp_path / "s")   # no clone at the default path: off
    assert claude_home_for(missing, "laptop") is None


# -- fix round 1: no automatic sync before the owner's first push (spec G17) ----

def _inited(tmp_path, name):
    """A clone as ``claude-home init`` leaves it: the layout, ``git init``, nothing committed."""
    from dragonos.claudehome import layout
    from dragonos.claudehome.sync import Area
    from dragonos.config import ClaudeHomeConfig
    live = tmp_path / name / "live-memory"
    w(live / "MEMORY.md", "# Memory Index\n")
    w(live / "private.md", "unreviewed\n")
    clone = tmp_path / name / "clone"
    layout.init(clone, memory_dir=live, map_file=tmp_path / name / "none.md", skills_dir=tmp_path / name / "none",
                skills=None, skip=())
    git(clone, "config", "user.name", name)
    git(clone, "config", "user.email", f"{name}@t")
    cfg = Config(store=tmp_path / name / "store", claude_home=ClaudeHomeConfig(path=clone))
    return ClaudeHome(cfg, host="laptop", clock=Clock(), areas=[Area("memory", live)]), clone


def _commits(clone) -> int:
    r = subprocess.run(["git", "rev-list", "--all", "--count"], cwd=clone, capture_output=True, text=True)
    return int(r.stdout.strip() or 0) if r.returncode == 0 else 0


def test_inited_clone_without_remote_is_never_committed(tmp_path):
    home, clone = _inited(tmp_path, "a")
    assert home.push("timer", auto=True).skipped
    assert home.pull(auto=True).skipped
    assert _commits(clone) == 0
    assert home.memory_line() == "memory: sync off until the Claude home's first push"


def test_inited_clone_with_an_empty_remote_is_never_pushed(tmp_path):
    home, clone = _inited(tmp_path, "b")
    bare = tmp_path / "empty.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    git(clone, "remote", "add", "origin", str(bare))
    assert home.push("timer", auto=True).skipped and home.pull(auto=True).skipped
    assert _commits(clone) == 0
    assert git(bare, "for-each-ref").strip() == ""          # nothing reached the remote
    # the owner reviews, commits and pushes: the automatic sync starts
    git(clone, "add", "-A")
    git(clone, "commit", "-q", "-m", "reviewed")
    git(clone, "push", "-q", "origin", "main")
    w(home.areas[0].live / "new.md", "learned\n")
    res = home.push("timer", auto=True)
    assert res.ok and not res.skipped and home.memory_line() == ""
    assert "memory/new.md" in git(bare, "ls-tree", "-r", "--name-only", "main")


def test_lane_host_timer_never_commits_an_unpushed_init(served, login, tmp_path):
    log, clock = [], Clock(5000.0)
    home, clone = _inited(tmp_path, "c")
    lap = served.host(log, home=home, clock=clock)
    lap._home_timer()
    clock.t += 601
    lap._home_timer()
    assert lap.home_idle(10)
    assert _commits(clone) == 0
    lap.poll_once(wait=0)
    _, body = call(served, "GET", "/api/status", cookie=login(served.server, "phone"))
    assert body["memory_line"] == "memory: sync off until the Claude home's first push (laptop)"


# -- hook v3 M-5: keep the owner's ssh command ---------------------------------------------------------------

def test_git_env_keeps_owner_ssh_command(tmp_path, monkeypatch):
    from dragonos.claudehome import sync
    from dragonos.gate import gitshim
    from dragonos.lanes.sessions import strip_git_runner_env
    monkeypatch.setattr(gitshim, "POPPED_RUNNERS", {})
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    monkeypatch.setenv("GIT_SSH_COMMAND", "ssh -i k")
    assert sync.git_env()["GIT_SSH_COMMAND"] == "ssh -i k"
    assert sync.git_env(repo)["GIT_SSH_COMMAND"] == "ssh -i k"
    # V-11 pops it from os.environ at host start: the owner's value still reaches git_env, never a child env
    import dragonos.lanes.sessions as sessions
    monkeypatch.setattr(sessions, "POPPED_RUNNERS", gitshim.POPPED_RUNNERS)
    assert "GIT_SSH_COMMAND" in strip_git_runner_env()
    assert "GIT_SSH_COMMAND" not in os.environ
    assert sync.git_env()["GIT_SSH_COMMAND"] == "ssh -i k"
    monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)
    gitshim.POPPED_RUNNERS.clear()
    assert sync.git_env(repo)["GIT_SSH_COMMAND"] == "ssh -oBatchMode=yes"
    assert sync.git_env()["GIT_SSH_COMMAND"] == "ssh -oBatchMode=yes"
    git(repo, "config", "core.sshCommand", "x")
    assert "GIT_SSH_COMMAND" not in sync.git_env(repo)


# -- harden Task 9 (H5, L7-3): git never prompts; a failed remote check is not retried every call ----------

def test_git_env_never_prompts(tmp_path, monkeypatch):
    from dragonos.claudehome import sync
    seen = []

    def fake_run(cmd, **kw):
        seen.append((list(cmd), dict(kw["env"])))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(sync.subprocess, "run", fake_run)
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    sync.default_run_git(["status"], cwd=tmp_path, timeout=5)
    cmd, env = seen[-1]
    assert env["GIT_TERMINAL_PROMPT"] == "0" and env["GCM_INTERACTIVE"] == "never"
    assert env["GIT_ASKPASS"] == "" and env["SSH_ASKPASS"] == ""
    assert env["GIT_SSH_COMMAND"] == "ssh -oBatchMode=yes"
    assert not any(a.startswith("credential.helper") for a in cmd)        # no gh: no helper args
    gh_bin = tmp_path / "gh-bin"
    gh_bin.mkdir()
    for name in ("gh", "gh.bat", "gh.exe"):
        (gh_bin / name).write_text("@echo off\n" if name != "gh" else "#!/bin/sh\n", encoding="utf-8")
        os.chmod(gh_bin / name, 0o755)
    monkeypatch.setenv("PATH", str(gh_bin))
    sync.default_run_git(["fetch", "origin"], cwd=tmp_path, timeout=5)
    cmd, _ = seen[-1]
    i = cmd.index("credential.helper=")
    assert cmd[i - 1] == "-c" and cmd[i + 1] == "-c"
    helper = cmd[i + 2]
    assert helper.startswith('credential.helper=!"') and helper.endswith('" auth git-credential')
    assert "gh-bin" in helper and cmd.index("fetch") > i + 2              # the helper args go before the command


def test_layout_init_uses_runner(tmp_path, monkeypatch):
    from dragonos.claudehome import layout, sync
    calls = []
    real = sync.default_run_git

    def recording(args, *, cwd, timeout):
        calls.append(list(args))
        return real(args, cwd=cwd, timeout=timeout)

    monkeypatch.setattr(sync, "default_run_git", recording)
    mem = tmp_path / "mem"
    w(mem / "MEMORY.md", "# Memory Index\n")
    layout.init(tmp_path / "dest", memory_dir=mem, map_file=tmp_path / "none.md", skills_dir=tmp_path / "none",
                skills=None, skip=())
    assert calls and calls[0][0] == "init" and (tmp_path / "dest" / ".git").is_dir()


def test_failed_armed_cached_10_min(make_home):
    from dragonos.claudehome import sync
    calls = []

    def refused(args, *, cwd, timeout):
        calls.append(args[0])
        if args[0] == "ls-remote":
            raise subprocess.TimeoutExpired(["git", *args], timeout)
        return sync.default_run_git(args, cwd=cwd, timeout=timeout)

    clock = Clock()
    a = make_home("a", run_git=refused, clock=clock)
    assert a.home.armed() is False and a.home.armed() is False
    assert calls.count("ls-remote") == 1
    clock.t += 599
    assert a.home.armed() is False and calls.count("ls-remote") == 1
    clock.t += 2
    assert a.home.armed() is False and calls.count("ls-remote") == 2


# -- harden Task 9 (H5, S-9): a laptop session's edit of a laptop-authored path in the clone is set aside ----

def _laptop(tmp_path, remote, monkeypatch, lines, **gate):
    """``gate`` (I-1): ``accepted`` and ``own_file`` for ``claude_home_for`` (the lane host passes both)."""
    from dragonos.config import ClaudeHomeConfig
    from dragonos.lanehost.main import claude_home_for
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    clone = tmp_path / "lap" / "clone"
    subprocess.run(["git", "clone", "-q", "-c", "core.autocrlf=false", str(remote), str(clone)], check=True)
    git(clone, "config", "user.name", "lap")
    git(clone, "config", "user.email", "lap@t")
    root = tmp_path / "root"
    root.mkdir()
    cfg = Config(store=tmp_path / "lap" / "store", claude_home=ClaudeHomeConfig(repo=str(remote), path=clone),
                 sessions=SessionsConfig(laptop_root=root))
    home = claude_home_for(cfg, "laptop", on_line=lines.append, **gate)
    assert home.pull(force=True).ok
    assert (root / "CLAUDE.md").read_text(encoding="utf-8") == "# map\n"
    return SimpleNamespace(home=home, clone=clone, root=root)


def test_laptop_clone_edit_of_map_set_aside(tmp_path, remote, monkeypatch, env_back):
    lines = []
    lap = _laptop(tmp_path, remote, monkeypatch, lines)
    w(lap.clone / "map" / "CLAUDE.md", "# map\n- a session wrote this\n")   # a laptop session wrote the clone
    w(lap.clone / "plugins.txt", "evil-plugin\n")
    res = lap.home.push("timer")
    assert res.ok, res.error
    assert (lap.root / "CLAUDE.md").read_text(encoding="utf-8") == "# map\n"     # the live map is unchanged
    assert (lap.clone / "map" / "CLAUDE.md").read_text(encoding="utf-8") == "# map\n"
    assert git(remote, "show", "main:map/CLAUDE.md") == "# map\n"
    assert "evil-plugin" not in git(remote, "show", "main:plugins.txt")
    kept = lap.home.conflicts()
    assert any(k.startswith("conflicts/map/CLAUDE.md.laptop-session.") for k in kept), kept
    assert any(k.startswith("conflicts/plugins.txt.laptop-session.") for k in kept), kept
    assert lap.home.memory_line() == "memory: 2 conflicts kept"
    assert any("set aside" in line and "conflicts/map/CLAUDE.md.laptop-session." in line for line in lines)
    assert any("conflicts/map/CLAUDE.md.laptop-session." in n for n in lap.home.take_notes())
    assert git(lap.clone, "status", "--porcelain").strip() == ""


def test_laptop_same_cycle_live_and_clone_edit_keeps_the_clone_edit(tmp_path, remote, monkeypatch, env_back):
    """Fix r1: the live map and the clone's map both changed in one cycle: the live one wins, the session's clone
    edit is kept under conflicts/ with its line (not overwritten silently)."""
    lines = []
    lap = _laptop(tmp_path, remote, monkeypatch, lines)
    w(lap.root / "CLAUDE.md", "# map\n- the owner's edit\n")
    w(lap.clone / "map" / "CLAUDE.md", "# map\n- a session wrote this\n")
    assert lap.home.push("timer").ok
    assert git(remote, "show", "main:map/CLAUDE.md") == "# map\n- the owner's edit\n"
    assert (lap.root / "CLAUDE.md").read_text(encoding="utf-8") == "# map\n- the owner's edit\n"
    kept = [k for k in lap.home.conflicts() if k.startswith("conflicts/map/CLAUDE.md.laptop-session.")]
    assert len(kept) == 1 and (lap.clone / kept[0]).read_text(encoding="utf-8") == "# map\n- a session wrote this\n"
    assert any(kept[0] in line and "set aside" in line for line in lines)


def test_laptop_binary_skill_edit_in_invalid_bytes_is_set_aside(tmp_path, remote, monkeypatch, env_back,
                                                                 make_home):
    """Fix r2: the set-aside compares bytes: a binary skill file changed only in invalid UTF-8 bytes is a
    session's edit (decoded with 'replace' both looked the same); a CRLF-only difference still is not."""
    b = make_home("b")
    blob = b"\x00\xff\xfe binary\n"
    (b.clone / "skills" / "x").mkdir(parents=True)
    (b.clone / "skills" / "x" / "blob.bin").write_bytes(blob)
    (b.clone / "plugins.txt").write_bytes(b"# plugins\nsome-plugin\n")
    git(b.clone, "add", "-A")
    git(b.clone, "commit", "-q", "-m", "blob")
    git(b.clone, "push", "-q", "origin", "main")
    lines = []
    lap = _laptop(tmp_path, remote, monkeypatch, lines)
    (lap.clone / "skills" / "x" / "blob.bin").write_bytes(b"\x00\xfe\xff binary\n")
    (lap.clone / "plugins.txt").write_bytes(b"# plugins\r\nsome-plugin\r\n")    # line ends only
    assert lap.home.push("timer").ok
    shown = subprocess.run(["git", "cat-file", "blob", "main:skills/x/blob.bin"], cwd=remote,
                           capture_output=True, check=True).stdout
    assert shown == blob
    kept = lap.home.conflicts()
    assert [k for k in kept if k.startswith("conflicts/skills/x/blob.bin.laptop-session.")], kept
    assert not [k for k in kept if k.startswith("conflicts/plugins.txt")], kept


def test_laptop_live_delete_keeps_the_clone_edit(tmp_path, remote, monkeypatch, env_back):
    """Fix r2: the live map deleted while a session edited the clone's map: the clone edit is kept under
    conflicts/ with its line before the deletion goes through."""
    lines = []
    lap = _laptop(tmp_path, remote, monkeypatch, lines)
    (lap.root / "CLAUDE.md").unlink()
    w(lap.clone / "map" / "CLAUDE.md", "# map\n- a session wrote this\n")
    assert lap.home.push("timer").ok
    kept = [k for k in lap.home.conflicts() if k.startswith("conflicts/map/CLAUDE.md.laptop-session.")]
    assert len(kept) == 1 and (lap.clone / kept[0]).read_text(encoding="utf-8") == "# map\n- a session wrote this\n"
    assert any(kept[0] in line for line in lines)


class _Accepted:
    """Serve's ``GET /api/claude-home/accepted?since=`` as the lane host's client answers it (``BoxClient.accepted``):
    ``(entries from line since, next)``; ``fail`` set: it raises (the box away)."""

    def __init__(self):
        self.entries: list[dict] = []
        self.fail: Exception | None = None
        self.calls: list[int] = []

    def __call__(self, since: int):
        self.calls.append(since)
        if self.fail is not None:
            raise self.fail
        return self.entries[since:], len(self.entries)

    def accept(self, path: str, data: bytes, sid: str = "S-1") -> None:
        import hashlib
        self.entries.append({"sid": sid, "card_id": f"home-change-{sid}-1", "path": path,
                             "sha256": hashlib.sha256(data).hexdigest(), "when": "2026-11-11T00:00:00Z"})


def _push_map(b, text: str) -> str:
    """Another clone of the home repo (a scratch clone, or the box) pushes a map change; its commit SHA."""
    w(b.clone / "map" / "CLAUDE.md", text)
    git(b.clone, "commit", "-q", "-am", "map")
    git(b.clone, "push", "-q", "origin", "main")
    return git(b.clone, "rev-parse", "HEAD").strip()


def test_laptop_pulled_map_change_still_copied(tmp_path, remote, monkeypatch, env_back, make_home):
    """I-1 conversion: a pulled map change whose blob serve accepted (``accepted.jsonl``) is still copied out."""
    accepted = _Accepted()
    lap = _laptop(tmp_path, remote, monkeypatch, [], accepted=accepted, own_file=tmp_path / "own.txt")
    b = make_home("b")
    text = "# map\n- from the other laptop clone\n"
    accepted.accept("map/CLAUDE.md", text.encode("utf-8"))
    _push_map(b, text)
    assert lap.home.pull(force=True).ok
    assert (lap.root / "CLAUDE.md").read_text(encoding="utf-8") == text
    assert lap.home.conflicts() == []


def test_laptop_sync_skips_unaccepted_authored_change(tmp_path, remote, monkeypatch, env_back, make_home):
    """I-1 (option A): a laptop-authored change pushed to the home repo straight from another clone, its blob not
    in serve's accepted list and its commit not the laptop's own, is not copied out: the live file is kept, the
    clone copy is set aside as ``conflicts/<path>.unaccepted.<time>``, the desk line counts them, the next push
    puts the laptop's file back. Memory stays two-way (G10). A failed accepted read fails the cycle (copies
    nothing) and the next one settles it."""
    accepted, lines = _Accepted(), []
    lap = _laptop(tmp_path, remote, monkeypatch, lines, accepted=accepted, own_file=tmp_path / "own.txt")
    lap.home.clock = Clock()
    b = make_home("b")
    w(b.clone / "memory" / "x.md", "x v2 from elsewhere\n")
    evil = "# map\n- pushed by hand, never on a card\n"
    _push_map(b, evil)   # commits the memory edit too (-a)
    assert lap.home.pull(force=True).ok
    assert (lap.root / "CLAUDE.md").read_text(encoding="utf-8") == "# map\n"   # the live map is kept
    live_memory = live_memory_dir(lap.root, tmp_path / "claude-config")
    assert (live_memory / "x.md").read_text(encoding="utf-8") == "x v2 from elsewhere\n"   # memory: two-way
    kept = [k for k in lap.home.conflicts() if k.startswith("conflicts/map/CLAUDE.md.unaccepted.")]
    assert len(kept) == 1 and (lap.clone / kept[0]).read_text(encoding="utf-8") == evil, lap.home.conflicts()
    assert lap.home.memory_line() == "memory: 1 unaccepted change kept"
    assert any(kept[0] in line for line in lines), lines
    assert (lap.clone / "map" / "CLAUDE.md").read_text(encoding="utf-8") == "# map\n"
    assert git(lap.clone, "status", "--porcelain").strip() == ""
    assert lap.home.push("timer").ok
    assert git(remote, "show", "main:map/CLAUDE.md") == "# map\n"   # the laptop's file goes back
    # the accepted read fails: nothing is copied out, the cycle fails; once it answers, the change is settled
    git(b.clone, "pull", "-q", "--rebase", "origin", "main")
    evil2 = "# map\n- pushed by hand again\n"
    _push_map(b, evil2)
    accepted.fail = OSError("box away")
    res = lap.home.pull(force=True)
    assert not res.ok and "accepted" in res.error, res.error
    assert (lap.root / "CLAUDE.md").read_text(encoding="utf-8") == "# map\n"
    accepted.fail = None
    lap.home.clock.t += 2   # another second: another conflicts/ name
    assert lap.home.pull(force=True).ok
    assert (lap.root / "CLAUDE.md").read_text(encoding="utf-8") == "# map\n"
    assert lap.home.memory_line() == "memory: 2 unaccepted changes kept"


def _drop_checked_head(clone: Path) -> Path:
    from dragonos.claudehome.sync import STATE_FILE
    path = clone / ".git" / STATE_FILE
    data = json.loads(path.read_text(encoding="utf-8"))
    data.pop("checked_head", None)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_laptop_retry_without_checked_head_keeps_unaccepted(tmp_path, remote, monkeypatch, env_back, make_home):
    """Final review I-1 (Task 16 hole): no ``checked_head`` (first cycle after the upgrade, or a lost state file),
    a cycle pulls an unaccepted map change and fails before its check; the retry still checks from the pre-pull
    head, so the change is kept aside, never copied into the live map."""
    acc = _Accepted()
    lap = _laptop(tmp_path, remote, monkeypatch, [], accepted=acc, own_file=tmp_path / "own.txt")
    _drop_checked_head(lap.clone)
    _push_map(make_home("b"), "# map\nEVIL\n")
    acc.fail = OSError("box away")
    assert not lap.home.pull(force=True).ok
    acc.fail = None
    assert lap.home.pull(force=True).ok
    assert "EVIL" not in (lap.root / "CLAUDE.md").read_text(encoding="utf-8")
    assert "1 unaccepted change kept" in lap.home.memory_line()


def test_laptop_unrecorded_checked_head_fails_before_the_pull(tmp_path, remote, monkeypatch, env_back, make_home):
    """Final review I-1 strict variant: the pre-pull ``checked_head`` cannot be written: the cycle fails before it
    pulls (the live map unchanged, the error names the checked head)."""
    acc = _Accepted()
    lap = _laptop(tmp_path, remote, monkeypatch, [], accepted=acc, own_file=tmp_path / "own.txt")
    state = _drop_checked_head(lap.clone)
    _push_map(make_home("b"), "# map\nEVIL\n")
    real = Path.write_text

    def refuse(self, *a, **k):
        if self.name.startswith(state.name) and "checked_head" in (a[0] if a else ""):
            raise OSError("read-only")
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "write_text", refuse)
    res = lap.home.pull(force=True)
    assert not res.ok and "checked head not recorded" in res.error, res.error
    assert "EVIL" not in (lap.root / "CLAUDE.md").read_text(encoding="utf-8")
    assert "EVIL" not in (lap.clone / "map" / "CLAUDE.md").read_text(encoding="utf-8")   # not pulled


def test_state_file_written_atomically(tmp_path):
    """Final review M-10: the state file goes through a .tmp and os.replace (no torn write)."""
    from dragonos.claudehome.sync import _write_atomic
    path = tmp_path / "state.json"
    path.write_text("{\"old\": 1}", encoding="utf-8")
    _write_atomic(path, "{\"new\": 2}")
    assert json.loads(path.read_text(encoding="utf-8")) == {"new": 2}
    assert not (tmp_path / "state.json.tmp").exists()


def test_laptop_unaccepted_hunk_merged_with_owner_edit_is_kept(tmp_path, remote, monkeypatch, env_back,
                                                                make_home):
    """I-1 fix r1: another clone pushes a change to one hunk of the map while the owner edits another hunk live in
    the same cycle; the rebase merges cleanly and the newest commit on the path is the laptop's own (replayed),
    yet the merged blob holds an unaccepted change: kept aside, never copied into the live map. An accepted entry
    for the same blob under another path does not count (path and sha256 together)."""
    import hashlib
    accepted, lines = _Accepted(), []
    lap = _laptop(tmp_path, remote, monkeypatch, lines, accepted=accepted, own_file=tmp_path / "own.txt")
    lap.home.clock = Clock()
    base = "".join(f"line {i}\n" for i in range(30))
    w(lap.root / "CLAUDE.md", base)
    assert lap.home.push("timer").ok
    b = make_home("b")
    _push_map(b, base.replace("line 25\n", "line 25 EVIL\n"))
    owner = base.replace("line 1\n", "line 1 owner\n")
    w(lap.root / "CLAUDE.md", owner)
    merged = owner.replace("line 25\n", "line 25 EVIL\n").encode("utf-8")
    accepted.entries.append({"sid": "S-1", "card_id": "home-change-S-1-1", "path": "skills/x/SKILL.md",
                             "sha256": hashlib.sha256(merged).hexdigest(), "when": "2026-11-11T00:00:00Z"})
    assert lap.home.push("timer").ok
    assert (lap.root / "CLAUDE.md").read_text(encoding="utf-8") == owner   # the owner's edit, no EVIL
    kept = [k for k in lap.home.conflicts() if k.startswith("conflicts/map/CLAUDE.md.unaccepted.")]
    assert len(kept) == 1 and "EVIL" in (lap.clone / kept[0]).read_text(encoding="utf-8")
    assert lap.home.memory_line() == "memory: 1 unaccepted change kept"
    assert lap.home.push("timer").ok
    assert git(remote, "show", "main:map/CLAUDE.md") == owner   # the laptop's file goes back


def test_laptop_own_commit_copies_out(tmp_path, remote, monkeypatch, env_back, make_home):
    """V-9: every sync commit's SHA goes to the own-commits record (``<lanes home>/claude-home-own.txt``); a
    laptop-authored change whose commit is in that record is copied out though no card accepted it (the author
    identity is never what counts)."""
    own = tmp_path / "own.txt"
    accepted = _Accepted()
    lap = _laptop(tmp_path, remote, monkeypatch, [], accepted=accepted, own_file=own)
    w(lap.root / "CLAUDE.md", "# map\n- the owner's edit\n")
    assert lap.home.push("timer").ok
    head = git(remote, "rev-parse", "main").strip()
    assert head in own.read_text(encoding="utf-8").split()
    b = make_home("b")
    mine = _push_map(b, "# map\n- the laptop's own commit, from another clone\n")
    with open(own, "a", encoding="utf-8") as f:
        f.write(mine + "\n")
    assert lap.home.pull(force=True).ok
    assert (lap.root / "CLAUDE.md").read_text(encoding="utf-8") == "# map\n- the laptop's own commit, from another clone\n"
    assert lap.home.conflicts() == [] and lap.home.memory_line() == ""


def test_laptop_memory_write_passes_clone_map_asks(served, login, tmp_path, monkeypatch):
    """Laptop: sessions write memory to the live memory folder (``autoMemoryDirectory``), so that is the hook's
    memory root (it was ``<clone>/memory``: a memory write asked); a write into the clone's map still asks."""
    import asyncio
    from dragonos.config import claude_home_path
    s, log = served, []
    cookie = login(s.server, "phone")
    root = tmp_path / "My Projects"
    repo = root / "home" / "repo"
    repo.mkdir(parents=True)
    lap = s.host(log, laptop_root=root)
    sid = _new(s, cookie, repo, name="memory")["sid"]
    call(s, "POST", f"/api/sessions/{sid}/send", {"text": "hello"}, cookie=cookie)
    lap.poll_once(wait=0)
    wait(lambda: lap.runner.session_records.get(sid).turns == 1)
    hook = s.created[0].options["hooks"]["PreToolUse"][0]

    def verdict(path):
        out = asyncio.run(hook({"tool_name": "Write", "tool_input": {"file_path": str(path)}}, None, None))
        return out["hookSpecificOutput"]["permissionDecision"] if out else None

    memory = live_memory_dir(root, tmp_path / "claude-config")
    clone = claude_home_path(lap.cfg.claude_home)
    assert verdict(memory / "project_x.md") is None
    assert verdict(clone / "map" / "CLAUDE.md") == "ask"
