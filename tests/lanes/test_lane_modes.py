"""v0.13.0 Task 6: a task's lane mode (spec G14, answer 10): ``ask`` (default) or ``auto``, never bypass.

The item's ``extra.lane_mode`` is copied into ``Lane.mode`` at each start; the lane's SDK options carry
``permission_mode`` from it and the PreToolUse hook of ``modes`` (both modes); the lane's system turns
(first prompt, rubric retry, wrap-up) go through a ``TurnGate`` in the lane's mode.
"""
import asyncio
import time

import pytest

from dragonos.lanes.records import Lane
from dragonos.lanes.runner import item_lane_options
from dragonos.lanes.sessions import TurnGate
from .fake import init, result, said
from .test_prompts import runner, script, created, now, wait  # noqa: F401 - fixtures

DONE_SCRIPT = {0: [init("sess-1"), said("Hello"), result("sess-1")],
               1: [said("Wrapped up"), result("sess-1")]}


def _lane(runner, item_id="X-1") -> Lane:
    return runner.lanes.get(item_id)


def _results(runner, item_id="X-1"):
    return [e for e in runner.lanes.transcript(item_id) if e["kind"] == "result"]


@pytest.mark.parametrize("script", [DONE_SCRIPT])
def test_lane_mode_default_ask(runner, created):
    runner.start("X-1")
    wait(lambda: _lane(runner).state == "idle")
    options = created[0].options
    assert options["permission_mode"] == "default"
    hooks = options["hooks"]["PreToolUse"]
    assert len(hooks) == 1 and callable(hooks[0])
    assert _lane(runner).mode == "ask"
    assert created[0].query_modes == ["default"] and created[0].modes == []
    # the 0.12.0 confinement keys stay
    assert options["setting_sources"] == ["project"] and options["strict_mcp_config"] is True
    # Task 7: plus the lane's own temp dir (the shared one is no longer a hook root)
    env = dict(options["env"])
    assert env.pop("TMPDIR") == env.pop("TEMP") == env.pop("TMP")
    assert env == {"ENABLE_CLAUDEAI_MCP_SERVERS": "false"}


@pytest.mark.parametrize("script", [DONE_SCRIPT])
def test_lane_mode_auto_options_and_first_prompt(runner, created):
    runner.store.set_extra("X-1", {"lane_mode": "auto"}, by="owner")
    runner.start("X-1")
    wait(lambda: _lane(runner).state == "idle")
    client = created[0]
    assert client.options["permission_mode"] == "auto"
    assert len(client.options["hooks"]["PreToolUse"]) == 1
    assert client.query_modes == ["auto"]        # the playbook first prompt ran in auto
    assert client.modes == []                    # no switch was needed
    assert _lane(runner).mode == "auto"


@pytest.mark.parametrize("script", [DONE_SCRIPT])
@pytest.mark.parametrize("planted", ["bypass", "BYPASS", "", 3, None])
def test_lane_mode_bad_value_runs_ask(runner, created, planted):
    """A value the mode route would refuse (planted in the store by hand) runs the lane in ask."""
    runner.store.set_extra("X-1", {"lane_mode": planted} if planted is not None else {"x": 1}, by="owner")
    runner.start("X-1")
    wait(lambda: _lane(runner).state == "idle")
    assert created[0].options["permission_mode"] == "default"
    assert _lane(runner).mode == "ask"


@pytest.mark.parametrize("script", [{0: [init("sess-1"), said("Hello"), result("sess-1")]}])
def test_lane_mode_copied_at_each_start(runner, created):
    runner.start("X-1")
    wait(lambda: _lane(runner).state == "idle")
    runner.stop("X-1")
    runner.store.set_extra("X-1", {"lane_mode": "auto"}, by="owner")
    assert _lane(runner).mode == "ask"           # a change waits for the next start
    runner.start("X-1")                          # a resume copies it too
    wait(lambda: _lane(runner).state == "idle")
    assert _lane(runner).mode == "auto"
    assert created[1].options["permission_mode"] == "auto"
    assert created[1].options.get("resume") == "sess-1"


@pytest.mark.parametrize("script", [{0: [init("sess-1"),
                                         ("tool", "Bash", {"command": "mkdir x"}),
                                         ("tool", "Bash", {"command": "git push -f origin dragon/X-1"}),
                                         said("Okay"), result("sess-1")]}])
def test_auto_lane_cards_only_for_hook_list(runner, created):
    runner.store.set_extra("X-1", {"lane_mode": "auto"}, by="owner")
    runner.start("X-1")
    wait(lambda: _lane(runner).pending is not None)
    client = created[0]
    assert client.tool_calls == [("Bash", "mode"), ("Bash", "hook-ask")]   # mkdir: no card
    prompt = _lane(runner).pending
    assert prompt.kind == "permission" and prompt.tool == "Bash"
    assert prompt.input["command"].startswith("git push -f")
    runner.reply("X-1", prompt.id, decision="deny")
    wait(lambda: _results(runner) and _lane(runner).state == "idle")
    assert client.permission_results[0].behavior == "deny"


@pytest.mark.parametrize("script", [{0: [init("sess-1"),
                                         ("tool", "Bash", {"command": "mkdir x"}),
                                         said("Okay"), result("sess-1")]}])
def test_ask_lane_still_cards_every_call(runner, created):
    runner.start("X-1")
    wait(lambda: _lane(runner).pending is not None)
    assert created[0].tool_calls == [("Bash", "card")]
    runner.reply("X-1", _lane(runner).pending.id, decision="allow")
    wait(lambda: _results(runner) and _lane(runner).state == "idle")


RETRY_SCRIPT = {0: [init("sess-1"), said("Done: x"), result("sess-1")],
                1: [said("Done: x"), result("sess-1")]}


@pytest.mark.parametrize("script", [RETRY_SCRIPT])
def test_rubric_retry_runs_in_the_lane_mode(runner, created):
    runner.store.set_extra("X-1", {"lane_mode": "auto", "rubric": [
        {"id": "r1", "text": "branch pushed", "met": None, "evidence": ""}]}, by="owner")
    runner.start("X-1")
    wait(lambda: len(_results(runner)) == 2 and _lane(runner).state == "idle")
    assert created[0].query_modes == ["auto", "auto"]
    assert created[0].modes == []


@pytest.mark.parametrize("script", [DONE_SCRIPT])
def test_wrapup_runs_through_the_gate_in_the_lane_mode(runner, created):
    runner.store.set_extra("X-1", {"lane_mode": "auto"}, by="owner")
    runner.start("X-1")
    wait(lambda: _lane(runner).state == "idle")
    session = runner._sessions["X-1"]
    assert isinstance(session.gate, TurnGate) and session.gate.session_mode == "auto"
    asyncio.run_coroutine_threadsafe(runner._wrapup("X-1", session), runner.loop).result(timeout=5)
    client = created[0]
    assert len(client.queries) == 2 and "stopping this lane" in client.queries[1]
    assert client.query_modes == ["auto", "auto"] and client.modes == []
    wait(lambda: len(_results(runner)) == 2)
    assert session.gate.pending == 0


@pytest.mark.parametrize("script", [{0: [init("sess-1"), said("Hello"), result("sess-1")],
                                     1: [said("Hi"), result("sess-1")]}])
def test_owner_send_runs_in_the_lane_mode(runner, created):
    runner.store.set_extra("X-1", {"lane_mode": "auto"}, by="owner")
    runner.start("X-1")
    wait(lambda: _lane(runner).state == "idle")
    runner.send("X-1", "and then?")
    wait(lambda: len(_results(runner)) == 2)
    assert created[0].query_modes == ["auto", "auto"] and created[0].modes == []


def test_item_lane_options_mode_and_hook():
    async def hook(input_data, tool_use_id, context):
        return {}

    base = item_lane_options(None, lane_server={"type": "sdk"})
    for mode, sdk in (("ask", "default"), ("auto", "auto")):
        options = item_lane_options(None, lane_server={"type": "sdk"}, mode=mode, hook=hook)
        assert options["permission_mode"] == sdk
        assert options["hooks"] == {"PreToolUse": [hook]}
        assert {k: v for k, v in options.items() if k not in ("permission_mode", "hooks")} == base
    for bad in ("bypass", "default", "bypassPermissions", ""):
        with pytest.raises(ValueError):
            item_lane_options(None, mode=bad)


def test_item_lane_options_env_merges_the_gate_env():
    env = {"PATH": "/shims:/usr/bin", "DRAGONOS_GATE": "x", "TMPDIR": "/t/X-1"}
    options = item_lane_options(None, lane_server={"type": "sdk"}, env=env)
    assert options["env"] == {"ENABLE_CLAUDEAI_MCP_SERVERS": "false", **env}
    assert item_lane_options(None)["env"] == {"ENABLE_CLAUDEAI_MCP_SERVERS": "false"}


def test_lane_gate_passes_a_same_mode_turn_while_one_is_in_flight():
    """A lane's gate (``same_mode``) holds only a turn of another mode: an owner message during the
    first prompt goes straight to the CLI queue, as in 0.12.0; the session gate is unchanged."""
    async def go():
        switched, sent = [], []

        async def set_mode(m):
            switched.append(m)

        lane_gate = TurnGate(set_mode, "auto", same_mode=True)
        await lane_gate.turn("system", "auto", lambda: _sent(sent, "first"))
        assert not lane_gate.holds("owner", "auto") and not lane_gate.holds("system", "auto")
        await lane_gate.turn("owner", "auto", lambda: _sent(sent, "owner"))
        assert lane_gate.pending == 2
        assert lane_gate.holds("owner", "ask")       # another mode still waits for the result
        session_gate = TurnGate(set_mode, "auto")
        await session_gate.turn("system", "auto", lambda: _sent(sent, "s-first"))
        assert session_gate.holds("owner", "auto")   # sessions: unchanged
        assert switched == [] and sent == ["first", "owner", "s-first"]

    async def _sent(sent, text):
        sent.append(text)

    asyncio.run(go())


@pytest.mark.parametrize("script", [DONE_SCRIPT])
def test_lane_wrapup_held_ends_within_the_timeout(runner, created, monkeypatch):
    """A wrap-up the gate holds (a turn of another mode in flight: Task 11's session owner turn) is
    dropped with a note once WRAPUP_TIMEOUT_S is out; nothing reaches the CLI meanwhile."""
    from dragonos.lanes import runner as runner_mod
    runner.store.set_extra("X-1", {"lane_mode": "auto"}, by="owner")
    runner.start("X-1")
    wait(lambda: _lane(runner).state == "idle")
    session = runner._sessions["X-1"]

    async def noop():
        pass

    asyncio.run_coroutine_threadsafe(session.gate.turn("owner", "ask", noop),
                                     runner.loop).result(timeout=5)   # never answered
    monkeypatch.setattr(runner_mod, "WRAPUP_TIMEOUT_S", 0.2)
    start = time.monotonic()
    asyncio.run_coroutine_threadsafe(runner._wrapup("X-1", session), runner.loop).result(timeout=5)
    assert time.monotonic() - start < 2
    assert len(created[0].queries) == 1               # only the first prompt went out
    notes = [e["text"] for e in runner.lanes.transcript("X-1") if e["kind"] == "note"]
    assert notes[-1] == "wrap-up turn not sent: held past the timeout"
    assert not session.gate.waiting()
