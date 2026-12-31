"""v0.13.2 Task 6 (box): the gate listener's cards through an item lane rather than a session (the lane runner's own
listener, opened at the lane start and closed with its client)."""
from __future__ import annotations

import sys
import tempfile
import threading
from pathlib import Path

import pytest

from dragonos.config import Config
from dragonos.gate import protocol as P
from dragonos.gate.listener import GateServer
from dragonos.lanes.modes import BYPASS_SUFFIX
from dragonos.lanes.runner import Runner
from dragonos.store.items import Item
from dragonos.store.projects import Project
from dragonos.store.store import Store
from tests.gate.test_listener import PUSH, GateClient, wait_for
from .fake import init, make_factory, result

ITEM = "X-1"


class LaneGateClient(GateClient):
    def __init__(self, runner):
        super().__init__(runner)

    @property
    def env(self) -> dict:
        return self.runner._sessions[ITEM].gate_env

    def _payload(self, sid=ITEM, **kw) -> bytes:
        return super()._payload(sid=sid, **kw)


@pytest.fixture
def held():
    ev = threading.Event()
    yield ev
    ev.set()


@pytest.fixture
def lane_runner(store_root, tmp_path, held):
    proj = tmp_path / "proj"
    proj.mkdir()
    store = Store(store_root)
    store.save_project(Project(slug="p", path=proj.as_posix(), name="P"))
    store.save(Item(id=ITEM, kind="task", state="open", title="Do X-1", project="p"))
    cfg = Config(store=store.root, host_role="laptop", lane_hosts=["laptop", "vps"], max_lanes=2,
                 daily_starts=3, lanes_dir=store.root.parent / "lanes")
    # The first turn holds: the lane stays live (mid-turn) while the shim asks.
    created: list = []
    r = Runner(store, cfg, client_factory=make_factory({0: [init("s1"), ("hold", held), result("s1")]}, created))
    r.created = created
    transport = "tcp" if sys.platform == "win32" else "unix"
    state = tmp_path / "gate" if transport == "tcp" else Path(tempfile.mkdtemp(prefix="dg"))
    r.gate_server = GateServer(r, state_dir=state, wait_s=5, transport=transport)
    r.start_thread()
    r.start(ITEM)
    wait_for(lambda: ITEM in r._sessions and r._sessions[ITEM].gate_env)
    yield r
    r.shutdown()


@pytest.fixture
def lane_client(lane_runner):
    return LaneGateClient(lane_runner)


def _pending(r):
    lane = r.lanes.get(ITEM)
    return lane.pending if lane is not None else None


def _cards(r) -> int:
    return sum(1 for e in r.lanes.transcript(ITEM)
               if e.get("kind") == "prompt" and str(e.get("tool", "")).startswith("gate:"))


def test_lane_env_names_its_folder(lane_runner, lane_client):
    env = lane_client.env
    assert env[P.ENV_GATE] and env[P.ENV_FOLDER] and P.ENV_WAIT in env


def test_lane_env_has_its_own_temp_and_the_gate_vars(lane_runner, lane_client):
    """Task 7: the lane's options env carries the listener's variables and TMPDIR = its own temp dir; no PAT."""
    from dragonos.gate.install import session_tmp
    env = lane_runner.created[0].options["env"]
    assert env[P.ENV_GATE] == lane_client.env[P.ENV_GATE]
    assert env["TMPDIR"] == env["TEMP"] == env["TMP"] == str(session_tmp(lane_runner.cfg, ITEM))
    assert "GH_TOKEN" not in env and "PATH" not in env   # not gated here: no shim dir (enable_gate not called)


def test_listed_request_raises_a_gate_card_on_the_lane(lane_runner, lane_client):
    fut = lane_client.send_async(effect="would force-update origin/main", rule="git-push")
    rec = wait_for(lambda: _pending(lane_runner))
    assert rec.tool == "gate:git" and rec.input["effect"] == "would force-update origin/main"
    assert rec.input["verb"] == "push"   # final wave (Task 11 minor): serve reads the title verb
    lane_runner.reply(ITEM, rec.id, decision="allow")
    assert fut.result(5)["decision"] == "allow"


def test_bypass_denies_without_a_card_on_the_lane(lane_runner, lane_client):
    # Lanes never run in bypass (lane_mode_of); the gate still reads the TurnGate's mode, so force it here.
    gate = lane_runner._sessions[ITEM].gate
    lane_runner.loop.call_soon_threadsafe(setattr, gate, "mode", "bypass")
    wait_for(lambda: gate.mode == "bypass")
    r = lane_client.send(effect="would force-update origin/main")
    assert r["decision"] == "deny" and BYPASS_SUFFIX in r["reason"]
    assert _pending(lane_runner) is None and _cards(lane_runner) == 0


def test_allow_after_shim_died_is_remembered_on_the_lane(lane_runner, lane_client):
    lane_client.send_and_drop(argv=PUSH, fingerprint="fp")
    rec = wait_for(lambda: _pending(lane_runner))
    lane_runner.reply(ITEM, rec.id, decision="allow")
    r = lane_client.send(argv=PUSH, fingerprint="fp")
    assert r["decision"] == "allow" and _cards(lane_runner) == 1


def test_lane_stop_closes_its_listener(lane_runner, held):
    assert lane_runner.gate_server.is_open(ITEM)
    held.set()
    lane_runner.stop(ITEM, note="owner")
    wait_for(lambda: not lane_runner.gate_server.is_open(ITEM))


def test_allow_after_the_lane_stopped_is_remembered(lane_runner, lane_client, held):
    """Task 6 deferred minor (final wave): the card outlives its lane (an owner stop keeps it); the owner's allow
    goes in as text on the resumed lane and is remembered, so the retry of the same call raises no second card."""
    lane_client.send_and_drop(argv=PUSH, fingerprint="fp-late")
    rec = wait_for(lambda: _pending(lane_runner))
    held.set()
    lane_runner.stop(ITEM, note="owner")
    wait_for(lambda: not lane_runner.gate_server.is_open(ITEM))
    assert _pending(lane_runner) is not None and _pending(lane_runner).id == rec.id
    lane_runner.reply(ITEM, rec.id, decision="allow")
    wait_for(lambda: ITEM in lane_runner._sessions and lane_runner._sessions[ITEM].gate_env)
    r = lane_client.send(argv=PUSH, fingerprint="fp-late")
    assert r["decision"] == "allow" and _cards(lane_runner) == 1


def test_failed_lane_start_closes_its_listener(store_root, tmp_path):
    """Task 6 deferred minor (final wave): a start that fails after the listener opened leaves no listener."""
    proj = tmp_path / "proj"
    proj.mkdir()
    store = Store(store_root)
    store.save_project(Project(slug="p", path=proj.as_posix(), name="P"))
    store.save(Item(id=ITEM, kind="task", state="open", title="Do X-1", project="p"))
    cfg = Config(store=store.root, host_role="laptop", lane_hosts=["laptop", "vps"], max_lanes=2,
                 daily_starts=3, lanes_dir=store.root.parent / "lanes")

    def broken(options, can_use_tool):
        raise RuntimeError("no client")

    r = Runner(store, cfg, client_factory=broken)
    transport = "tcp" if sys.platform == "win32" else "unix"
    state = tmp_path / "gate" if transport == "tcp" else Path(tempfile.mkdtemp(prefix="dg"))
    r.gate_server = GateServer(r, state_dir=state, wait_s=5, transport=transport)
    opened = []
    real_open = r.gate_server.open
    r.gate_server.open = lambda *a, **k: opened.append(a) or real_open(*a, **k)
    r.start_thread()
    try:
        with pytest.raises(Exception):
            r.start(ITEM)
        assert opened and not r.gate_server.is_open(ITEM)
    finally:
        r.shutdown()
