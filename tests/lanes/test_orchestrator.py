"""The orchestrator session: timed ticks, pause after idle ticks, owner wake-up, brief override."""
import asyncio
import sys
import threading
import time
from dataclasses import asdict

import pytest
from claude_agent_sdk import PermissionResultDeny

import dragonos.lanes.runner as runner_mod
from dragonos.config import Config
from dragonos.lanes.runner import ORCHESTRATOR_ID, Runner
from dragonos.orchestrator.tools import MCP_TOOL_NAMES, Changes
from dragonos.store.store import Store
from .fake import FakeClient, init, make_factory, result, said

TICK_LINE = "Tick: filed 0, recommended 0, closed 0, done-checks 0, notes 0, brief no."


def wait(cond, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return
        time.sleep(0.01)
    raise AssertionError("condition not met in time")


def _turn(line=TICK_LINE):
    return [init("orch-1"), said(f"Looked around.\n{line}"), result("orch-1")]


@pytest.fixture
def script():
    return {n: _turn() for n in range(12)}


@pytest.fixture
def created():
    return []


@pytest.fixture
def clock():
    return [1000.0]


@pytest.fixture
def hour():
    return [0]   # before brief_hour: no brief due unless a test says so


@pytest.fixture
def factory_kw():
    return {}   # make_factory keywords (fail_connects, gate) a test may parametrize


@pytest.fixture
def runner(store_root, script, created, clock, hour, factory_kw, monkeypatch):
    monkeypatch.setattr(runner_mod, "TICK_SECONDS", 0.01)
    store = Store(store_root)
    cfg = Config(store=store.root, host_role="laptop", lane_hosts=["laptop"], max_lanes=3,
                 daily_starts=20, idle_minutes=15, orchestrator=True, tick_minutes=20,
                 idle_ticks=3, brief_hour=7)
    r = Runner(store, cfg, client_factory=make_factory(script, created, **factory_kw),
               clock=lambda: clock[0], local_hour=lambda: hour[0])
    r.start_thread()
    yield r
    r.shutdown()


def test_runner_default_hour_uses_clock(store_root, monkeypatch):
    """Plan 5b R1: the brief hour reads the one process clock (the configured timezone)."""
    from datetime import datetime, timedelta, timezone

    from dragonos import clock as clock_mod
    monkeypatch.setattr(clock_mod, "now",
                        lambda name=None: datetime(2026, 10, 31, 5, 0, tzinfo=timezone(timedelta(hours=-5))))
    store = Store(store_root)
    try:
        assert Runner(store, Config(store=store.root)).local_hour() == 5
    finally:
        store.close()


def _lane(runner):
    return runner.lanes.get(ORCHESTRATOR_ID)


def _orch(runner):
    lane = _lane(runner)
    return (lane.orch or {}) if lane else {}


def _ticks(runner):
    return _orch(runner).get("ticks_today", 0)


def _state(runner):
    lane = _lane(runner)
    return lane.state if lane else None


def _advance(clock, minutes=20):
    clock[0] += minutes * 60


def _ledger_count(runner, text):
    return sum(1 for ln in runner.store.ledger_tail(200) if text in ln)


def _pause(runner, clock):
    """Three idle ticks: the first runs at start, two more on the clock."""
    wait(lambda: _ticks(runner) == 1)
    for n in (2, 3):
        _advance(clock)
        wait(lambda: _ticks(runner) == n)
    wait(lambda: _orch(runner).get("paused") == "3 idle ticks")


def test_first_tick_starts_orchestrator_with_tools_and_prompt(runner, created):
    wait(lambda: _ticks(runner) == 1)
    options = created[0].options
    assert options["item_id"] == "orchestrator"
    assert options["cwd"].endswith("orchestrator")
    assert "dragonos" in options["mcp_servers"]
    assert options["allowed_tools"] == list(MCP_TOOL_NAMES)
    assert options["session_id"] and "resume" not in options
    assert created[0].queries[0].startswith("Tick at")
    assert "Brief due: no" in created[0].queries[0]
    assert (runner.store.root / "orchestrator" / "CLAUDE.md").exists()
    orch = _orch(runner)
    assert orch["idle_ticks"] == 1 and orch["paused"] == "" and orch["last_tick"]
    assert orch["last_summary"] == TICK_LINE
    assert _ledger_count(runner,
                         f"orchestrator · tick · by: orchestrator · orchestrator tick: {TICK_LINE}") == 1
    assert _ledger_count(runner, "orchestrator · tick · by: dragonos · lane started") == 1
    budget = runner.budget()
    assert len(created) == 1 and runner.live_ids() == [ORCHESTRATOR_ID]
    assert budget["live"] == 0 and budget["orchestrator"] == "idle"   # item lanes only
    assert budget["ticks_today"] == 1 and budget["tick_ceiling"] == 48
    assert runner.is_offline(ORCHESTRATOR_ID) is False


@pytest.mark.parametrize("script", [{0: [init("orch-1"), said("thinking")]}])
def test_tick_skipped_while_turn_running(runner, created, clock):
    wait(lambda: len(created) == 1 and created[0].queries and _state(runner) == "running")
    _advance(clock)
    time.sleep(0.1)   # many ticker passes: none starts a tick mid-turn
    view = runner.tick_now()
    assert view["state"] == "running"
    wait(lambda: _ledger_count(runner, "tick skipped: turn running") == 1)
    assert len(created) == 1 and len(created[0].queries) == 1
    assert _state(runner) == "running"


def test_idle_ticks_pause_and_owner_action_clears(runner, created, clock):
    _pause(runner, clock)
    assert _orch(runner)["idle_ticks"] == 3
    wait(lambda: _ledger_count(runner, "orchestrator paused: 3 idle ticks") == 1)
    _advance(clock)
    time.sleep(0.1)
    assert _ticks(runner) == 3   # paused: the due tick does not run
    runner.notify_owner_action("answer")
    orch = _orch(runner)
    assert orch["paused"] == "" and orch["idle_ticks"] == 0
    assert _ledger_count(runner, "orchestrator · tick · by: dragonos · orchestrator woken: answer") == 1
    wait(lambda: _ticks(runner) == 4)
    assert "Resumed after pause: 3 idle ticks" in created[-1].queries[-1]


def test_owner_action_clears_pause(runner, created, clock):
    _pause(runner, clock)
    runner.notify_owner_action("start X-1")
    assert _orch(runner)["paused"] == ""
    assert _ledger_count(runner, "orchestrator woken: start X-1") == 1
    _advance(clock)
    wait(lambda: _ticks(runner) == 4)
    assert _orch(runner)["idle_ticks"] == 1
    runner.notify_owner_action("answer")   # nothing paused: no extra ledger line
    assert _ledger_count(runner, "orchestrator woken") == 1


_GATE = threading.Event()


@pytest.mark.parametrize("script", [{
    0: _turn(),
    1: [init("orch-1"), ("hold", _GATE), said("Tick: filed 1, recommended 0, closed 0, "
                                              "done-checks 0, notes 0, brief no."),
        result("orch-1")],
}])
def test_changes_reset_idle_counter(runner, created, clock):
    _GATE.clear()
    wait(lambda: _ticks(runner) == 1)
    assert _orch(runner)["idle_ticks"] == 1
    changes = runner._orch_changes
    changes.notes = 2   # a desk-driven turn's leftovers: the next tick zeroes them in place
    _advance(clock)
    wait(lambda: len(created[0].queries) == 2)
    assert runner._orch_changes is changes and not changes.any()
    changes.filed = 1   # as file_item would
    _GATE.set()
    wait(lambda: _ticks(runner) == 2)
    assert _orch(runner)["idle_ticks"] == 0
    assert runner.orchestrator_view()["changes"]["filed"] == 1
    assert _orch(runner)["last_summary"].startswith("Tick: filed 1")
    assert len(created) == 1


def test_ticks_on_a_live_session_are_plain_sends(runner, created, clock):
    wait(lambda: _ticks(runner) == 1)
    _advance(clock, 120)   # far past idle_minutes: the orchestrator is not idle-stopped
    wait(lambda: _ticks(runner) == 2)
    assert len(created) == 1 and len(created[0].queries) == 2
    assert created[0].queries[1].startswith("Tick at")
    assert runner.lanes.starts_today("laptop") == 1 and runner.budget()["today"] == 1
    assert _state(runner) == "idle" and runner.live_ids() == [ORCHESTRATOR_ID]
    assert _ledger_count(runner, "lane stopped") == 0


def test_tick_ceiling_skips_ticks(runner, created, clock):
    wait(lambda: _ticks(runner) == 1)
    runner.cfg.tick_ceiling = 1
    _advance(clock)
    wait(lambda: _ledger_count(runner, "tick skipped: tick ceiling") == 1)
    time.sleep(0.1)
    assert _ledger_count(runner, "tick skipped: tick ceiling") == 1   # once a day, not per pass
    runner.tick_now()
    wait(lambda: _ledger_count(runner, "tick skipped: tick ceiling") == 2)
    assert _ticks(runner) == 1 and len(created[0].queries) == 1


def test_max_lanes_counts_item_lanes_only(runner, created):
    from dragonos.store.items import Item
    from dragonos.store.projects import Project
    wait(lambda: _ticks(runner) == 1)
    proj = runner.store.root.parent / "proj"
    proj.mkdir()
    runner.store.save_project(Project(slug="p", path=proj.as_posix(), name="P", host="laptop"))
    runner.store.save(Item(id="X-1", kind="task", state="open", title="Do", project="p"))
    runner.cfg.max_lanes = 1
    runner.start("X-1")
    assert sorted(runner.live_ids()) == sorted([ORCHESTRATOR_ID, "X-1"])
    assert runner.budget()["live"] == 1 and runner.budget()["orchestrator"] == "idle"


_HUNG = threading.Event()


@pytest.mark.parametrize("script", [{0: [init("orch-1"), ("hold", _HUNG), result("orch-1")]}])
def test_hung_turn_is_ledgered_hourly(runner, created, clock):
    _HUNG.clear()
    try:
        wait(lambda: created and created[0].queries and _state(runner) == "running")
        _advance(clock)
        wait(lambda: _ledger_count(runner, "orchestrator turn running for 20 min") == 1)
        time.sleep(0.1)   # many more skipped passes
        assert _ledger_count(runner, "orchestrator turn running for") == 1
        _advance(clock, 59)
        time.sleep(0.1)
        assert _ledger_count(runner, "orchestrator turn running for") == 1   # not yet an hour
        _advance(clock, 1)
        wait(lambda: _ledger_count(runner, "orchestrator turn running for 80 min") == 1)
    finally:
        _HUNG.set()
    wait(lambda: _ticks(runner) == 1)


def test_brief_due_runs_tick_despite_pause(runner, created, clock, hour):
    _pause(runner, clock)
    hour[0] = 8   # past brief_hour, and no briefs/<today>.md exists
    _advance(clock)
    wait(lambda: _ticks(runner) == 4)
    assert "Brief due: yes" in created[-1].queries[-1]
    assert _ledger_count(runner, "orchestrator woken: brief due") == 1
    # The override is once a day: idle again, paused again, the brief still due -> no tick.
    # (Tick 4 wrote the fallback brief; removing it keeps the brief due.)
    from dragonos.lanes.records import _local_today
    brief = runner.store.root / "briefs" / f"{_local_today()}.md"
    wait(brief.exists)
    brief.unlink()
    for n in (5, 6):
        _advance(clock)
        wait(lambda: _ticks(runner) == n)
    wait(lambda: _orch(runner).get("paused") == "3 idle ticks")
    for f in (runner.store.root / "briefs").glob("*.md"):
        f.unlink()   # ticks 5 and 6 were told the brief is due and wrote fallbacks too
    _advance(clock)
    time.sleep(0.1)
    assert _ticks(runner) == 6


@pytest.mark.parametrize("script", [{0: [
    init("orch-1"),
    ("ask", {"questions": [{"question": "Which?", "header": "Pick",
                            "options": [{"label": "A"}, {"label": "B"}],
                            "multiSelect": False}]}),
    ("permission", "Bash", {"command": "git push"}),
    said(TICK_LINE), result("orch-1")]}])
def test_orchestrator_ask_user_question_denied(runner, created):
    wait(lambda: _ticks(runner) == 1)
    outcomes = created[0].permission_results
    assert len(outcomes) == 2 and all(isinstance(o, PermissionResultDeny) for o in outcomes)
    assert outcomes[0].message == "the orchestrator files items instead of asking; use file_item"
    assert outcomes[1].message == "orchestrator tools only"
    assert _lane(runner).pending is None
    assert not any(e["kind"] == "prompt" for e in runner.lanes.transcript(ORCHESTRATOR_ID))


def test_budget_exhausted_tick_is_ledgered_not_raised(runner, created, clock):
    wait(lambda: _ticks(runner) == 1)
    runner.stop(ORCHESTRATOR_ID)
    runner.cfg.daily_starts = 1
    _advance(clock)
    wait(lambda: _ledger_count(runner, "tick skipped: daily start ceiling reached (1)") == 1)
    time.sleep(0.05)
    assert _ledger_count(runner, "tick skipped") == 1   # not retried every ticker pass
    for _ in range(3):   # later due ticks the same day: skipped, but not ledgered again
        _advance(clock)
        time.sleep(0.05)
    assert _ledger_count(runner, "tick skipped") == 1
    runner.tick_now()   # no exception to the caller either
    wait(lambda: _ledger_count(runner, "tick skipped: daily start ceiling reached (1)") == 2)
    assert len(created) == 1 and _state(runner) == "stopped" and _ticks(runner) == 1


def test_orchestrator_view_shape(runner):
    wait(lambda: _ticks(runner) == 1)
    view = runner.orchestrator_view()
    assert set(view) == {"enabled", "state", "paused", "last_tick", "last_summary",
                         "next_tick_in", "ticks_today", "changes", "brief_hour", "tick_minutes",
                         "tick_ceiling"}
    assert view["tick_ceiling"] == 48
    assert view["enabled"] is True and view["state"] == "idle" and view["paused"] == ""
    assert view["last_tick"] and view["last_summary"] == TICK_LINE
    assert view["next_tick_in"] == 20 * 60 and view["ticks_today"] == 1
    assert view["changes"] == asdict(Changes())
    assert view["brief_hour"] == 7 and view["tick_minutes"] == 20
    lane_view = runner.view(ORCHESTRATOR_ID)
    assert lane_view["offline"] is False and lane_view["transcript"]
    runner.cfg.orchestrator = False
    off = runner.orchestrator_view()
    assert off["enabled"] is False and off["next_tick_in"] is None


def test_sdk_factory_passes_mcp_servers_and_allowed_tools(tmp_path):
    from dragonos.lanes.runner import _sdk_factory
    base = {"item_id": "orchestrator", "cwd": tmp_path.as_posix(), "session_id": "s",
            "cli_path": None}
    client = _sdk_factory({**base, "mcp_servers": {"dragonos": {"type": "sdk", "name": "d"}},
                           "allowed_tools": list(MCP_TOOL_NAMES)}, None)
    assert client.options.allowed_tools == list(MCP_TOOL_NAMES)
    assert set(client.options.mcp_servers) == {"dragonos"}
    plain = _sdk_factory(base, None)
    assert plain.options.allowed_tools == [] and not plain.options.mcp_servers


def test_orchestrator_session_is_confined(runner, created):
    """C1: no built-in tools, project settings only, only the dragonos MCP server."""
    from dragonos.lanes.runner import _sdk_factory
    wait(lambda: _ticks(runner) == 1)
    options = created[0].options
    assert options["tools"] == []   # no built-ins: the MCP tools are its whole surface
    assert options["setting_sources"] == ["project"]
    assert options["strict_mcp_config"] is True and options["permission_mode"] == "default"
    assert options["env"] == {"DRAGONOS_LANE": "orchestrator",
                              "ENABLE_CLAUDEAI_MCP_SERVERS": "false"}
    client = _sdk_factory({**options, "cli_path": None}, None)
    assert client.options.tools == []
    assert client.options.setting_sources == ["project"]
    assert client.options.strict_mcp_config is True
    assert client.options.permission_mode == "default"
    assert client.options.env == {"DRAGONOS_LANE": "orchestrator",
                                  "ENABLE_CLAUDEAI_MCP_SERVERS": "false"}
    assert client.options.allowed_tools == list(MCP_TOOL_NAMES)
    assert set(client.options.mcp_servers) == {"dragonos"}


def test_item_lane_options_isolate_from_the_host_config(runner, created):
    from dragonos.lanes.runner import _sdk_factory
    from dragonos.store.items import Item
    from dragonos.store.projects import Project
    wait(lambda: _ticks(runner) == 1)
    proj = runner.store.root.parent / "proj"
    proj.mkdir()
    runner.store.save_project(Project(slug="p", path=proj.as_posix(), name="P", host="laptop"))
    runner.store.save(Item(id="X-1", kind="task", state="open", title="Do", project="p"))
    runner.start("X-1")
    options = next(c.options for c in created if c.options["item_id"] == "X-1")
    # The orchestrator's tool surface stays its own: item lanes keep Claude Code's built-in tools.
    for key in ("tools", "allowed_tools"):
        assert key not in options
    # v0.13.0 Task 6 (G14): the task's lane mode, ask here (never bypass), and the modes hook.
    assert options["permission_mode"] == "default" and options["hooks"]["PreToolUse"]
    # Plan 5e R10: the lane's own in-process server (handoff_note) is always there; v0.13.0 Task 9 (R13,
    # conversion): plus the read-only store tools every session has (dragon_read), nothing else.
    from dragonos.lanes.lanetools import LANE_SERVER
    from dragonos.lanes.storetools import READ_SERVER
    assert set(options["mcp_servers"]) == {LANE_SERVER, READ_SERVER}
    assert options["mcp_servers"][LANE_SERVER]["type"] == "sdk"
    assert options["mcp_servers"][READ_SERVER]["type"] == "sdk"
    client = _sdk_factory(options, None)
    assert client.options.tools is None and client.options.permission_mode == "default"
    assert set(client.options.mcp_servers) == {LANE_SERVER, READ_SERVER}
    assert client.options.allowed_tools == []
    # But none of the host's own Claude Code setup: user hooks/plugins, MCP servers, connectors.
    assert client.options.setting_sources == ["project"]
    assert client.options.strict_mcp_config is True
    env = dict(client.options.env)   # Task 7: plus the lane's own temp dir
    assert env.pop("TMPDIR") == env.pop("TEMP") == env.pop("TMP")
    assert env == {"DRAGONOS_LANE": "X-1", "ENABLE_CLAUDEAI_MCP_SERVERS": "false"}


def _browser_item(runner):
    from dragonos.store.items import Item
    from dragonos.store.projects import Project
    proj = runner.store.root.parent / "proj"
    proj.mkdir()
    runner.store.save_project(Project(slug="p", path=proj.as_posix(), name="P", host="laptop"))
    runner.store.save(Item(id="X-1", kind="task", state="open", title="Do", project="p"))


def test_item_lane_options_carry_the_browser_server(runner, created):
    from dragonos.lanes.context import BROWSER_LINE
    from dragonos.lanes.runner import _sdk_factory
    wait(lambda: _ticks(runner) == 1)
    _browser_item(runner)
    runner.cfg.browser_mcp = ["/opt/dragonos/bin/browser-mcp", "--x"]
    runner.start("X-1")
    lane_client = next(c for c in created if c.options["item_id"] == "X-1")
    options = lane_client.options
    from dragonos.lanes.lanetools import LANE_SERVER
    from dragonos.lanes.storetools import READ_SERVER
    browser = {"command": "/opt/dragonos/bin/browser-mcp", "args": ["--x"]}
    assert set(options["mcp_servers"]) == {"browser", LANE_SERVER, READ_SERVER}   # Task 9 conversion (R13)
    assert options["mcp_servers"]["browser"] == browser
    server = dict(options["mcp_servers"])
    # a later config edit does not reach the lane's options
    runner.cfg.browser_mcp.append("--later")
    assert options["mcp_servers"]["browser"] == browser
    # R10: CLI deny rules, so a project's settings.json cannot allow the denied tools
    from dragonos.lanes.runner import BROWSER_DENY_TOOLS
    assert options["disallowed_tools"] == sorted(BROWSER_DENY_TOOLS)
    assert "mcp__browser__browser_network_request" in options["disallowed_tools"]
    client = _sdk_factory(options, None)
    assert client.options.disallowed_tools == options["disallowed_tools"]
    assert client.options.mcp_servers == server
    assert client.options.strict_mcp_config is True
    assert client.options.setting_sources == ["project"]
    assert client.options.allowed_tools == [] and client.options.tools is None
    env = dict(client.options.env)   # Task 7: plus the lane's own temp dir
    assert env.pop("TMPDIR") == env.pop("TEMP") == env.pop("TMP")
    assert env == {"DRAGONOS_LANE": "X-1", "ENABLE_CLAUDEAI_MCP_SERVERS": "false"}
    wait(lambda: len(lane_client.queries) >= 1)
    assert BROWSER_LINE in lane_client.queries[0]


def test_item_lane_without_browser_gets_no_browser_line(runner, created):
    from dragonos.lanes.context import BROWSER_LINE
    wait(lambda: _ticks(runner) == 1)
    _browser_item(runner)
    runner.start("X-1")
    lane_client = next(c for c in created if c.options["item_id"] == "X-1")
    assert "disallowed_tools" not in lane_client.options   # R10 deny rules only with a browser
    wait(lambda: len(lane_client.queries) >= 1)
    assert BROWSER_LINE not in lane_client.queries[0]


def test_orchestrator_lane_never_gets_the_browser(store_root, script, created, clock, hour,
                                                  monkeypatch):
    monkeypatch.setattr(runner_mod, "TICK_SECONDS", 0.01)
    store = Store(store_root)
    cfg = Config(store=store.root, host_role="laptop", lane_hosts=["laptop"], max_lanes=3,
                 daily_starts=20, idle_minutes=15, orchestrator=True, tick_minutes=20,
                 idle_ticks=3, brief_hour=7, browser_mcp=["/opt/dragonos/bin/browser-mcp"])
    r = Runner(store, cfg, client_factory=make_factory(script, created),
               clock=lambda: clock[0], local_hour=lambda: hour[0])
    r.start_thread()
    try:
        wait(lambda: _ticks(r) == 1)
        orch = next(c for c in created if c.options["item_id"] == ORCHESTRATOR_ID)
        assert "dragonos" in orch.options["mcp_servers"]
        assert "browser" not in orch.options["mcp_servers"]
    finally:
        r.shutdown()


def test_torn_orchestrator_lane_keeps_status_up(runner, caplog, login):
    import json
    import urllib.request

    from dragonos.desk.server import make_server
    wait(lambda: _ticks(runner) == 1)
    path = runner.lanes.dir(ORCHESTRATOR_ID) / "lane.yml"
    path.write_text("item_id: orchestrator\norch: {paused: [\n", encoding="utf-8")
    budget = runner.budget()
    assert budget["orchestrator"] == "off" and budget["ticks_today"] == 0
    runner.cfg.port = 0
    server = make_server(runner.store, runner.cfg, runner=runner)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05},
                              daemon=True)
    thread.start()
    try:
        host, port = server.server_address[:2]
        login(server)   # every /api route needs a session (Plan 5)
        for path_ in ("/api/status", "/api/orchestrator"):
            with urllib.request.urlopen(f"http://{host}:{port}{path_}", timeout=5) as r:
                assert r.status == 200
                body = json.loads(r.read().decode("utf-8"))
            if path_ == "/api/status":
                assert body["lanes"]["orchestrator"] == "off"
                assert body["orchestrator"]["state"] == "off"
            else:
                assert body["state"] == "off"
        req = urllib.request.Request(f"http://{host}:{port}/api/orchestrator/tick", data=b"{}",
                                     method="POST",
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as r:
            assert r.status == 202
            assert json.loads(r.read().decode("utf-8"))["state"] == "off"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert "unreadable" in caplog.text


# -- final whole-branch review: I2 (failing ticks) and the fallback brief ------------------

_FAILED = "3 failed ticks: LaneError: lane failed to start: connect refused"


@pytest.mark.parametrize("factory_kw", [{"fail_connects": 9}])
def test_three_failed_ticks_pause(runner, created, clock):
    wait(lambda: _orch(runner).get("failed_ticks") == 1)
    assert _orch(runner)["paused"] == ""
    _advance(clock)
    wait(lambda: _orch(runner).get("failed_ticks") == 2)
    _advance(clock)
    wait(lambda: _orch(runner).get("paused") == _FAILED)
    wait(lambda: _ledger_count(runner, f"orchestrator · tick · by: dragonos · orchestrator "
                                       f"paused: {_FAILED}") == 1)
    assert runner.orchestrator_view()["paused"] == _FAILED
    _advance(clock)
    time.sleep(0.1)
    assert len(created) == 3 and _ticks(runner) == 0   # paused: no more attempts
    runner.notify_owner_action("answer")
    assert _orch(runner)["failed_ticks"] == 0 and _orch(runner)["paused"] == ""


@pytest.mark.parametrize("factory_kw", [{"fail_connects": 2}])
def test_successful_tick_resets_failed_ticks(runner, created, clock):
    wait(lambda: _orch(runner).get("failed_ticks") == 1)
    _advance(clock)
    wait(lambda: _orch(runner).get("failed_ticks") == 2)
    _advance(clock)
    wait(lambda: _ticks(runner) == 1)
    assert _orch(runner)["failed_ticks"] == 0 and _orch(runner)["paused"] == ""


def _error_turn(n):
    from claude_agent_sdk import ResultMessage
    return [init("orch-1"), said("trying"),
            ResultMessage(subtype="error_during_execution", duration_ms=1, duration_api_ms=1,
                          is_error=True, num_turns=1, session_id="orch-1",
                          total_cost_usd=0.0, result=f"boom {n}")]


@pytest.mark.parametrize("script", [{n: _error_turn(n) for n in range(6)}])
def test_error_results_count_as_failed_ticks(runner, created, clock):
    wait(lambda: _ticks(runner) == 1)
    assert _orch(runner)["failed_ticks"] == 1
    for n in (2, 3):
        _advance(clock)
        wait(lambda: _ticks(runner) == n)
    assert _orch(runner)["paused"] == "3 failed ticks: boom 2"
    # The lane record is saved before its ledger note: wait for the note.
    wait(lambda: _ledger_count(runner, "orchestrator paused: 3 failed ticks: boom 2") == 1)
    assert _ledger_count(runner, "orchestrator paused: 3 idle ticks") == 0


def test_failed_resume_starts_fresh_next_tick(runner, created, clock):
    wait(lambda: _ticks(runner) == 1)
    runner.stop(ORCHESTRATOR_ID)
    assert _lane(runner).session_id == "orch-1"
    base = runner.client_factory

    def factory(options, can_use_tool):
        client = base(options, can_use_tool)
        if options.get("resume"):
            client.connect_error = RuntimeError("no conversation found")
        return client
    runner.client_factory = factory
    _advance(clock)
    wait(lambda: _orch(runner).get("failed_ticks") == 1)
    assert created[1].options["resume"] == "orch-1"
    assert _lane(runner).session_id is None
    _advance(clock)
    wait(lambda: _ticks(runner) == 2)
    assert "resume" not in created[2].options and created[2].options["session_id"]
    assert _orch(runner)["failed_ticks"] == 0


@pytest.mark.parametrize("hour", [[8]])
def test_fallback_brief_when_model_writes_none(runner, created):
    from dragonos.lanes.records import _local_today
    wait(lambda: _ticks(runner) == 1)
    assert "Brief due: yes" in created[0].queries[0]
    path = runner.store.root / "briefs" / f"{_local_today()}.md"
    wait(path.exists)
    assert path.read_text(encoding="utf-8").startswith(f"# Brief {_local_today()}")
    assert "From the orchestrator" not in path.read_text(encoding="utf-8")
    wait(lambda: _ledger_count(runner, "orchestrator · tick · by: dragonos · "
                                       "brief written by dragonos (fallback)") == 1)


@pytest.mark.parametrize("hour", [[8]])
@pytest.mark.parametrize("factory_kw", [{"fail_connects": 1}])
def test_fallback_brief_on_failed_tick(runner, created):
    from dragonos.lanes.records import _local_today
    wait(lambda: _orch(runner).get("failed_ticks") == 1)
    wait((runner.store.root / "briefs" / f"{_local_today()}.md").exists)
    # the file lands before its ledger note (as in the test above): wait for the note
    wait(lambda: _ledger_count(runner, "brief written by dragonos (fallback)") == 1)


_BRIEF_GATE = threading.Event()


@pytest.mark.parametrize("hour", [[8]])
@pytest.mark.parametrize("script", [{0: [init("orch-1"), ("hold", _BRIEF_GATE), said(TICK_LINE),
                                         result("orch-1")]}])
def test_no_fallback_when_model_wrote_the_brief(runner, created):
    _BRIEF_GATE.clear()
    wait(lambda: created and created[0].queries and runner._orch_changes is not None)
    runner._orch_changes.brief = True   # as render_brief would (the file is the model's)
    _BRIEF_GATE.set()
    wait(lambda: _ticks(runner) == 1)
    time.sleep(0.05)
    assert _ledger_count(runner, "fallback") == 0


_CARDS_GATE = threading.Event()


@pytest.mark.parametrize("script", [{0: [init("orch-1"), ("hold", _CARDS_GATE), said(TICK_LINE),
                                         result("orch-1")]}])
def test_tick_note_reports_cards(runner, created):
    """Plan 5c: the tick's own ledger note carries the card count; polish alone stays idle (C10)."""
    _CARDS_GATE.clear()
    wait(lambda: created and created[0].queries and runner._orch_changes is not None)
    # v0.12.0 D4: a fresh store is current, so the Cards instruction lives in the playbook step 6
    # and no longer rides the prompt (it does until the store is current: tests/orchestrator/test_playbook.py)
    assert "Cards:" not in created[0].queries[0]
    assert "set_card" in (runner.store.root / "orchestrator" / "CLAUDE.md").read_text(encoding="utf-8")
    runner._orch_changes.cards = 2   # as two set_card calls would
    _CARDS_GATE.set()
    wait(lambda: _ticks(runner) == 1)
    assert _ledger_count(
        runner, f"by: orchestrator · orchestrator tick: {TICK_LINE} · cards 2") == 1
    assert _orch(runner)["idle_ticks"] == 1
    assert _orch(runner)["last_summary"] == TICK_LINE      # the Tick line itself is unchanged


# -- Plan 4 carry-overs: no built-in tools; a stream error is a failed tick ----------------

def test_orchestrator_options_have_no_builtin_tools(runner):
    wait(lambda: _ticks(runner) == 1)
    opts = runner._orch_options()
    assert opts["tools"] == [] and opts["allowed_tools"] == list(MCP_TOOL_NAMES)
    for name in ("Read", "Glob", "Grep"):
        assert name not in opts["allowed_tools"]


_STREAM = "RuntimeError: stream broke"


@pytest.mark.parametrize("script", [{0: [init("orch-1"), said("working"),
                                         RuntimeError("stream broke")]}])
def test_stream_error_mid_tick_counts_as_failed(runner, created, clock):
    wait(lambda: _orch(runner).get("failed_ticks") == 1)
    assert _orch(runner)["paused"] == "" and _ticks(runner) == 0
    assert _ledger_count(runner, f"orchestrator · tick · by: dragonos · tick failed: {_STREAM}") == 1
    for n in (2, 3):
        _advance(clock)
        wait(lambda: _ledger_count(runner, f"tick failed: {_STREAM}") == n)
    wait(lambda: runner.orchestrator_view()["paused"] == f"3 failed ticks: {_STREAM}")
    view = runner.orchestrator_view()
    assert view["paused"].startswith("3 failed ticks")
    assert _orch(runner)["failed_ticks"] == 3
    wait(lambda: _ledger_count(runner, f"orchestrator paused: 3 failed ticks: {_STREAM}") == 1)
    # an error after init on a resumed session keeps the session for the next resume
    assert created[1].options["resume"] == created[2].options["resume"] == "orch-1"
    assert _lane(runner).session_id == "orch-1"
    assert _ledger_count(runner, "session forgotten") == 0
    _advance(clock)
    time.sleep(0.1)
    assert len(created) == 3   # paused: no more attempts


@pytest.mark.parametrize("script", [[{0: _turn()}, {0: [RuntimeError("stream broke")]},
                                     {0: _turn()}]])
def test_resume_dying_on_the_stream_forgets_the_session(runner, created, clock):
    wait(lambda: _ticks(runner) == 1)
    runner.stop(ORCHESTRATOR_ID)
    _advance(clock)
    wait(lambda: _orch(runner).get("failed_ticks") == 1)
    assert created[1].options["resume"] == "orch-1"
    wait(lambda: _lane(runner).session_id is None)
    assert _ledger_count(runner, f"tick failed: {_STREAM}") == 1
    assert _ledger_count(runner, "orchestrator · tick · by: dragonos · resume failed on the "
                                 "stream: session forgotten") == 1
    _advance(clock)
    wait(lambda: _ticks(runner) == 2)
    assert "resume" not in created[2].options
    assert created[2].options["session_id"] not in (None, "orch-1")   # a fresh session
    assert _orch(runner)["failed_ticks"] == 0


@pytest.mark.parametrize("script", [{0: [init("orch-1"), said("working"), "end"]}])
def test_stream_ending_before_the_result_is_a_failed_tick(runner, created):
    wait(lambda: _orch(runner).get("failed_ticks") == 1)
    assert _ticks(runner) == 0
    assert _ledger_count(runner, "tick failed: RuntimeError: stream ended before the result") == 1
    assert _ledger_count(runner, "tick failed:") == 1
    # The runner marks the lane stopped just after counting the failure (on its own thread).
    wait(lambda: _state(runner) == "stopped")


def test_run_tick_safety_net_counts_the_failure(runner, created):
    wait(lambda: _ticks(runner) == 1)
    real_get, torn = runner.lanes.get, [True]

    def get(item_id):
        # Only the tick's own read tears: the 0.01 s ticker's list() sweeps (_stale_requests, and
        # since 0.12.1 _deny_dead_prompts) read every record too and would eat the one failure.
        if torn and item_id == ORCHESTRATOR_ID and sys._getframe(1).f_code.co_name != "list":
            torn.clear()
            raise OSError("torn")
        return real_get(item_id)
    runner.lanes.get = get
    runner._call(runner._run_tick(force=True))
    assert _ledger_count(runner, "orchestrator · tick · by: dragonos · tick failed: OSError: torn") == 1
    assert _orch(runner)["failed_ticks"] == 1


class _StreamDiesDuringStart(FakeClient):
    """The stream raises before the first message; the first query, still awaiting, then
    fails too: the tick's start fails after the stream already counted the tick."""

    async def receive_messages(self):
        raise RuntimeError("stream broke")
        yield   # an async generator

    async def query(self, text: str):
        self.queries.append(text)
        for _ in range(20):   # let the consumer run and fail first
            await asyncio.sleep(0)
        raise RuntimeError("client gone")


# -- Plan 5c polish: rough cards wake a paused orchestrator once per process start ---------------

_ROUGH_TITLE = "a long rough machine title " * 5   # > 90 chars: the parser card is rough
_WOKEN_ROUGH = "orchestrator · tick · by: dragonos · orchestrator woken: rough cards waiting"


def _restart(runner, clock, hour):
    """Stop the runner and start a fresh one on the same store, as a process restart does."""
    runner.shutdown()
    store = Store(runner.store.root)
    created2: list = []
    r2 = Runner(store, runner.cfg, client_factory=make_factory({n: _turn() for n in range(12)}, created2),
                clock=lambda: clock[0], local_hour=lambda: hour[0])
    r2.start_thread()
    return r2, created2


def _file_rough(store, iid="R-1", state="needs-owner"):
    from dragonos.store.items import Item, Option
    store.save(Item(id=iid, kind="ask", state=state, title=_ROUGH_TITLE, body="",
                    options=[Option("yes", "Yes"), Option("no", "No")]))


def test_rough_card_wakes_a_paused_orchestrator_at_start(runner, clock, hour):
    _pause(runner, clock)
    _file_rough(runner.store)
    r2, _ = _restart(runner, clock, hour)
    try:
        assert _orch(r2)["paused"] == ""
        assert _ledger_count(r2, _WOKEN_ROUGH) == 1
        # Idle again and paused again, the card still rough: the next slot does not wake it a second time.
        for n in (4, 5, 6):
            _advance(clock)
            wait(lambda: _ticks(r2) == n)
        wait(lambda: _orch(r2).get("paused") == "3 idle ticks")
        _advance(clock)
        time.sleep(0.1)
        assert _ticks(r2) == 6 and _orch(r2)["paused"] == "3 idle ticks"
        assert _ledger_count(r2, _WOKEN_ROUGH) == 1
    finally:
        r2.shutdown()


def test_no_rough_card_keeps_the_orchestrator_paused(runner, clock, hour):
    _pause(runner, clock)
    _file_rough(runner.store, "R-2", state="done")        # closed: never polished
    r2, _ = _restart(runner, clock, hour)
    try:
        time.sleep(0.1)
        assert _orch(r2)["paused"] == "3 idle ticks"
        assert _ledger_count(r2, "orchestrator woken") == 0
    finally:
        r2.shutdown()


@pytest.mark.parametrize("factory_kw", [{"client_cls": _StreamDiesDuringStart}])
def test_stream_error_during_start_counts_once(runner, created, caplog):
    wait(lambda: _orch(runner).get("failed_ticks") == 1)
    wait(lambda: not runner._orch_busy)   # _run_tick has handled the start failure
    time.sleep(0.1)
    assert _orch(runner)["failed_ticks"] == 1
    assert _ledger_count(runner, "tick failed:") == 1
    assert _ledger_count(runner, f"tick failed: {_STREAM}") == 1
    assert "tick start failed after a stream error" in caplog.text


def test_store_tool_shadow_warning_filtered():
    """R4: the orchestrator's own store tools shadow can_use_tool by design; only that warning is silenced."""
    import warnings
    from claude_agent_sdk import CanUseToolShadowedWarning
    from claude_agent_sdk.types import _get_can_use_tool_shadowed_warning as shadow
    from dragonos.lanes.orchestrator import STORE_TOOL_WARNING

    def recorded(message):
        with warnings.catch_warnings(record=True) as seen:
            warnings.simplefilter("always")
            warnings.filterwarnings("ignore", category=CanUseToolShadowedWarning, message=STORE_TOOL_WARNING)
            warnings.warn(message, CanUseToolShadowedWarning)
        return seen

    assert recorded(shadow("default", list(MCP_TOOL_NAMES))) == []
    assert len(recorded(shadow("default", list(MCP_TOOL_NAMES) + ["Bash"]))) == 1
    assert len(recorded(shadow("bypassPermissions", list(MCP_TOOL_NAMES)))) == 1


def test_store_tool_shadow_filter_is_installed_at_import():
    """In a fresh interpreter (the test runner resets the filters per test), importing the module installs the filter."""
    import subprocess
    import sys
    code = "\n".join([
        "import warnings",
        "from claude_agent_sdk import CanUseToolShadowedWarning",
        "from claude_agent_sdk.types import _get_can_use_tool_shadowed_warning as shadow",
        "from dragonos.orchestrator.tools import MCP_TOOL_NAMES",
        "import dragonos.lanes.orchestrator",
        "with warnings.catch_warnings(record=True) as seen:",
        "    warnings.warn(shadow('default', list(MCP_TOOL_NAMES)), CanUseToolShadowedWarning)",
        "    warnings.warn(shadow('default', list(MCP_TOOL_NAMES) + ['Bash']), CanUseToolShadowedWarning)",
        "print(len(seen))"])
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "1"


def test_item_lanes_never_shadow_the_gate():
    from claude_agent_sdk.types import _get_can_use_tool_shadowed_warning as shadow
    from dragonos.lanes.runner import item_lane_options
    options = item_lane_options(["x"], object())
    assert "allowed_tools" not in options and "permission_mode" not in options
    assert shadow(None, []) is None
