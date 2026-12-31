"""v0.12.0 D8: the unattended stance, pinned (README "Unattended runs").

The orchestrator acts only through its store tools, none of which can start a lane, answer,
merge, send, publish or pay; item lanes never bypass the card gate except for the lane's own
tools; a permission prompt still waiting when the idle stop comes ends as a deny."""
import asyncio

import pytest

from dragonos.config import Config
from dragonos.lanes import lanetools
from dragonos.lanes.lanetools import LANE_MCP_NAMES, LANE_SERVER, LANE_TOOL_NAMES
from dragonos.lanes.records import Lane
from dragonos.lanes.runner import LaneSession, Runner, item_lane_options
from dragonos.orchestrator.tools import MCP_TOOL_NAMES, TOOL_NAMES
from .fake import init, make_factory, result, said
from .test_prompts import _store, wait

PERM_SCRIPT = {0: [init("sess-1"), ("permission", "Bash", {"command": "rm -rf x"}),
                   said("Okay"), result("sess-1")]}


def _runner(store_root, tmp_path, script=None, created=None, now=None) -> Runner:
    proj = tmp_path / "proj"
    proj.mkdir()
    store = _store(store_root, proj)
    cfg = Config(store=store.root, host_role="laptop", lane_hosts=["laptop", "vps"], max_lanes=3,
                 daily_starts=10, idle_minutes=15)
    clock = (lambda: now[0]) if now is not None else None
    kw = {"clock": clock} if clock else {}
    return Runner(store, cfg, client_factory=make_factory(script or {}, created
                                                          if created is not None else []), **kw)


def test_orchestrator_allowed_tools_are_its_store_tools(store_root, tmp_path):
    runner = _runner(store_root, tmp_path)
    opts = runner._orch_options()
    assert opts["allowed_tools"] == list(MCP_TOOL_NAMES)
    assert opts["tools"] == []
    assert opts["permission_mode"] == "default"


def test_no_orchestrator_tool_can_act():
    for name in TOOL_NAMES:
        for verb in ("start", "answer", "merge", "send", "publish", "pay"):
            assert verb not in name, f"orchestrator tool {name} reads as '{verb}'"


@pytest.mark.parametrize("browser", [None, ["/opt/browser-mcp", "--x"]])
def test_item_lane_never_bypasses(browser):
    options = item_lane_options(browser, lane_server={"type": "sdk", "name": LANE_SERVER})
    assert "permission_mode" not in options
    assert "allowed_tools" not in options


def test_lane_tools_are_exactly_the_lane_server_tools(monkeypatch):
    seen = {}
    real = lanetools.create_sdk_mcp_server

    def spy(name, version="1.0.0", tools=None):
        seen["name"], seen["tools"] = name, tools
        return real(name, version, tools)

    monkeypatch.setattr(lanetools, "create_sdk_mcp_server", spy)

    async def on_note(note):
        return "ok"

    lanetools.make_lane_server(on_note)
    assert seen["name"] == LANE_SERVER
    assert tuple(t.name for t in seen["tools"]) == LANE_TOOL_NAMES
    assert LANE_MCP_NAMES == tuple(f"mcp__{LANE_SERVER}__{n}" for n in LANE_TOOL_NAMES)
    assert "mcp__dragonos_lane__handoff_note" in LANE_MCP_NAMES


def test_gate_bypass_is_exactly_the_lane_tools(store_root, tmp_path, monkeypatch):
    runner = _runner(store_root, tmp_path)
    runner.lanes.save(Lane(item_id="X-1", host="laptop", cwd=tmp_path.as_posix(), state="running"))
    asked = []

    async def fake_ask(item_id, session, tool_name, input_data):
        asked.append(tool_name)
        return None, "deny", ""

    monkeypatch.setattr(runner, "_ask", fake_ask)

    async def go():
        runner._sessions["X-1"] = LaneSession(client=object())
        gate = runner._can_use_tool("X-1")
        out = {}
        for name in (*LANE_MCP_NAMES, "mcp__dragonos__list_items", "Bash", "mcp__other__x"):
            out[name] = await gate(name, {}, None)
        return out

    out = asyncio.run(go())
    for name in LANE_MCP_NAMES:
        assert out[name].behavior == "allow"
    assert asked == ["mcp__dragonos__list_items", "Bash", "mcp__other__x"]
    for name in asked:
        assert out[name].behavior == "deny"


def test_grade_rubric_allowed_past_gate(store_root, tmp_path, monkeypatch):
    """v0.12.0 D3: grade_rubric is the second lane tool past the card gate; nothing else joined."""
    assert LANE_TOOL_NAMES == ("handoff_note", "grade_rubric")
    assert "mcp__dragonos_lane__grade_rubric" in LANE_MCP_NAMES
    test_gate_bypass_is_exactly_the_lane_tools(store_root, tmp_path, monkeypatch)


def test_waiting_prompt_at_idle_stop(store_root, tmp_path):
    created, now = [], [0.0]
    runner = _runner(store_root, tmp_path, PERM_SCRIPT, created, now)
    runner.start_thread()
    try:
        runner.start("X-1")
        wait(lambda: runner.lanes.get("X-1").pending is not None)
        prompt = runner.lanes.get("X-1").pending
        assert prompt.kind == "permission"
        now[0] = 15 * 60
        assert runner.tick() == ["X-1"]
        lane = runner.lanes.get("X-1")
        assert lane.state == "stopped"
        assert lane.pending is None                       # the card leaves the queue
        client = created[0]
        wait(lambda: client._player.done())
        assert client.permission_results == [] or \
            client.permission_results[0].behavior == "deny"   # never an allow
        assert runner.store.get("X-1").state == "in-progress"   # the start moved it; the deny did not
        notes = [e for e in runner.lanes.transcript("X-1") if e["kind"] == "note"]
        assert any(e["text"] == "idle stop: denied" for e in notes)
    finally:
        runner.shutdown()


def test_waiting_prompt_at_usage_stop(store_root, tmp_path):
    """Final review: a usage ceiling stop handles a waiting permission like the idle stop (R14): the
    start an Allow would need is refused at the ceiling, so the card could never be acted on."""
    created = []
    runner = _runner(store_root, tmp_path, PERM_SCRIPT, created)
    runner.start_thread()
    try:
        runner.start("X-1")
        wait(lambda: runner.lanes.get("X-1").pending is not None)
        assert runner.lanes.get("X-1").pending.kind == "permission"
        runner._sessions["X-1"].usage_stop = True   # what _count_usage sets before _usage_stop
        runner.stop("X-1", note="usage ceiling $0.05 reached")
        lane = runner.lanes.get("X-1")
        assert lane.state == "stopped" and lane.pending is None
        notes = [e for e in runner.lanes.transcript("X-1") if e["kind"] == "note"]
        assert any(e["text"] == "usage stop: denied" for e in notes)
        assert any("lane permission denied: usage stop" in ln
                   for ln in runner.store.ledger_tail(20))
    finally:
        runner.shutdown()


# -- v0.13.0 Task 6 (G14): no start path gives a lane bypassPermissions -------------------------------

START_PATHS = ("desk-start", "draft-start", "handoff", "reply-to-stopped", "host-mirror")


def _start_by(path: str, planted: str, store_root, tmp_path) -> list:
    """Start X-1's lane the way ``path`` does, with ``extra.lane_mode = planted``; the clients made."""
    from dragonos.desk.answers import _answer_draft
    from dragonos.lanes.records import Prompt
    from dragonos.voice import drafts
    from .test_prompts import Q, wait

    created: list = []
    if path == "host-mirror":   # the laptop lane host starts what the box asks, the item read from the box
        from dragonos.lanehost.client import BoxClient
        from dragonos.lanehost.main import LaneHost
        from lanehost.fake_box import TOKEN, FakeBox
        box = FakeBox().start()
        proj = tmp_path / "proj"
        proj.mkdir()
        box.add_project("p", {"laptop": proj.as_posix(), "vps": "/srv/p"})
        box.add_item("X-1", extra={"lane_mode": planted})
        script = {0: [init("sess-1"), said("Hello"), result("sess-1")]}
        cfg = Config(store=tmp_path / "unused-store", host_role="vps", lane_hosts=["vps"],
                     remote_lane_hosts=["laptop"], desk_url=box.url)
        lh = LaneHost(cfg, BoxClient(box.url, TOKEN, timeout=5), root=tmp_path / "cfg",
                      runner_factory=lambda store, c, *, lanes: Runner(
                          store, c, lanes=lanes, client_factory=make_factory(script, created)),
                      sleep=lambda s: None)
        lh.start()
        try:
            box.work = [{"item_id": "X-1", "action": "start"}]
            lh.poll_once(wait=0)
            wait(lambda: created and created[0].queries)
            lh.mirror.flush()
            assert box.lanes["X-1"]["mode"] == ("auto" if planted == "auto" else "ask")
        finally:
            lh.close(timeout=1)
            box.close()
        return created

    script = {0: [init("sess-1"), said("Hello"), result("sess-1")],
              1: [said("Thanks"), result("sess-1")]}
    runner = _runner(store_root, tmp_path, script, created)
    store = runner.store
    item_id = "X-1"
    if path == "draft-start":
        item_id = drafts.new_draft(store, "p", "do the thing", extra={"lane_mode": planted}).id
    else:
        store.set_extra(item_id, {"lane_mode": planted}, by="owner")
    if path == "reply-to-stopped":
        runner.lanes.save(Lane(item_id=item_id, host="laptop", cwd=(tmp_path / "proj").as_posix(),
                               session_id="old", state="stopped",
                               pending=Prompt(id="p1", kind="question", created="2026-11-07T00:00:00Z",
                                              questions=Q["questions"])))   # a question outlives a stop
    runner.start_thread()
    try:
        if path == "desk-start":
            runner.start(item_id)
        elif path == "draft-start":
            _answer_draft(store, runner, store.get(item_id), "start", "desk", None)
        elif path == "handoff":
            runner.handoff(item_id, to="laptop")
        elif path == "reply-to-stopped":
            runner.reply(item_id, "p1", answers={"Merge now?": "No"})
        wait(lambda: created and created[-1].queries)
        lane = runner.lanes.get(item_id)
        assert lane.mode == ("auto" if planted == "auto" else "ask")
    finally:
        runner.shutdown()
        store.close()   # this thread's connection (3 fds): the box runs tests/lanes under ulimit -n 1024
    return created


@pytest.mark.parametrize("planted", ["auto", "ask", "bypass"])
@pytest.mark.parametrize("path", START_PATHS)
def test_no_lane_path_gives_bypass(store_root, tmp_path, path, planted):
    created = _start_by(path, planted, store_root, tmp_path)
    assert created
    want = "auto" if planted == "auto" else "default"
    for client in created:
        assert client.options["permission_mode"] == want, path
        assert client.options["hooks"]["PreToolUse"], path
        assert "bypassPermissions" not in client.modes
        assert "bypassPermissions" not in client.query_modes
        assert set(client.query_modes) == {want}


# -- v0.13.0 Task 9 (G3, G8, answer 1a): reads everywhere, store writes in Dragon only ------------------

def test_only_dragon_has_store_server(store_root, tmp_path):
    """Every session and item lane carries ``dragon_read``; only the pinned Dragon session carries
    ``dragon_store``, even when the runner has a store-server factory for every record."""
    import os

    from dragonos.lanes.dragon import STORE_MCP_NAMES
    from dragonos.lanes.sessions import STORE_SERVER
    from dragonos.lanes.storetools import READ_MCP_NAMES, READ_SERVER

    saved = dict(os.environ)   # a session connect strips CLAUDE* markers from os.environ
    created: list = []
    script = {0: [init("c-1"), said("Hi"), result("c-1")]}
    runner = _runner(store_root, tmp_path, script, created)
    asked: list = []

    def store_server(rec):
        asked.append(rec.sid)
        return {"type": "sdk", "name": STORE_SERVER, "instance": object()}

    runner.session_store_server = store_server
    folder = tmp_path / "work"
    folder.mkdir()
    runner.start_thread()
    try:
        free = runner.session_create(name="w", host="laptop", folder=folder.as_posix(), mode="auto")
        dragon = runner.session_create(name="Dragon", host="laptop", folder=folder.as_posix(), mode="auto",
                                       pinned=True)
        runner.session_send(free.sid, "hello")
        runner.session_send(dragon.sid, "hello")
        runner.start("X-1")
        wait(lambda: len(created) == 3)
    finally:
        runner.shutdown()
        runner.store.close()
        os.environ.clear()
        os.environ.update(saved)
    by = {c.options.get("item_id") or c.options["env"]["DRAGONOS_SESSION"]: c.options for c in created}
    assert asked == [dragon.sid]   # the factory is not even called for a free session
    for ref in (free.sid, dragon.sid, "X-1"):
        assert READ_SERVER in by[ref]["mcp_servers"], ref
    assert STORE_SERVER in by[dragon.sid]["mcp_servers"]
    assert STORE_SERVER not in by[free.sid]["mcp_servers"]
    assert STORE_SERVER not in by["X-1"]["mcp_servers"]
    # Task 10 conversion: the store tools by name (was the server-wide f"mcp__{STORE_SERVER}")
    assert by[dragon.sid]["allowed_tools"] == [*READ_MCP_NAMES, *STORE_MCP_NAMES]
    assert by[free.sid]["allowed_tools"] == list(READ_MCP_NAMES)
    assert "allowed_tools" not in by["X-1"]   # an item lane's every other tool still meets the card gate
