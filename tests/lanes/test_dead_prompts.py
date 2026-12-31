"""v0.12.1 G4 (R9): a permission card whose lane ended without the owner's Stop is denied.

At serve start (``start_thread``) and on every tick the runner reads the item's last stop ledger
line: an owner or handoff stop keeps the card (0.12.0 R14: an answer resumes the lane); an idle stop
denies it as ``idle stop: denied``; anything else (shutdown, stale on start, none) as
``lane ended: denied``. A question always stays. The laptop (no ledger read) denies the permission
prompts of the lanes its ``_mark_stale`` stops."""
import asyncio
import datetime as dt

import pytest

from dragonos.config import Config
from dragonos.lanes.records import Lane, LaneStore, Prompt
from dragonos.lanes.runner import (DEAD_PROMPT_GRACE_S, IDLE_DENY_NOTE, LANE_ENDED_DENY_NOTE,
                                   Runner)
from .fake import make_factory
from .test_prompts import PERM_SCRIPT, _store, wait

OLD = "2026-01-01T00:00:00Z"


def _runner(store_root, tmp_path, *, store=None, script=None, created=None) -> Runner:
    proj = tmp_path / "proj"
    proj.mkdir(exist_ok=True)
    real = _store(store_root, proj) if store is None else store
    lanes = LaneStore(store.real if store is not None else real)
    cfg = Config(store=store_root, host_role="laptop", lane_hosts=["laptop", "vps"], max_lanes=3,
                 daily_starts=10, idle_minutes=15)
    return Runner(real, cfg, lanes=lanes,
                  client_factory=make_factory(script or {}, created if created is not None else []),
                  clock=lambda: 0.0)


def _put(runner, item_id="X-1", *, kind="permission", state="stopped", host="laptop",
         last_activity=OLD, note=None) -> Prompt:
    prompt = Prompt(id=f"p-{item_id}", kind=kind, created=OLD, tool="Bash" if kind == "permission"
                    else "", input={"command": "rm -rf x"} if kind == "permission" else {},
                    questions=[] if kind == "permission" else [{"question": "Go?"}])
    runner.lanes.save(Lane(item_id=item_id, host=host, cwd="/tmp/x", session_id="sess-0",
                           state=state, last_activity=last_activity, pending=prompt))
    if note is not None:
        runner.store.ledger(item_id, by="dragonos", note=note)
    return prompt


def _tick(runner):
    return asyncio.run_coroutine_threadsafe(runner._tick(), runner.loop).result(5)


def _notes(runner, item_id="X-1"):
    return [e["text"] for e in runner.lanes.transcript(item_id) if e.get("kind") == "note"]


def _ledger_notes(store, item_id="X-1"):
    return [ln.rsplit(" · ", 1)[-1] for ln in store.ledger_for(item_id)]


@pytest.fixture
def runners():
    made = []
    yield made
    for r in made:
        r.shutdown()


def test_serve_start_denies_pre_0120_idle_prompt(store_root, tmp_path, runners):
    r = _runner(store_root, tmp_path)
    _put(r, note="lane stopped: idle")
    r.start_thread()
    runners.append(r)
    assert r.lanes.get("X-1").pending is None
    assert r.lanes.get("X-1").state == "stopped"
    assert IDLE_DENY_NOTE == "idle stop: denied" and IDLE_DENY_NOTE in _notes(r)
    assert "lane permission denied: idle stop" in _ledger_notes(r.store)


@pytest.mark.parametrize("note", ["lane stopped: owner", "lane stopped: owner (laptop)",
                                  "lane stopped: handoff"])
def test_owner_stop_prompt_kept_by_tick(store_root, tmp_path, runners, note):
    r = _runner(store_root, tmp_path)
    prompt = _put(r, note=note)
    r.start_thread()
    runners.append(r)
    _tick(r)
    lane = r.lanes.get("X-1")
    assert lane.pending is not None and lane.pending.id == prompt.id
    assert not any("denied" in n for n in _notes(r))


@pytest.mark.parametrize("note", ["lane stopped: shutdown", "lane stale on start", None])
def test_ended_lane_prompt_denied(store_root, tmp_path, runners, note):
    r = _runner(store_root, tmp_path)
    _put(r, note=note)
    r.start_thread()
    runners.append(r)
    assert r.lanes.get("X-1").pending is None
    assert LANE_ENDED_DENY_NOTE == "lane ended: denied" and LANE_ENDED_DENY_NOTE in _notes(r)
    assert "lane permission denied: lane ended" in _ledger_notes(r.store)


def test_newest_stop_line_decides(store_root, tmp_path, runners):
    # An owner stop of an earlier run does not keep the card of a lane that later ended otherwise.
    r = _runner(store_root, tmp_path)
    _put(r, note="lane stopped: owner")
    r.store.ledger("X-1", by="dragonos", note="lane started")
    r.store.ledger("X-1", by="dragonos", note="lane stopped: shutdown")
    r.start_thread()
    runners.append(r)
    assert r.lanes.get("X-1").pending is None
    assert LANE_ENDED_DENY_NOTE in _notes(r)


def test_question_on_dead_lane_kept(store_root, tmp_path, runners):
    r = _runner(store_root, tmp_path)
    prompt = _put(r, kind="question", note="lane stopped: idle")
    r.start_thread()
    runners.append(r)
    _tick(r)
    lane = r.lanes.get("X-1")
    assert lane.pending is not None and lane.pending.id == prompt.id


def test_tick_denies_later_dead_prompt(store_root, tmp_path, runners):
    r = _runner(store_root, tmp_path)
    r.start_thread()
    runners.append(r)
    _put(r, note="lane stopped: shutdown")
    assert r.lanes.get("X-1").pending is not None
    _tick(r)
    assert r.lanes.get("X-1").pending is None
    assert LANE_ENDED_DENY_NOTE in _notes(r)
    assert "lane permission denied: lane ended" in _ledger_notes(r.store)


def test_remote_lane_fresh_stop_waits_out_the_grace(store_root, tmp_path, runners):
    # Ruling T4-a: a remote host's record can reach the box before its stop ledger line (two mirror
    # ops); a fresh one is left for a later tick, an old one is decided as usual.
    r = _runner(store_root, tmp_path)
    fresh = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    _put(r, "X-1", host="vps", last_activity=fresh, note="lane stopped: idle (vps)")
    _put(r, "X-2", host="vps", note="lane stopped: shutdown (vps)")
    assert DEAD_PROMPT_GRACE_S > 0
    r.start_thread()
    runners.append(r)
    _tick(r)
    assert r.lanes.get("X-1").pending is not None
    assert r.lanes.get("X-2").pending is None
    assert LANE_ENDED_DENY_NOTE in _notes(r, "X-2")


def test_answer_queued_for_offline_host_keeps_the_card(store_root, tmp_path, runners):
    # Final review #1: the owner's Allow, queued for a laptop that is off, must not be overridden by
    # a box deny; the laptop applies it when it comes back.
    r = _runner(store_root, tmp_path)
    r.cfg.host_role, r.cfg.lane_hosts, r.cfg.remote_lane_hosts = "vps", ["vps"], ["laptop"]
    project = r.store.get_project("p")
    project.host = "laptop"
    r.store.save_project(project)
    r.start_thread()
    runners.append(r)
    prompt = _put(r, host="laptop", note="lane stopped: shutdown (laptop)")
    assert r.remote_role("X-1") == "laptop" and r.is_offline("X-1")
    entry = r.reply("X-1", prompt.id, decision="allow")
    assert entry["kind"] == "delivery" and entry["type"] == "reply"
    assert r._deny_dead_prompts() == []
    _tick(r)
    lane = r.lanes.get("X-1")
    assert lane.pending is not None and lane.pending.id == prompt.id
    assert not any("denied" in n for n in _notes(r))
    assert "lane permission denied: lane ended" not in _ledger_notes(r.store)


def test_deny_dead_prompts_returns_the_denied_ids(store_root, tmp_path):
    r = _runner(store_root, tmp_path)
    _put(r, "X-1", note="lane stopped: idle")
    _put(r, "X-2", note="lane stopped: owner")
    assert r._deny_dead_prompts() == ["X-1"]
    assert r._deny_dead_prompts() == []


class _NoLedgerFor:
    """A store without ``ledger_for`` (the laptop's HostStore shape): everything else delegated."""

    def __init__(self, store):
        self.real = store

    def __getattr__(self, name):
        if name == "ledger_for":
            raise AttributeError(name)
        return getattr(self.real, name)


def test_mark_stale_denies_permission_without_ledger_read(store_root, tmp_path, runners):
    proj = tmp_path / "proj"
    proj.mkdir()
    real = _store(store_root, proj)
    stub = _NoLedgerFor(real)
    assert getattr(stub, "ledger_for", None) is None
    r = _runner(store_root, tmp_path, store=stub)
    _put(r, "X-1", state="running")
    _put(r, "X-2", note="lane stopped: shutdown")   # stopped already: no ledger read, kept here
    assert r._deny_dead_prompts() == []
    r.start_thread()
    runners.append(r)
    lane = r.lanes.get("X-1")
    assert lane.state == "stopped" and lane.pending is None
    assert LANE_ENDED_DENY_NOTE in _notes(r)
    assert "lane permission denied: lane ended" in _ledger_notes(real)
    assert r.lanes.get("X-2").pending is not None


def test_live_lane_prompt_never_swept(store_root, tmp_path, runners):
    created = []
    r = _runner(store_root, tmp_path, script=PERM_SCRIPT, created=created)
    r.start_thread()
    runners.append(r)
    r.start("X-1")
    wait(lambda: r.lanes.get("X-1") is not None and r.lanes.get("X-1").pending is not None)
    prompt = r.lanes.get("X-1").pending
    _tick(r)
    lane = r.lanes.get("X-1")
    assert lane.pending is not None and lane.pending.id == prompt.id
    assert "X-1" in r.live_ids() and created[0].permission_results == []
