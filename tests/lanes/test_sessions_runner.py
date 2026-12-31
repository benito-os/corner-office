"""v0.13.0 Task 5: owner-driven sessions in the lane runner (options, turn gate, park, cards)."""
import asyncio
import os
import tempfile
import threading
import time
from pathlib import Path

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    PermissionResultAllow,
    ResultMessage,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from dragonos.config import Config
from dragonos.lanes.dragon import STORE_MCP_NAMES
from dragonos.lanes.records import Session, SessionStore
from dragonos.lanes.runner import LaneError, Runner
from dragonos.lanes.sdkopts import _sdk_factory
from dragonos.lanes.session_end import RECORD_TURN_TEXT
from dragonos.lanes.sessions import session_options, session_roots
from dragonos.lanes.storetools import READ_MCP_NAMES
from dragonos.store.store import Store
from .fake import FakeClient, delta, init, make_factory, result, said


def wait(cond, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return
        time.sleep(0.01)
    raise AssertionError("condition not met in time")


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def rig(store_root, tmp_path):
    # A session connect strips CLAUDE* markers from os.environ for good: put the test process back after.
    saved = dict(os.environ)
    made = []

    def make(script, *, clock=None, sessions=None, **cfg_kw):
        store = Store(store_root)
        cfg = Config(store=store.root, host_role="laptop", lane_hosts=["laptop", "vps"],
                     lanes_dir=store.root.parent / "lanes", **cfg_kw)
        created: list = []
        r = Runner(store, cfg, client_factory=make_factory(script, created),
                   clock=clock or time.monotonic,
                   sessions=sessions(store) if sessions else None)
        r.start_thread()
        made.append(r)
        folder = tmp_path / "work"
        folder.mkdir(exist_ok=True)
        return r, created, folder.as_posix()

    yield make
    for r in made:
        r.shutdown()
    os.environ.clear()
    os.environ.update(saved)


def _rec(r, sid):
    return r.session_records.get(sid)


def _state(r, sid):
    rec = _rec(r, sid)
    return rec.state if rec else None


# -- options -------------------------------------------------------------

def test_session_roots_only_memory(tmp_path):
    """Task 4 (S-9): the hook's Claude home root is the clone's memory folder; any other write into the clone
    asks (the card). The clone sits outside the temp dir, which is the other root."""
    from dragonos.config import ClaudeHomeConfig
    clone = Path(tempfile.gettempdir()).parent / "dragonos-t4-clone"           # never created
    cfg = Config(store=tmp_path / "store", claude_home=ClaudeHomeConfig(repo="r", path=clone))
    own = (tmp_path / "own-tmp").as_posix()
    roots = session_roots(cfg, None, own)
    assert roots[0].endswith("/memory") and roots[0] == (clone / "memory").as_posix()
    assert roots[1:] == [own]   # Task 7 (R-H8): the session's own temp dir, not the host's
    sess = Session(sid="S-1", name="work", host="box", folder=tmp_path.as_posix(), mode="auto")
    hook = session_options(sess, cfg, read_server=None)["hooks"]["PreToolUse"][0]

    def verdict(path):
        out = asyncio.run(hook({"tool_name": "Write", "tool_input": {"file_path": path}}, None, None))
        return out["hookSpecificOutput"]["permissionDecision"] if out else None

    assert verdict((clone / "memory" / "project_x.md").as_posix()) is None
    for rel in ("map/CLAUDE.md", "skills/s/SKILL.md", "plugins.txt", "box/settings.json"):
        assert verdict((clone / rel).as_posix()) == "ask", rel


def test_session_options_full_context(monkeypatch, tmp_path):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-parent")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://elsewhere")
    monkeypatch.setenv("CLAUDE_CODE_SSE_PORT", "1234")
    cfg = Config(store=tmp_path / "store")
    sess = Session(sid="S-1", name="work", host="laptop", folder=tmp_path.as_posix(), mode="auto")
    read, write = {"type": "sdk", "name": "r"}, {"type": "sdk", "name": "w"}
    o = session_options(sess, cfg, read_server=read, store_server=write)
    assert o["setting_sources"] == ["user", "project", "local"]
    assert "strict_mcp_config" not in o
    env = o["env"]
    assert "ANTHROPIC_API_KEY" not in env and "ANTHROPIC_BASE_URL" not in env
    assert "CLAUDE_CODE_SSE_PORT" not in env
    assert env["DRAGONOS_SESSION"] == "S-1"
    assert o["permission_mode"] == "auto"
    assert o["include_partial_messages"] is True
    assert o["cwd"] == tmp_path.as_posix()
    hook = o["hooks"]["PreToolUse"][0]
    assert callable(hook)
    assert o["mcp_servers"] == {"dragon_read": read}            # not pinned: no store tools
    # Task 9 conversion: the read tools by name (was the server-wide "mcp__dragon_read")
    assert o["allowed_tools"] == list(READ_MCP_NAMES)
    assert "resume" not in o
    # The hook's roots hold the session's own temp dir (Task 7): a write there passes, one elsewhere asks.
    inside = Path(env["TMPDIR"], "note.txt").as_posix()
    assert env["TEMP"] == env["TMP"] == env["TMPDIR"] and Path(env["TMPDIR"]).is_dir()
    assert asyncio.run(hook({"tool_name": "Write", "tool_input": {"file_path": inside}},
                            None, None)) == {}
    out = asyncio.run(hook({"tool_name": "Write", "tool_input": {"file_path": "/etc/x/y.txt"}},
                           None, None))
    assert out["hookSpecificOutput"]["permissionDecision"] == "ask"

    pinned = Session(sid="S-2", name="Dragon", host="box", folder=tmp_path.as_posix(), mode="ask",
                     pinned=True, claude_session_id="c-9")
    o2 = session_options(pinned, cfg, read_server=read, store_server=write)
    assert o2["mcp_servers"] == {"dragon_read": read, "dragon_store": write}
    # Task 10 conversion: the store tools by name (was the server-wide "mcp__dragon_store")
    assert o2["allowed_tools"] == [*READ_MCP_NAMES, *STORE_MCP_NAMES]
    assert o2["resume"] == "c-9" and o2["permission_mode"] == "default"

    # The real SDK options built from them: no lane env, the session's hook, partial messages.
    client = _sdk_factory(o, None)
    assert "DRAGONOS_LANE" not in client.options.env
    assert client.options.env["DRAGONOS_SESSION"] == "S-1"
    assert client.options.include_partial_messages is True
    assert client.options.hooks["PreToolUse"][0].hooks == [hook]
    assert client.options.permission_mode == "auto"
    assert client.options.setting_sources == ["user", "project", "local"]


# -- turns ---------------------------------------------------------------

def test_no_turn_before_first_message(rig):
    r, created, folder = rig({})
    s = r.session_create(name="work", host="laptop", folder=folder, mode="auto")
    assert s.sid == "S-1" and s.state == "idle" and s.created
    assert created == []
    assert _rec(r, "S-1").mode == "auto"


def test_first_send_connects_and_queries(rig, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-parent")
    monkeypatch.setenv("CLAUDE_CODE_SSE_PORT", "1234")
    r, created, folder = rig({0: [init("c-1"), said("hi"), result("c-1")]})
    sid = r.session_create(name="work", host="laptop", folder=folder, mode="auto").sid
    out = r.session_send(sid, "hello", device="phone")
    assert out["queued"] is False and out["state"] in ("working", "idle")
    wait(lambda: _state(r, sid) == "idle" and _rec(r, sid).turns == 1)
    client = created[0]
    assert client.connected and client.queries == ["hello"]
    assert client.options["permission_mode"] == "auto" and "resume" not in client.options
    rec = _rec(r, sid)
    assert rec.claude_session_id == "c-1" and rec.last_owner_turn and rec.run
    entries = r.session_records.transcript(sid)
    assert [e["kind"] for e in entries] == ["owner", "system", "text", "result"]
    assert entries[0]["device"] == "phone" and entries[0]["text"] == "hello"
    assert [e["n"] for e in entries] == [1, 2, 3, 4]
    assert all(e["run"] == rec.run for e in entries)
    # The session child gets no API key and no parent CLAUDE* variable: gone from this process too.
    assert "ANTHROPIC_API_KEY" not in os.environ and "CLAUDE_CODE_SSE_PORT" not in os.environ
    assert "ANTHROPIC_API_KEY" not in client.options["env"]


def test_gated_host_puts_shims_first_and_own_temp_into_session_env(rig, tmp_path):
    """Task 7: ``enable_gate`` installs the shims and makes the server; the session's env has the shim dir first
    on PATH, the listener's variables and its own TMPDIR; no GH_TOKEN without a PAT file."""
    from dragonos.gate.install import session_tmp, shim_dir
    r, created, folder = rig({0: [init("c-1"), said("hi"), result("c-1")]})
    assert r.gated is False and r.gate_server is None
    assert r.enable_gate() is True and r.gated and r.gate_server is not None
    sid = r.session_create(name="work", host="laptop", folder=folder, mode="auto").sid
    r.session_send(sid, "hello")
    wait(lambda: _state(r, sid) == "idle" and _rec(r, sid).turns == 1)
    env = created[0].options["env"]
    assert env["PATH"].split(os.pathsep)[0] == str(shim_dir(r.cfg))
    assert env["DRAGONOS_GATE"] and env["DRAGONOS_GATE_BIN"] == str(shim_dir(r.cfg))
    assert env["TMPDIR"] == env["TEMP"] == env["TMP"] == str(session_tmp(r.cfg, sid))
    assert "GH_TOKEN" not in env and "GIT_CONFIG_COUNT" not in env


def test_gate_off_keeps_the_hook_tables_and_own_temp(rig):
    from dragonos.config import GateConfig
    r, created, folder = rig({0: [init("c-1"), said("hi"), result("c-1")]}, gate=GateConfig(enabled=False))
    assert r.enable_gate() is False and r.gate_server is None
    sid = r.session_create(name="work", host="laptop", folder=folder, mode="auto").sid
    r.session_send(sid, "hello")
    wait(lambda: _state(r, sid) == "idle" and _rec(r, sid).turns == 1)
    env = created[0].options["env"]
    assert "DRAGONOS_GATE" not in env and env["PATH"] == os.environ["PATH"] and "TMPDIR" in env


def test_laptop_session_gets_the_pat_and_a_box_session_does_not(rig, tmp_path):
    from dragonos.config import SessionsConfig
    pat = tmp_path / "pat.txt"
    pat.write_text("ghp_t7\n")
    sc = SessionsConfig(laptop_pat_file=pat)
    r, created, folder = rig({0: [init("c-1"), said("hi"), result("c-1")]}, sessions=None)
    r.cfg.sessions = sc
    sid = r.session_create(name="work", host="laptop", folder=folder, mode="auto").sid
    r.session_send(sid, "hello")
    wait(lambda: _state(r, sid) == "idle" and _rec(r, sid).turns == 1)
    env = created[0].options["env"]
    assert env["GH_TOKEN"] == "ghp_t7" and env["GIT_CONFIG_COUNT"] == "2"
    r.cfg.host_role = "box"
    sid2 = r.session_create(name="b", host="laptop", folder=folder, mode="auto").sid
    r.session_send(sid2, "hello")
    wait(lambda: len(created) == 2)
    assert "GH_TOKEN" not in created[1].options["env"]


def test_login_and_config_dir_survive_the_strip(rig, monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "tok-login")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/srv/claude")
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "cli")
    sess = Session(sid="S-1", name="w", host="box", folder=tmp_path.as_posix(), mode="auto")
    env = session_options(sess, Config(store=tmp_path / "store"), read_server=None)["env"]
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "tok-login" and env["CLAUDE_CONFIG_DIR"] == "/srv/claude"
    assert env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] == "1"   # talk.py's startup switch
    assert "CLAUDECODE" not in env and "CLAUDE_CODE_ENTRYPOINT" not in env
    r, created, folder = rig({0: [init("c-1"), result("c-1")]})
    sid = r.session_create(name="w", host="laptop", folder=folder, mode="auto").sid
    r.session_send(sid, "x")
    # The host's login stays for item lanes, the orchestrator and talk; the markers go.
    assert os.environ["CLAUDE_CODE_OAUTH_TOKEN"] == "tok-login"
    assert os.environ["CLAUDE_CONFIG_DIR"] == "/srv/claude"
    assert "CLAUDECODE" not in os.environ and "CLAUDE_CODE_ENTRYPOINT" not in os.environ
    assert created[0].options["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "tok-login"


def test_owner_message_during_owner_turn_goes_to_cli_queue(rig):
    hold = threading.Event()
    r, created, folder = rig({0: [init("c-1"), said("a"), ("hold", hold), result("c-1")],
                              1: [said("b"), result("c-1")]})
    sid = r.session_create(name="w", host="laptop", folder=folder, mode="auto").sid
    r.session_send(sid, "one")
    out = r.session_send(sid, "two")
    assert out == {"queued": False, "state": "working"}
    assert created[0].queries == ["one", "two"]   # straight to the CLI's queue, same mode
    hold.set()
    wait(lambda: _state(r, sid) == "idle" and _rec(r, sid).turns == 2)
    assert created[0].modes == []


def test_owner_message_during_system_turn_waits_for_restore(rig):
    hold = threading.Event()
    r, created, folder = rig({0: [init("c-1"), ("hold", hold), result("c-1")],
                              1: [said("ok"), result("c-1")]})
    sid = r.session_create(name="w", host="laptop", folder=folder, mode="auto").sid
    r.session_send(sid, "system work", system=True)
    out = r.session_send(sid, "owner text", device="desk")
    assert out["queued"] is True
    assert created[0].queries == ["system work"]   # held in DragonOS's queue, not the CLI's
    hold.set()
    wait(lambda: created[0].queries == ["system work", "owner text"])
    assert created[0].order == [("mode", "default"), ("query", "system work"),
                                ("mode", "auto"), ("query", "owner text")]
    wait(lambda: _state(r, sid) == "idle" and _rec(r, sid).turns == 2)
    owners = [e for e in r.session_records.transcript(sid) if e["kind"] == "owner"]
    assert owners[0].get("role") == "context" and owners[1]["device"] == "desk"


def test_system_turn_waits_for_owner_turn_result(rig):
    hold = threading.Event()
    r, created, folder = rig({0: [init("c-1"), ("hold", hold), result("c-1")],
                              1: [result("c-1")]})
    sid = r.session_create(name="w", host="laptop", folder=folder, mode="auto").sid
    r.session_send(sid, "owner")
    assert r.session_send(sid, "system", system=True)["queued"] is True
    assert created[0].queries == ["owner"]
    hold.set()
    wait(lambda: created[0].modes == ["default", "auto"])   # switched for it, restored after
    assert created[0].order == [("query", "owner"), ("mode", "default"), ("query", "system"),
                                ("mode", "auto")]


def test_mode_change_mid_turn_applies_after_result(rig):
    hold = threading.Event()
    r, created, folder = rig({0: [init("c-1"), ("hold", hold), result("c-1")]})
    sid = r.session_create(name="w", host="laptop", folder=folder, mode="auto").sid
    r.session_send(sid, "go")
    s = r.session_set_mode(sid, "ask")
    assert s.mode == "auto" and created[0].modes == []   # waits for the turn's result
    hold.set()
    wait(lambda: created[0].modes == ["default"])
    wait(lambda: _rec(r, sid).mode == "ask")
    notes = [e["text"] for e in r.session_records.transcript(sid) if e["kind"] == "note"]
    assert "mode: auto -> ask" in notes
    # Between turns it applies at once.
    s = r.session_set_mode(sid, "auto")
    assert s.mode == "auto" and created[0].modes == ["default", "auto"]


def test_mode_change_on_a_session_without_a_process(rig):
    r, created, folder = rig({0: [init("c-1"), result("c-1")]})
    sid = r.session_create(name="w", host="laptop", folder=folder, mode="auto").sid
    assert r.session_set_mode(sid, "ask").mode == "ask"
    r.session_send(sid, "x")
    assert created[0].options["permission_mode"] == "default"
    with pytest.raises(LaneError):
        r.session_set_mode(sid, "sideways")


# -- cards ---------------------------------------------------------------

def test_card_gate_writes_session_pending_and_state_asks(rig):
    frames = []
    r, created, folder = rig({0: [init("c-1"), ("permission", "Bash", {"command": "mkdir sub"}),
                                  said("made"), result("c-1")]})
    r.on_thread = lambda sid, f: frames.append(f)
    sid = r.session_create(name="w", host="laptop", folder=folder, mode="ask").sid
    r.session_send(sid, "make sub")
    wait(lambda: _rec(r, sid).pending is not None)
    rec = _rec(r, sid)
    assert rec.state == "asks" and rec.pending.kind == "permission" and rec.pending.tool == "Bash"
    wait(lambda: any(f["type"] == "card" and f["prompt"]["id"] == rec.pending.id for f in frames))
    assert any(e["kind"] == "prompt" for e in r.session_records.transcript(sid))
    assert r.lanes.list() == []   # a session card is never a lane record
    with pytest.raises(LaneError, match="prompt id mismatch"):
        r.session_reply(sid, "nope", decision="allow")
    entry = r.session_reply(sid, rec.pending.id, decision="allow")
    assert entry["decision"] == "allow"
    wait(lambda: _state(r, sid) == "idle")
    assert _rec(r, sid).pending is None
    assert isinstance(created[0].permission_results[0], PermissionResultAllow)
    assert any(f["type"] == "answer" for f in frames)
    assert [e["kind"] for e in r.session_records.transcript(sid)][-3:] == ["answer", "text",
                                                                           "result"]


def test_thread_callbacks_fire(rig):
    frames = []
    done = ResultMessage(subtype="success", duration_ms=1234, duration_api_ms=1, is_error=False,
                         num_turns=2, session_id="c-1", total_cost_usd=0.0, result="")
    r, created, folder = rig({0: [
        init("c-1"), delta("He"), delta("llo"),
        AssistantMessage(content=[ToolUseBlock(id="t1", name="Write",
                                               input={"file_path": "a.txt"})], model="fake"),
        UserMessage(content=[ToolResultBlock(tool_use_id="t1", content="written",
                                             is_error=False)]),
        AssistantMessage(content=[ToolUseBlock(id="t2", name="Bash", input={"command": "x"})],
                         model="fake"),
        UserMessage(content=[ToolResultBlock(tool_use_id="t2", content="boom\nmore",
                                             is_error=True)]),
        said("Hello"), done]})
    r.on_thread = lambda sid, f: frames.append((sid, f))
    sid = r.session_create(name="w", host="laptop", folder=folder, mode="auto").sid
    r.session_send(sid, "hi")
    wait(lambda: any(f["type"] == "done" for _, f in frames) and _state(r, sid) == "idle")
    wait(lambda: frames[-1][1] == {"type": "state", "state": "idle"})
    assert {s for s, _ in frames} == {sid}
    kinds = [f["type"] for _, f in frames]
    assert [f["text"] for _, f in frames if f["type"] == "delta"] == ["He", "llo"]
    tools = [f for _, f in frames if f["type"] == "tool"]
    assert tools[0]["name"] == "Write" and tools[0]["ok"] is True and tools[0]["result"] == "ok"
    assert tools[1]["ok"] is False and tools[1]["result"] == "boom"
    assert [f["text"] for _, f in frames if f["type"] == "text"] == ["Hello"]
    fin = next(f for _, f in frames if f["type"] == "done")
    assert fin["subtype"] == "success" and fin["duration_ms"] == 1234 and fin["turns"] == 2
    assert "state" in kinds
    states = [f["state"] for _, f in frames if f["type"] == "state"]
    assert "working" in states and states[-1] == "idle"
    # Deltas are never stored; the finished text is.
    assert not any(e.get("kind") == "delta" for e in r.session_records.transcript(sid))


def test_on_delta_takes_the_delta_frames(rig):
    frames, deltas = [], []
    r, created, folder = rig({0: [init("c-1"), delta("a"), said("a"), result("c-1")]})
    r.on_thread = lambda sid, f: frames.append(f)
    r.on_delta = lambda sid, f: deltas.append(f)
    sid = r.session_create(name="w", host="laptop", folder=folder, mode="auto").sid
    r.session_send(sid, "hi")
    wait(lambda: any(f["type"] == "done" for f in frames))
    assert [f["text"] for f in deltas] == ["a"] and deltas[0]["type"] == "delta"
    assert not any(f["type"] == "delta" for f in frames)


# -- park, resume, close -------------------------------------------------

def test_park_after_idle_keeps_card(rig):
    clock = Clock()
    r, created, folder = rig({0: [init("c-1"), ("permission", "Bash", {"command": "mkdir x"}),
                                  result("c-1")]}, clock=clock)
    sid = r.session_create(name="w", host="laptop", folder=folder, mode="ask").sid
    r.session_send(sid, "go")
    wait(lambda: _rec(r, sid).pending is not None)
    pid = _rec(r, sid).pending.id
    clock.t += 60
    r.tick()
    assert _state(r, sid) == "asks"
    clock.t += 10 * 60
    r.tick()
    rec = _rec(r, sid)
    assert rec.state == "parked" and rec.pending is not None and rec.pending.id == pid
    assert rec.claude_session_id == "c-1"
    assert created[0].disconnected and sid not in r._owner_sessions
    # The answer resumes the session by id and goes in as text.
    r.session_reply(sid, pid, decision="allow", text="fine")
    assert created[1].options["resume"] == "c-1"
    assert "allow" in created[1].queries[0].lower()
    assert _rec(r, sid).pending is None


def test_send_to_parked_resumes_by_id(rig):
    r, created, folder = rig([{0: [init("c-1"), result("c-1")]},
                              {0: [result("c-1")]}])
    sid = r.session_create(name="w", host="laptop", folder=folder, mode="auto").sid
    r.session_send(sid, "first")
    wait(lambda: _state(r, sid) == "idle" and _rec(r, sid).turns == 1)
    s = r.session_park(sid)
    assert s.state == "parked" and s.claude_session_id == "c-1" and created[0].disconnected
    r.session_send(sid, "again")
    assert len(created) == 2 and created[1].options["resume"] == "c-1"
    assert created[1].queries == ["again"]
    wait(lambda: _state(r, sid) == "idle" and _rec(r, sid).turns == 2)


def test_interrupt_calls_client_interrupt(rig):
    hold = threading.Event()
    r, created, folder = rig({0: [init("c-1"), ("hold", hold), result("c-1")]})
    sid = r.session_create(name="w", host="laptop", folder=folder, mode="auto").sid
    r.session_interrupt(sid)   # no process yet: nothing to interrupt
    r.session_send(sid, "long")
    r.session_interrupt(sid)
    assert created[0].interrupts == 1
    hold.set()
    wait(lambda: _state(r, sid) == "idle")


def test_close_and_reopen(rig):
    # Task 16: an owner turn and no proposals: the close sends the record turn first (query 1 answers it).
    r, created, folder = rig([{0: [init("c-1"), result("c-1")], 1: [result("c-1")]}, {0: [result("c-1")]}])
    sid = r.session_create(name="w", host="laptop", folder=folder, mode="auto").sid
    r.session_send(sid, "x")
    wait(lambda: _state(r, sid) == "idle" and _rec(r, sid).turns == 1)
    s = r.session_close(sid)
    assert s.state == "closed" and s.closed and created[0].disconnected
    assert created[0].queries == ["x", RECORD_TURN_TEXT]
    with pytest.raises(LaneError, match="closed"):
        r.session_send(sid, "y")
    s = r.session_reopen(sid)
    assert s.state == "parked" and not s.closed and s.claude_session_id == "c-1"
    r.session_send(sid, "y")
    assert created[1].options["resume"] == "c-1"


def test_free_session_never_idle_stopped(rig):
    clock = Clock()
    r, created, folder = rig({0: [init("c-1"), result("c-1")]}, clock=clock, idle_minutes=1)
    sid = r.session_create(name="w", host="laptop", folder=folder, mode="auto").sid
    r.session_send(sid, "x")
    wait(lambda: _state(r, sid) == "idle" and _rec(r, sid).turns == 1)
    clock.t += 5 * 60   # past idle_minutes, not past park_minutes
    assert r.tick() == []
    assert _state(r, sid) == "idle" and sid in r._owner_sessions and not created[0].disconnected
    clock.t += 6 * 60
    r.tick()
    assert _state(r, sid) == "parked"   # parked, never stopped or closed


def test_rotated_transcript_gets_a_ledger_line(rig):
    r, created, folder = rig({0: [init("c-1"), said("x" * 300), said("y" * 300),
                                  said("z" * 300), result("c-1")]},
                             sessions=lambda store: SessionStore(store, rotate_mb=0.0003,
                                                                 rotate_keep=1))
    sid = r.session_create(name="w", host="laptop", folder=folder, mode="auto").sid
    r.session_send(sid, "go")
    wait(lambda: _state(r, sid) == "idle" and _rec(r, sid).turns == 1)
    lines = r.store.ledger_for(sid, 50)
    assert any("session transcript deleted: " + sid + "/transcript.1.jsonl" in ln for ln in lines)
    assert r.session_records.pop_deleted() == []   # the runner took them


# -- v0.13.1 Task 1 (L7-1): a start failure names its cause ---------------------------------------
def _failing_runner(store_root, tmp_path, lines):
    from dragonos.lanes.sdkopts import StderrRing

    class Failing(FakeClient):
        """connect() writes ``lines`` to its stderr ring, then times out as the live L7-1 start did."""
        async def connect(self):
            for line in lines:
                self.stderr_ring(line)
            raise Exception("Control request timeout: initialize")

    def factory(options, can_use_tool):
        client = Failing(options, can_use_tool, {})
        client.stderr_ring = StderrRing()
        return client

    store = Store(store_root)
    cfg = Config(store=store.root, host_role="laptop", lane_hosts=["laptop", "vps"],
                 lanes_dir=store.root.parent / "lanes")
    r = Runner(store, cfg, client_factory=factory, clock=time.monotonic)
    r.start_thread()
    folder = tmp_path / "work"
    folder.mkdir(exist_ok=True)
    return r, folder.as_posix()


def _notes(r, sid):
    return [e["text"] for e in r.session_records.transcript(sid) if e["kind"] == "note"]


def test_start_failure_note_names_type_and_cli_lines(store_root, tmp_path):
    saved = dict(os.environ)
    r, folder = _failing_runner(store_root, tmp_path, ["MCP config failed to load", "hook timed out"])
    try:
        sid = r.session_create(name="work", host="laptop", folder=folder, mode="ask").sid
        want = ("session failed to start: Exception: Control request timeout: initialize; "
                "CLI said: MCP config failed to load | hook timed out")
        with pytest.raises(LaneError) as caught:
            r.session_send(sid, "hello", device="phone")
        assert str(caught.value) == want
        assert _notes(r, sid) == [want]
        assert _state(r, sid) == "idle"
    finally:
        r.shutdown()
        os.environ.clear()
        os.environ.update(saved)


def test_start_failure_note_keeps_the_last_five_cli_lines(store_root, tmp_path):
    saved = dict(os.environ)
    r, folder = _failing_runner(store_root, tmp_path, [f"line {n}" for n in range(8)])
    try:
        sid = r.session_create(name="work", host="laptop", folder=folder, mode="ask").sid
        with pytest.raises(LaneError):
            r.session_send(sid, "hello", device="phone")
        assert _notes(r, sid) == ["session failed to start: Exception: Control request timeout: initialize; "
                                  "CLI said: line 3 | line 4 | line 5 | line 6 | line 7"]
    finally:
        r.shutdown()
        os.environ.clear()
        os.environ.update(saved)


def test_start_failure_without_cli_lines_has_no_cli_part(store_root, tmp_path):
    saved = dict(os.environ)
    r, folder = _failing_runner(store_root, tmp_path, [])
    try:
        sid = r.session_create(name="work", host="laptop", folder=folder, mode="ask").sid
        with pytest.raises(LaneError):
            r.session_send(sid, "hello", device="phone")
        assert _notes(r, sid) == ["session failed to start: Exception: Control request timeout: initialize"]
    finally:
        r.shutdown()
        os.environ.clear()
        os.environ.update(saved)


# -- v0.13.1 Task 2: a sync call that times out cancels; Stop mid-turn (L7-2, F-8) ------------------
def test_call_timeout_cancels_coroutine(rig, monkeypatch):
    import dragonos.lanes.runner as runner_mod
    r, _, _ = rig({})
    monkeypatch.setattr(runner_mod, "CALL_TIMEOUT", 0.1)
    cancelled = threading.Event()

    async def slow():
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    with pytest.raises(TimeoutError, match=r"^no answer in 0\.1 s$"):
        r._call(slow())
    assert cancelled.wait(2)   # the turn behind an error ack is not left running


def test_connect_cut_by_call_timeout_leaves_no_half_session(rig, monkeypatch):
    import dragonos.lanes.sessions as sessions_mod
    assert sessions_mod.CONNECT_CALL_TIMEOUT > 60   # above the SDK's initialize wait: the start note wins
    monkeypatch.setattr(sessions_mod, "CONNECT_CALL_TIMEOUT", 0.2)
    gate = threading.Event()
    r, created, folder = rig({})
    r.client_factory = make_factory([{}, {0: [init("c-1"), result("c-1")]}], created, gate=gate)
    sid = r.session_create(name="w", host="laptop", folder=folder, mode="auto").sid
    with pytest.raises(TimeoutError, match=r"^no answer in 0\.2 s$"):
        r.session_send(sid, "hello")
    wait(lambda: created and created[0].disconnected and _state(r, sid) != "starting")
    assert sid not in r._owner_sessions
    assert _notes(r, sid)[-1] == sessions_mod.START_CANCELLED_NOTE
    gate.set()
    monkeypatch.setattr(sessions_mod, "CONNECT_CALL_TIMEOUT", 5)
    r.session_send(sid, "again")   # a fresh start, not "session stopped while starting"
    wait(lambda: _state(r, sid) == "idle" and _rec(r, sid).turns == 1)
    assert len(created) == 2 and created[1].queries == ["again"]


def test_stop_mid_turn_goes_idle(rig):
    hold = threading.Event()
    r, created, folder = rig({0: [init("c-1"), ("hold", hold), said("never"), result("c-1")]})
    try:
        sid = r.session_create(name="w", host="laptop", folder=folder, mode="auto").sid
        r.session_send(sid, "long")
        wait(lambda: _state(r, sid) == "working")
        r.session_interrupt(sid)
        wait(lambda: _state(r, sid) == "idle")
        live = r._owner_sessions[sid]
        wait(lambda: not live.gate.busy())
        assert live.gate.pending == 0 and created[0].interrupts == 1
        texts = [e.get("text") for e in r.session_records.transcript(sid) if e["kind"] == "text"]
        assert "never" not in texts   # the rest of the turn is gone with the interrupt
        assert "interrupted by the owner" in _notes(r, sid)
    finally:
        hold.set()


def test_interrupt_without_result_parks_after_15s(rig, monkeypatch):
    import dragonos.lanes.sessions as sessions_mod
    monkeypatch.setattr(sessions_mod, "INTERRUPT_PARK_S", 0.1)

    class Silent(FakeClient):
        async def interrupt(self):
            self.interrupts += 1   # a CLI that never answers the interrupt

    hold = threading.Event()
    script = {0: [init("c-1"), ("hold", hold), result("c-1")]}
    r, created, folder = rig(script)
    r.client_factory = make_factory(script, created, client_cls=Silent)
    try:
        sid = r.session_create(name="w", host="laptop", folder=folder, mode="auto").sid
        r.session_send(sid, "long")
        wait(lambda: _state(r, sid) == "working")
        r.session_interrupt(sid)
        wait(lambda: _state(r, sid) == "parked")
        assert _notes(r, sid)[-1] == "stopped; parked after no answer"
        assert sid not in r._owner_sessions and created[0].disconnected
    finally:
        hold.set()


def test_interrupt_when_idle_never_parks(rig, monkeypatch):
    import dragonos.lanes.sessions as sessions_mod
    monkeypatch.setattr(sessions_mod, "INTERRUPT_PARK_S", 0.1)
    r, created, folder = rig({0: [init("c-1"), result("c-1")]})
    sid = r.session_create(name="w", host="laptop", folder=folder, mode="auto").sid
    r.session_send(sid, "x")
    wait(lambda: _state(r, sid) == "idle" and _rec(r, sid).turns == 1)
    r.session_interrupt(sid)   # nothing in flight: no result is due, so no park follows
    time.sleep(0.4)
    assert _state(r, sid) == "idle" and sid in r._owner_sessions


# -- v0.13.1 Task 5 (H2, S-2): the host's guard on every connect -------------------------------
def test_connect_runs_the_injected_session_guard(store_root, tmp_path, rig):
    """``Runner(session_guard=...)`` runs after the record read on every connect (a resume too): a refusal is a
    LaneError with a thread note and no client; what the guard settles on the record is what the options get."""
    seen = []

    def guard(rec):
        seen.append((rec.sid, rec.mode))
        if rec.mode == "bypass":
            raise LaneError("bypass is box only")
        rec.pinned = False

    r, created, folder = rig({0: [init("c-1"), result("c-1")]})
    assert r.session_guard(Session(sid="S-0", name="x", host="laptop", folder=folder, mode="ask")) is None   # default: no-op
    r.session_guard = guard
    sid = r.session_create(name="w", host="laptop", folder=folder, mode="ask", pinned=True).sid
    r.session_send(sid, "first")
    wait(lambda: _state(r, sid) == "idle" and _rec(r, sid).turns == 1)
    assert seen == [(sid, "ask")] and "system_prompt" not in created[0].options   # pinned settled off
    r.session_park(sid)
    rec = _rec(r, sid)
    rec.mode = "bypass"   # the local session.yml edited behind serve's back
    r.session_records.save(rec)
    with pytest.raises(LaneError, match="bypass is box only"):
        r.session_send(sid, "again")
    assert len(created) == 1 and _notes(r, sid)[-1] == "session refused: bypass is box only"
    assert _state(r, sid) == "parked"
    built = Runner(Store(store_root), r.cfg, client_factory=make_factory({}, []), session_guard=guard)
    assert built.session_guard is guard
