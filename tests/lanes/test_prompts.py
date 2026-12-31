import time
from pathlib import Path

import pytest

from dragonos.config import Config
from dragonos.lanes.records import Lane, Prompt
from dragonos.lanes.runner import LaneError, Runner
from dragonos.store.items import Item
from dragonos.store.projects import Project
from dragonos.store.store import Store
from .fake import init, make_factory, result, said

Q = {"questions": [{"question": "Merge now?", "header": "Merge", "multiSelect": False,
                    "options": [{"label": "Yes (Recommended)", "description": "go"},
                                {"label": "No", "description": "wait"}]}]}
ASK_SCRIPT = {0: [init("sess-1"), ("ask", Q), said("Thanks"), result("sess-1")]}
PERM_SCRIPT = {0: [init("sess-1"), ("permission", "Bash", {"command": "rm -rf x"}),
                   said("Okay"), result("sess-1")]}


def wait(cond, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return
        time.sleep(0.01)
    raise AssertionError("condition not met in time")


def _store(store_root: Path, proj: Path, ids=("X-1", "X-2")) -> Store:
    store = Store(store_root)
    store.save_project(Project(slug="p", path=proj.as_posix(), name="P"))
    for item_id in ids:
        store.save(Item(id=item_id, kind="task", state="open", title=f"Do {item_id}",
                        project="p"))
    return store


@pytest.fixture
def script():
    return ASK_SCRIPT


@pytest.fixture
def created():
    return []


@pytest.fixture
def now():
    return [0.0]


@pytest.fixture
def runner(store_root, tmp_path, script, created, now):
    proj = tmp_path / "proj"
    proj.mkdir()
    store = _store(store_root, proj)
    cfg = Config(store=store.root, host_role="laptop", lane_hosts=["laptop", "vps"], max_lanes=3,
                 daily_starts=10, idle_minutes=15)
    r = Runner(store, cfg, client_factory=make_factory(script, created), clock=lambda: now[0])
    r.start_thread()
    yield r
    r.shutdown()
    r.store.close()   # this thread's connection (3 fds): the box runs tests/lanes under ulimit -n 1024


def _pending(runner, item_id="X-1"):
    lane = runner.lanes.get(item_id)
    return lane.pending if lane else None


def _state(runner, item_id="X-1"):
    lane = runner.lanes.get(item_id)
    return lane.state if lane else None


def test_ask_user_question_becomes_pending_prompt_and_reply_answers_tool(runner, created):
    runner.start("X-1")
    wait(lambda: _pending(runner) is not None)
    p = _pending(runner)
    assert p.kind == "question" and p.questions == Q["questions"] and p.id
    assert _state(runner) == "idle"
    wait(lambda: any("lane asks" in ln for ln in runner.store.ledger_tail(3)))   # written just after the prompt
    assert runner.store.get("X-1").state == "in-progress"   # the start moved it; prompts never change item state
    entry = runner.reply("X-1", p.id, answers={"Merge now?": "Yes (Recommended)"}, text="ship it")
    assert entry["kind"] == "answer" and entry["prompt_id"] == p.id
    assert entry["answers"] == {"Merge now?": "Yes (Recommended)"} and entry["text"] == "ship it"
    wait(lambda: _state(runner) == "idle" and _pending(runner) is None
         and runner.lanes.transcript("X-1")[-1]["kind"] == "result")
    allow = created[0].permission_results[0]
    assert allow.behavior == "allow"
    assert allow.updated_input == {"questions": Q["questions"],
                                   "answers": {"Merge now?": "Yes (Recommended)"},
                                   "annotations": {"Merge now?": {"notes": "ship it"}}}
    assert allow.updated_input["annotations"] == {"Merge now?": {"notes": "ship it"}}
    transcript = runner.lanes.transcript("X-1")
    assert [e["kind"] for e in transcript][-4:] == ["prompt", "answer", "text", "result"]
    prompt_entry = next(e for e in transcript if e["kind"] == "prompt")
    assert prompt_entry["prompt_id"] == p.id and prompt_entry["prompt_kind"] == "question"
    assert prompt_entry["questions"] == Q["questions"]
    assert runner.live_ids() == ["X-1"]


@pytest.mark.parametrize("script", [PERM_SCRIPT])
def test_permission_prompt_deny(runner, created):
    runner.start("X-1")
    wait(lambda: _pending(runner) is not None)
    p = _pending(runner)
    assert p.kind == "permission" and p.tool == "Bash" and p.input == {"command": "rm -rf x"}
    assert p.questions == []
    wait(lambda: any("lane permission: Bash" in ln for ln in runner.store.ledger_tail(3)))
    prompt_entry = next(e for e in runner.lanes.transcript("X-1") if e["kind"] == "prompt")
    assert prompt_entry["prompt_kind"] == "permission" and prompt_entry["tool"] == "Bash"
    assert prompt_entry["input"] == {"command": "rm -rf x"}
    entry = runner.reply("X-1", p.id, decision="deny", text="no")
    assert entry == {"kind": "answer", "prompt_id": p.id, "decision": "deny", "text": "no",
                     "t": entry["t"], "run": runner.lanes.get("X-1").run, "seq": entry["seq"]}
    assert isinstance(entry["seq"], int) and entry["seq"] >= 1   # D9: this lane's own entry
    wait(lambda: len(created[0].permission_results) == 1)
    deny = created[0].permission_results[0]
    assert deny.behavior == "deny" and deny.message == "owner denied in the desk: no"
    wait(lambda: _state(runner) == "idle" and _pending(runner) is None)
    assert runner.store.get("X-1").state == "in-progress"   # the start moved it; the prompt did not


@pytest.mark.parametrize("script", [PERM_SCRIPT])
def test_permission_prompt_allow(runner, created):
    runner.start("X-1")
    wait(lambda: _pending(runner) is not None)
    runner.reply("X-1", _pending(runner).id, decision="allow")
    wait(lambda: len(created[0].permission_results) == 1)
    allow = created[0].permission_results[0]
    assert allow.behavior == "allow" and allow.updated_input is None


def test_question_reply_without_note_has_no_annotations(runner, created):
    runner.start("X-1")
    wait(lambda: _pending(runner) is not None)
    runner.reply("X-1", _pending(runner).id, answers={"Merge now?": "No"})
    wait(lambda: len(created[0].permission_results) == 1)
    allow = created[0].permission_results[0]
    assert "annotations" not in allow.updated_input
    assert allow.updated_input["answers"] == {"Merge now?": "No"}


@pytest.mark.parametrize("script", [PERM_SCRIPT])
def test_permission_allow_with_note_sends_follow_up(runner, created):
    runner.start("X-1")
    wait(lambda: _pending(runner) is not None)
    runner.reply("X-1", _pending(runner).id, decision="allow", text="careful")
    wait(lambda: len(created[0].queries) == 2)
    assert created[0].queries[-1] == "Owner's note on the Bash call: careful"
    allow = created[0].permission_results[0]
    assert allow.behavior == "allow" and allow.updated_input is None
    owner = [e for e in runner.lanes.transcript("X-1") if e["kind"] == "owner"]
    assert owner[-1]["text"] == "Owner's note on the Bash call: careful"


@pytest.mark.parametrize("script", [{0: [init("sess-1"), ("permission", "Write",
                                                         {"file_path": "a.txt",
                                                          "content": "x" * 10000}),
                                         said("Done"), result("sess-1")]}])
def test_permission_prompt_stores_cut_input(runner, created):
    runner.start("X-1")
    wait(lambda: _pending(runner) is not None)
    p = _pending(runner)
    assert p.input["file_path"] == "a.txt"
    assert p.input["content"].endswith(" …[cut]") and len(p.input["content"]) < 4100
    # the pending prompt is visible before its transcript entry is written: wait for the entry
    wait(lambda: any(e["kind"] == "prompt" for e in runner.lanes.transcript("X-1")))
    prompt_entry = next(e for e in runner.lanes.transcript("X-1") if e["kind"] == "prompt")
    assert len(prompt_entry["input"]["content"]) < 4100
    runner.reply("X-1", p.id, decision="allow")
    wait(lambda: len(created[0].permission_results) == 1)
    allow = created[0].permission_results[0]
    assert allow.behavior == "allow" and allow.updated_input is None


@pytest.mark.parametrize("script", [[ASK_SCRIPT, {0: [said("Got it"), result("sess-1")]}]])
def test_reply_after_stop_resumes_and_sends_text(runner, created):
    runner.start("X-1")
    wait(lambda: _pending(runner) is not None and runner.lanes.get("X-1").session_id == "sess-1")
    p = _pending(runner)
    runner.stop("X-1", note="idle")
    lane = runner.lanes.get("X-1")
    assert lane.state == "stopped" and lane.pending is not None and lane.pending.id == p.id
    assert created[0].permission_results == []   # the callback was cancelled, never answered
    entry = runner.reply("X-1", p.id, answers={"Merge now?": "Yes (Recommended)"})
    assert entry["kind"] == "answer" and entry["answers"] == {"Merge now?": "Yes (Recommended)"}
    assert len(created) == 2 and created[1].options["resume"] == "sess-1"
    assert created[1].queries == [
        "Owner answered your question(s) from the desk:\n- Merge now?: Yes (Recommended)"]
    assert _pending(runner) is None and runner.live_ids() == ["X-1"]
    wait(lambda: _state(runner) == "idle")
    kinds = [e["kind"] for e in runner.lanes.transcript("X-1")]
    assert kinds[-3:] == ["answer", "text", "result"]
    assert any("lane resumed" in ln for ln in runner.store.ledger_tail(3))


def test_reply_mismatch_and_missing_fields(runner, created):
    with pytest.raises(LaneError, match="no pending prompt"):
        runner.reply("X-2", "abc", answers={"a": "b"})
    runner.start("X-1")
    wait(lambda: _pending(runner) is not None)
    p = _pending(runner)
    with pytest.raises(LaneError, match="prompt id mismatch"):
        runner.reply("X-1", "not-it", answers={"Merge now?": "No"})
    with pytest.raises(LaneError, match="answers required"):
        runner.reply("X-1", p.id)
    with pytest.raises(LaneError, match="answers required"):
        runner.reply("X-1", p.id, answers={}, decision="allow")
    assert _pending(runner).id == p.id   # still waiting
    runner.reply("X-1", p.id, answers={"Merge now?": "No"})
    wait(lambda: _pending(runner) is None)
    with pytest.raises(LaneError, match="no pending prompt"):
        runner.reply("X-1", p.id, answers={"Merge now?": "No"})


@pytest.mark.parametrize("script", [PERM_SCRIPT])
def test_reply_permission_requires_decision(runner, created):
    runner.start("X-1")
    wait(lambda: _pending(runner) is not None)
    p = _pending(runner)
    with pytest.raises(LaneError, match="decision required"):
        runner.reply("X-1", p.id, answers={"x": "y"})
    with pytest.raises(LaneError, match="decision required"):
        runner.reply("X-1", p.id, decision="maybe")
    runner.reply("X-1", p.id, decision="allow")
    wait(lambda: _pending(runner) is None)


@pytest.mark.parametrize("script", [{0: [init("sess-1"), said("Hello"), result("sess-1")],
                                     1: [said("ok"), result("sess-1")]}])
def test_idle_tick_stops_after_idle_minutes(runner, created, now, tmp_path):
    _own_checkout(runner, tmp_path, "X-2")
    runner.start("X-1")
    runner.start("X-2")
    wait(lambda: _state(runner, "X-1") == "idle" and _state(runner, "X-2") == "idle")
    now[0] = 15 * 60 - 1
    assert runner.tick() == []
    now[0] = 15 * 60
    runner.send("X-2", "still there?")
    wait(lambda: runner.lanes.transcript("X-2")[-1]["kind"] == "result"
         and _state(runner, "X-2") == "idle")
    now[0] = 15 * 60 + 1
    assert runner.tick() == ["X-1"]
    assert _state(runner, "X-1") == "stopped" and _state(runner, "X-2") == "idle"
    assert runner.live_ids() == ["X-2"]
    assert created[0].disconnected
    assert any("X-1" in ln and "lane stopped: idle" in ln for ln in runner.store.ledger_tail(3))
    assert runner.tick() == []


def _own_checkout(runner, tmp_path, item_id):
    """Move ``item_id`` to its own project and checkout (one live lane per checkout)."""
    d = tmp_path / f"proj-{item_id}"
    d.mkdir()
    slug = f"p-{item_id.lower()}"
    runner.store.save_project(Project(slug=slug, path=d.as_posix(), name=slug))
    item = runner.store.get(item_id)
    item.project = slug
    runner.store.save(item)


def test_pending_prompt_does_not_reset_idle_clock(runner, created, now):
    runner.start("X-1")
    wait(lambda: _pending(runner) is not None)
    now[0] = 15 * 60
    assert runner.tick() == ["X-1"]
    lane = runner.lanes.get("X-1")
    assert lane.state == "stopped" and lane.pending is not None


def test_stop_with_pending_keeps_prompt(runner, created):
    runner.start("X-1")
    wait(lambda: _pending(runner) is not None)
    p = _pending(runner)
    runner.stop("X-1", note="owner")
    assert created[0].disconnected
    assert _pending(runner) is not None and _pending(runner).id == p.id
    assert _state(runner) == "stopped" and runner.live_ids() == []
    assert created[0]._player.done() and created[0].permission_results == []


def test_consumer_end_cancels_pending_and_keeps_prompt(runner, created):
    runner.start("X-1")
    wait(lambda: _pending(runner) is not None)
    client = created[0]
    runner.loop.call_soon_threadsafe(client._queue.put_nowait, RuntimeError("cli died"))
    wait(lambda: _state(runner) == "stopped" and runner.live_ids() == [])
    wait(lambda: client._player.done())
    assert client.permission_results == [] and client.disconnected
    assert _pending(runner) is not None
    assert any(e["kind"] == "note" and "cli died" in e["text"]
               for e in runner.lanes.transcript("X-1"))


@pytest.mark.parametrize("script", [[{0: [init("sess-1"), said("building...")]},
                                     {0: [init("sess-2"), said("Hello"), result("sess-2")]}]])
def test_idle_tick_never_stops_a_lane_mid_turn(runner, created, now, tmp_path):
    _own_checkout(runner, tmp_path, "X-2")
    runner.start("X-1")   # turn never finishes: stays "running"
    runner.start("X-2")
    wait(lambda: _state(runner, "X-2") == "idle"
         and runner.lanes.transcript("X-1")[-1]["kind"] == "text")
    assert _state(runner, "X-1") == "running"
    now[0] = 60 * 60
    assert runner.tick() == ["X-2"]
    assert _state(runner, "X-1") == "running" and runner.live_ids() == ["X-1"]
    assert _state(runner, "X-2") == "stopped"


def test_reply_on_offline_lane_queues_answer_and_keeps_prompt(runner, created):
    prompt = Prompt(id="p1", kind="question", created="2026-10-28T00:00:00Z",
                    questions=Q["questions"])
    runner.lanes.save(Lane(item_id="X-1", host="vps", cwd="/elsewhere", session_id="s-vps",
                           state="idle", pending=prompt))
    with pytest.raises(LaneError, match="prompt id mismatch"):
        runner.reply("X-1", "other", answers={"Merge now?": "No"})
    with pytest.raises(LaneError, match="answers required"):
        runner.reply("X-1", "p1")
    entry = runner.reply("X-1", "p1", answers={"Merge now?": "No"}, text="later")
    assert entry == {"kind": "delivery", "id": entry["id"], "type": "reply", "prompt_id": "p1",
                     "answers": {"Merge now?": "No"}, "text": "later", "t": entry["t"]}
    assert runner.lanes.transcript("X-1")[-1] == entry
    assert runner.lanes.get("X-1").pending == prompt
    assert created == [] and runner.live_ids() == []


# Plan 5d R2: browser tool calls run without a desk card; file upload still asks.
NAV = {"url": "https://editor.example.com/"}
BROWSER_SCRIPT = {0: [init("sess-1"), ("permission", "mcp__browser__browser_navigate", NAV),
                      said("Opened"), result("sess-1")]}
UPLOAD_SCRIPT = {0: [init("sess-1"),
                     ("permission", "mcp__browser__browser_file_upload", {"paths": ["/x"]}),
                     said("Okay"), result("sess-1")]}
OTHER_MCP_SCRIPT = {0: [init("sess-1"), ("permission", "mcp__other__x", {}),
                        said("Okay"), result("sess-1")]}


@pytest.mark.parametrize("script", [BROWSER_SCRIPT])
def test_browser_tools_are_allowed_without_a_card(runner, created):
    from claude_agent_sdk import PermissionResultAllow
    runner.start("X-1")
    wait(lambda: len(created[0].permission_results) == 1)
    allow = created[0].permission_results[0]
    assert isinstance(allow, PermissionResultAllow) and allow.updated_input is None
    wait(lambda: runner.lanes.transcript("X-1")[-1]["kind"] == "result")
    assert _pending(runner) is None
    assert not any("lane permission" in ln for ln in runner.store.ledger_tail(10))
    assert not any(e["kind"] == "prompt" for e in runner.lanes.transcript("X-1"))


@pytest.mark.parametrize("script", [UPLOAD_SCRIPT])
def test_browser_file_upload_still_asks(runner, created):
    runner.start("X-1")
    wait(lambda: _pending(runner) is not None)
    p = _pending(runner)
    assert p.kind == "permission" and p.tool == "mcp__browser__browser_file_upload"
    wait(lambda: any("lane permission: mcp__browser__browser_file_upload" in ln
               for ln in runner.store.ledger_tail(3)))


@pytest.mark.parametrize("script", [OTHER_MCP_SCRIPT])
def test_other_mcp_tools_still_ask(runner, created):
    runner.start("X-1")
    wait(lambda: _pending(runner) is not None)
    p = _pending(runner)
    assert p.kind == "permission" and p.tool == "mcp__other__x"


RUN_CODE_SCRIPT = {0: [init("sess-1"),
                       ("permission", "mcp__browser__browser_run_code_unsafe", {"code": "x"}),
                       said("Okay"), result("sess-1")]}
EVALUATE_SCRIPT = {0: [init("sess-1"),
                       ("permission", "mcp__browser__browser_evaluate", {"function": "() => 1"}),
                       said("Okay"), result("sess-1")]}


@pytest.mark.parametrize("script", [RUN_CODE_SCRIPT])
def test_browser_run_code_unsafe_is_denied_without_a_card(runner, created):
    from claude_agent_sdk import PermissionResultDeny
    runner.start("X-1")
    wait(lambda: len(created[0].permission_results) == 1)
    deny = created[0].permission_results[0]
    assert isinstance(deny, PermissionResultDeny)
    assert deny.message == "browser_run_code_unsafe is disabled for lanes"
    wait(lambda: runner.lanes.transcript("X-1")[-1]["kind"] == "result")
    assert _pending(runner) is None
    assert not any("lane permission" in ln for ln in runner.store.ledger_tail(10))


NETWORK_REQUEST_SCRIPT = {0: [init("sess-1"),
                              ("permission", "mcp__browser__browser_network_request",
                               {"index": 1, "part": "response-body"}),
                              said("Okay"), result("sess-1")]}
WEBMCP_SCRIPT = {0: [init("sess-1"),
                     ("permission", "mcp__browser__browser_webmcp_list", {}),
                     ("permission", "mcp__browser__browser_webmcp_call", {"name": "x"}),
                     said("Okay"), result("sess-1")]}


@pytest.mark.parametrize("script", [NETWORK_REQUEST_SCRIPT])
def test_browser_network_request_is_denied_without_a_card(runner, created):
    # R10: request details carry full headers and bodies (bearer and refresh tokens).
    from claude_agent_sdk import PermissionResultDeny
    runner.start("X-1")
    wait(lambda: len(created[0].permission_results) == 1)
    deny = created[0].permission_results[0]
    assert isinstance(deny, PermissionResultDeny)
    assert deny.message == "browser_network_request is disabled for lanes"
    wait(lambda: runner.lanes.transcript("X-1")[-1]["kind"] == "result")
    assert _pending(runner) is None
    assert not any("lane permission" in ln for ln in runner.store.ledger_tail(10))


@pytest.mark.parametrize("script", [WEBMCP_SCRIPT])
def test_browser_webmcp_tools_are_denied_without_a_card(runner, created):
    # R10: --no-webmcp leaves browser_webmcp_list/_call on in @playwright/mcp 0.0.83.
    from claude_agent_sdk import PermissionResultDeny
    runner.start("X-1")
    wait(lambda: len(created[0].permission_results) == 2)
    denies = created[0].permission_results
    assert all(isinstance(d, PermissionResultDeny) for d in denies)
    assert [d.message for d in denies] == ["browser_webmcp_list is disabled for lanes",
                                           "browser_webmcp_call is disabled for lanes"]
    wait(lambda: runner.lanes.transcript("X-1")[-1]["kind"] == "result")
    assert _pending(runner) is None
    assert not any("lane permission" in ln for ln in runner.store.ledger_tail(10))


@pytest.mark.parametrize("script", [EVALUATE_SCRIPT])
def test_browser_evaluate_asks(runner, created):
    runner.start("X-1")
    wait(lambda: _pending(runner) is not None)
    p = _pending(runner)
    assert p.kind == "permission" and p.tool == "mcp__browser__browser_evaluate"


def test_browser_tool_on_a_stopped_lane_is_denied(runner):
    import asyncio

    from claude_agent_sdk import PermissionResultDeny
    from claude_agent_sdk.types import ToolPermissionContext
    can_use_tool = runner._can_use_tool("X-1")   # no session: the lane is not running
    outcome = asyncio.run(can_use_tool("mcp__browser__browser_navigate", NAV,
                                       ToolPermissionContext()))
    assert isinstance(outcome, PermissionResultDeny) and outcome.message == "lane stopped"
