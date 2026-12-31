"""v0.13.0 Task 12 (spec G2, G12, G13, Exercise 8/9): the box session host on the lane host's code."""
import os
import subprocess
import threading
import time
import uuid
from dataclasses import asdict
from types import SimpleNamespace

import pytest

from dragonos.config import Config, SessionsConfig
from dragonos.lanehost.client import BoxClient
from dragonos.lanes.dragon import DRAGON_FOLDER
from dragonos.lanes.errors import IDLE_DENY_NOTE, LANE_ENDED_DENY_NOTE
from dragonos.lanes.records import Prompt, Session
from dragonos.lanes.runner import Runner
from dragonos.sessionhost.capacity import GIB
from dragonos.sessionhost.main import ROLE, SessionHost
from dragonos.store.store import Store
from lanehost.fake_box import TOKEN
from lanes.fake import init, make_factory, result, said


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


def git(*args, cwd=None):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


@pytest.fixture
def env_back():
    saved = dict(os.environ)   # a session connect strips CLAUDE* markers from os.environ
    yield
    os.environ.clear()
    os.environ.update(saved)


@pytest.fixture
def make_host(fake_box, tmp_path, env_back):
    made = []

    def make(script=None, *, max_live=3, mem=None, seed=None, start=True, dragon=False, sleep=None):
        created: list = []
        clock = Clock()

        def runner_factory(store, cfg, *, lanes):
            return Runner(store, cfg, lanes=lanes, client_factory=make_factory(script or {}, created),
                          clock=clock)

        cfg = Config(store=tmp_path / "unused-store", host_role="vps", lane_hosts=["vps"],
                     remote_lane_hosts=["laptop"], orchestrator=True, desk_url=fake_box.url,
                     sessions=SessionsConfig(max_live=max_live))
        host = SessionHost(cfg, BoxClient(fake_box.url, TOKEN, timeout=5), runner_factory=runner_factory,
                           clock=clock, mem_reader=(mem if callable(mem) else (lambda: mem)), root=tmp_path / "cfg",
                           home=tmp_path / "home", sleep=sleep or (lambda s: None), dragon=dragon)
        if seed is not None:
            seed(host)
        if start:
            host.start()
        made.append(host)
        return SimpleNamespace(h=host, box=fake_box, created=created, clock=clock, home=tmp_path / "home")

    yield make
    for host in made:
        host.close(timeout=1)


def work(sid, action, type_, nonce=None, **fields):
    w = {"sid": sid, "action": action,
         "entry": {"kind": "delivery", "id": uuid.uuid4().hex, "type": type_, **fields}}
    if nonce is not None:
        w["nonce"] = nonce
    return w


def start_work(sid, folder, **fields):
    return work(sid, "session_start", "start", folder=folder, name=fields.pop("name", sid), mode="auto",
                new_folder=fields.pop("new_folder", False), **fields)


def _acks(h, sid):
    return [e for e in h.runner.session_records.transcript(sid) if e.get("kind") == "delivered"]


def _notes(h, sid):
    return [e["text"] for e in h.runner.session_records.transcript(sid) if e.get("kind") == "note"]


def _rec(h, sid):
    return h.runner.session_records.get(sid)


ONE_TURN = {0: [init("c-1"), said("hi"), result("c-1")]}


# -- folders --------------------------------------------------------------

def test_new_folder_git_init_under_new(make_host):
    s = make_host()
    s.box.work = [start_work("S-1", "pebble", new_folder=True)]
    assert s.h.poll_once(wait=0) == 1
    folder = s.home / "projects" / "_new" / "pebble"
    assert (folder / ".git").is_dir()
    rec = _rec(s.h, "S-1")
    assert (rec.host, rec.folder, rec.state, rec.mode) == ("box", folder.as_posix(), "idle", "auto")
    assert [a.get("error") for a in _acks(s.h, "S-1")] == [None]
    assert s.created == []   # no process before the first message


def test_missing_repo_cloned_then_runs(make_host, tmp_path):
    origin = tmp_path / "demo.git"
    seed_repo = tmp_path / "seed"
    git("init", "--bare", str(origin))
    git("init", str(seed_repo))
    (seed_repo / "README.md").write_text("hi\n", encoding="utf-8")
    git("add", "README.md", cwd=seed_repo)
    git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-m", "one", cwd=seed_repo)
    git("push", str(origin), "HEAD:refs/heads/main", cwd=seed_repo)
    s = make_host(ONE_TURN)
    s.box.work = [start_work("S-1", "demo", repo=origin.as_posix())]
    s.h.poll_once(wait=0)
    clone = s.home / "projects" / "demo"
    assert (clone / ".git").is_dir()
    assert _rec(s.h, "S-1").folder == clone.as_posix()
    assert any(n.startswith("cloning ") for n in _notes(s.h, "S-1"))
    s.box.work = [work("S-1", "session_deliver", "send", text="hello", device="phone")]
    s.h.poll_once(wait=0)
    wait(lambda: _rec(s.h, "S-1").turns == 1)
    assert s.created[0].options["cwd"] == clone.as_posix() and s.created[0].queries == ["hello"]
    # A second start for the same repo reuses the clone (no second clone, no error).
    s.box.work = [start_work("S-2", "demo", repo=origin.as_posix())]
    s.h.poll_once(wait=0)
    assert [a.get("error") for a in _acks(s.h, "S-2")] == [None]


def test_clone_failure_ends_start_with_error(make_host, tmp_path):
    s = make_host()
    s.box.work = [start_work("S-1", "ghost", repo=(tmp_path / "no-such.git").as_posix())]
    s.h.poll_once(wait=0)
    error = _acks(s.h, "S-1")[0]["error"]
    assert error.startswith("clone failed: ")
    rec = _rec(s.h, "S-1")
    assert rec.state == "closed" and rec.closed
    assert _notes(s.h, "S-1")[-1] == f"session start failed: {error}"
    assert not (s.home / "projects" / "ghost").exists()


# -- restart ----------------------------------------------------------------

def _card(pid):
    return Prompt(id=pid, kind="permission", created="2026-11-07T00:00:00Z", tool="Bash",
                  input={"command": "mkdir sub"})


def test_host_restart_parks_keeps_free_card_denies_lane_card(make_host, tmp_path):
    folder = tmp_path / "w"
    folder.mkdir()

    def seed(host):
        records = host.runner.session_records
        records.save(Session(sid="S-1", name="free", host="box", folder=folder.as_posix(), mode="ask",
                             claude_session_id="c-1", state="asks", pending=_card("p-1")))
        records.save(Session(sid="S-2", name="lane", host="box", folder=folder.as_posix(), mode="ask",
                             claude_session_id="c-2", state="asks", item_id="SES-1", pending=_card("p-2")))
        records.save(Session(sid="S-3", name="away", host="laptop", folder=folder.as_posix(), mode="ask",
                             state="working"))

    s = make_host(seed=seed)
    free, lane, away = _rec(s.h, "S-1"), _rec(s.h, "S-2"), _rec(s.h, "S-3")
    assert (free.state, free.pending.id) == ("parked", "p-1")      # the answer resumes it
    assert (lane.state, lane.pending) == ("parked", None)          # the unattended stance
    assert LANE_ENDED_DENY_NOTE in _notes(s.h, "S-2") and LANE_ENDED_DENY_NOTE not in _notes(s.h, "S-1")
    assert away.state == "working"                                 # another host's record: untouched


# -- work -------------------------------------------------------------------

def test_session_host_only_takes_box_work(make_host, tmp_path):
    s = make_host(ONE_TURN)
    folder = tmp_path / "w"
    folder.mkdir()
    s.box.add_item("X-1")
    s.box.sessions["S-7"] = asdict(Session(sid="S-7", name="lap", host="laptop", folder=folder.as_posix(),
                                           mode="auto", state="parked"))
    s.box.work = [{"item_id": "X-1", "action": "start"},              # an item lane: serve's, never here
                  work("S-7", "session_deliver", "send", text="hi")]  # a laptop session: refused
    s.h.poll_once(wait=0)
    poll = [r for r in s.box.requests if r["path"] == "/api/host/work"][-1]
    assert "sessions=1" in poll["query"]
    assert s.box.events("PUT") == [] and s.h.lanes.get("X-1") is None and s.created == []
    assert _rec(s.h, "S-7") is None
    # The session host never downloads the store's backups (the store is not its to read).
    s.box.backup = ("2026-11-07", b"db")
    s.h._daily_backup()
    assert not [r for r in s.box.requests if r["path"] == "/api/backups/latest"]
    assert not (s.h.root / "backups").exists()


def test_send_after_reopen_adopts_serve_record_and_resumes(make_host, tmp_path):
    folder = tmp_path / "home" / "projects" / "w"   # fix round 2: a box folder lives under projects/
    folder.mkdir(parents=True)
    s = make_host({0: [init("c-9"), said("back"), result("c-9")]})
    s.box.sessions["S-4"] = asdict(Session(sid="S-4", name="old", host="box", folder=folder.as_posix(),
                                           mode="ask", claude_session_id="c-9", state="parked"))
    s.box.work = [work("S-4", "session_deliver", "send", text="what file?", device="phone")]
    s.h.poll_once(wait=0)
    wait(lambda: _rec(s.h, "S-4") is not None and _rec(s.h, "S-4").turns == 1)
    assert s.created[0].options["resume"] == "c-9" and s.created[0].options["cwd"] == folder.as_posix()
    assert [a.get("error") for a in _acks(s.h, "S-4")] == [None]


def test_dragon_send_carries_the_nonce_and_store_tools(make_host, tmp_path):
    hold = threading.Event()
    folder = tmp_path / "w"
    folder.mkdir()
    s = make_host({0: [init("c-1"), ("hold", hold), result("c-1")]}, dragon=True)   # H3: the Dragon host (Task 6)
    s.box.sessions["S-1"] = asdict(Session(sid="S-1", name="Dragon", host="box", folder=DRAGON_FOLDER,
                                           mode="ask", pinned=True, state="idle"))
    s.box.work = [work("S-1", "session_deliver", "send", nonce="n-123", text="file a task")]
    s.h.poll_once(wait=0)
    wait(lambda: s.h.runner.dragon_nonce("S-1") == "n-123")
    assert "dragon_store" in s.created[0].options["mcp_servers"]
    assert s.created[0].options["cwd"] == (s.home / "projects").as_posix()   # Dragon's folder: the root
    hold.set()
    wait(lambda: s.h.runner.dragon_nonce("S-1") is None)


def test_dragon_nonce_kept_while_its_delivery_waits(make_host):
    """F-3: serve hands the nonce out on the first poll only; a send that waits (box busy) keeps it for the poll
    that applies it."""
    from dragonos.sessionhost.capacity import Admit
    hold = threading.Event()
    s = make_host({0: [init("c-1"), ("hold", hold), result("c-1")]}, dragon=True)   # Task 6: Dragon's own host
    s.box.sessions["S-1"] = asdict(Session(sid="S-1", name="Dragon", host="box", folder=DRAGON_FOLDER,
                                           mode="ask", pinned=True, state="idle"))
    real = s.h.capacity.admit
    s.h.capacity.admit = lambda sid: Admit("wait", "box busy: 1 sessions working")
    first = work("S-1", "session_deliver", "send", nonce="n-123", text="file a task")
    s.box.work = [first]
    s.h.poll_once(wait=0)
    assert s.created == [] and s.h.runner.dragon_nonce("S-1") is None
    s.h.capacity.admit = real
    s.box.work = [{k: v for k, v in first.items() if k != "nonce"}]   # later polls carry no nonce
    s.h.poll_once(wait=0)
    wait(lambda: s.h.runner.dragon_nonce("S-1") == "n-123")
    hold.set()
    wait(lambda: s.h.runner.dragon_nonce("S-1") is None)


def test_applied_delivery_is_not_applied_twice(make_host, tmp_path):
    s = make_host(ONE_TURN)
    w = start_work("S-1", "pebble", new_folder=True)
    s.box.work = [w]
    s.h.poll_once(wait=0)
    s.box.work = [w]   # serve has not seen the ack yet: the same work again
    s.h.poll_once(wait=0)
    assert len(_acks(s.h, "S-1")) == 1 and s.h.stalled


def test_frames_stream_to_the_box(make_host, tmp_path):
    s = make_host(ONE_TURN)
    s.box.work = [start_work("S-1", "pebble", new_folder=True)]
    s.h.poll_once(wait=0)
    s.box.work = [work("S-1", "session_deliver", "send", text="hello")]
    s.h.poll_once(wait=0)
    wait(lambda: _rec(s.h, "S-1").turns == 1)
    s.h.frames.flush()
    kinds = [f["type"] for sid, body in s.box.streams if sid == "S-1" for f in body["frames"]]
    assert "text" in kinds and "done" in kinds and "state" in kinds
    text = next(f for sid, body in s.box.streams for f in body["frames"] if f["type"] == "text")
    assert text["text"] == "hi" and isinstance(text["n"], int)   # the cursor rides with the frame


# -- capacity on the host -----------------------------------------------------

def _live_idle(s, sid, folder):
    s.box.work = [start_work(sid, folder, new_folder=True)]
    s.h.poll_once(wait=0)
    s.box.work = [work(sid, "session_deliver", "send", text="hi")]
    s.h.poll_once(wait=0)
    wait(lambda: _rec(s.h, sid).state == "idle" and _rec(s.h, sid).turns == 1)


def test_fourth_live_session_parks_the_longest_idle_on_the_host(make_host):
    s = make_host([ONE_TURN, ONE_TURN, ONE_TURN], max_live=2)
    _live_idle(s, "S-1", "a")
    s.clock.t += 60
    _live_idle(s, "S-2", "b")
    s.clock.t += 60
    _live_idle(s, "S-3", "c")   # the third needs a slot: S-1 (longest idle) parks
    assert _rec(s.h, "S-1").state == "parked" and _rec(s.h, "S-2").state == "idle"
    assert sorted(s.h.capacity.live()) == ["S-2", "S-3"]


def test_all_working_the_message_waits_box_busy(make_host):
    hold = threading.Event()
    s = make_host([{0: [init("c-1"), ("hold", hold), result("c-1")]}, ONE_TURN], max_live=1)
    s.box.work = [start_work("S-1", "a", new_folder=True), start_work("S-2", "b", new_folder=True)]
    s.h.poll_once(wait=0)
    s.box.work = [work("S-1", "session_deliver", "send", text="long job")]
    s.h.poll_once(wait=0)
    wait(lambda: _rec(s.h, "S-1").state == "working")
    w = work("S-2", "session_deliver", "send", text="hi")
    s.box.work = [w]
    s.h.poll_once(wait=0)
    assert len(s.created) == 1 and _acks(s.h, "S-2") == [_acks(s.h, "S-2")[0]]   # only its start's ack
    assert _notes(s.h, "S-2")[-1] == "box busy: 1 sessions working" and s.h.stalled
    s.box.work = [w]
    s.h.poll_once(wait=0)
    assert _notes(s.h, "S-2").count("box busy: 1 sessions working") == 1   # the row line once
    hold.set()
    wait(lambda: _rec(s.h, "S-1").state == "idle")
    s.box.work = [w]
    s.h.poll_once(wait=0)   # S-1 is idle now: it parks, S-2 runs
    wait(lambda: _rec(s.h, "S-2").turns == 1)
    assert _rec(s.h, "S-1").state == "parked" and len(_acks(s.h, "S-2")) == 2


def test_memory_line_refuses_a_start_with_the_figure(make_host):
    s = make_host(mem=(int(3.0 * GIB), int(3.5 * GIB)))
    s.box.work = [start_work("S-1", "a", new_folder=True)]
    s.h.poll_once(wait=0)
    assert _acks(s.h, "S-1")[0]["error"] == "box memory 3.0 of 3.5 GB"
    assert _rec(s.h, "S-1").state == "closed"
    assert not (s.home / "projects" / "_new" / "a").exists()


def test_poll_reports_the_box_free_figure(make_host):
    """Harden K-1: the box's work poll says what is free under its cgroup's memory.max (the sheet's figure);
    with no figure (no cgroup v2 limit) it sends ``free=`` so serve clears a stale one."""
    from urllib.parse import parse_qs
    mem = {"now": (int(2.4 * GIB), int(3.5 * GIB))}
    s = make_host(mem=lambda: mem["now"])

    def polled():
        q = [r for r in s.box.requests if r["path"] == "/api/host/work"][-1]["query"]
        return parse_qs(q, keep_blank_values=True)

    s.h.poll_once(wait=0)
    assert polled()["free"] == ["1.1 GB"]
    mem["now"] = (int(4.0 * GIB), int(3.5 * GIB))   # over the max: never a negative figure
    s.h.poll_once(wait=0)
    assert polled()["free"] == ["0.0 GB"]
    mem["now"] = None
    s.h.poll_once(wait=0)
    assert polled()["free"] == [""]


# -- the runner on role box drives box records (the tick), serve's does not ------------------------

def test_box_runner_tick_drives_box_lane_vps_runner_does_not(store_root, tmp_path, env_back):
    folder = tmp_path / "work"
    folder.mkdir()
    clock = Clock()
    created: list = []
    script = {0: [init("c-1"), said("ok"), result("c-1")],
              1: [("permission", "Bash", {"command": "mkdir sub"})]}
    box = Runner(Store(store_root), Config(store=store_root, host_role=ROLE, lane_hosts=[ROLE],
                                           lanes_dir=tmp_path / "lanes"),
                 client_factory=make_factory(script, created), clock=clock)
    box.start_thread()
    vps = None
    try:
        sid = box.session_create(name="w", host="box", folder=folder.as_posix(), mode="ask").sid
        box.session_send(sid, "one")
        wait(lambda: box.session_records.get(sid).turns == 1)
        item = box.session_attach(sid)
        box.session_send(sid, "make a dir")
        wait(lambda: box.session_records.get(sid).pending is not None)
        clock.t += 3600
        # Serve (role vps) on the same store ticks: a box record is not its own.
        vps = Runner(Store(store_root), Config(store=store_root, host_role="vps", lane_hosts=["vps"],
                                               lanes_dir=tmp_path / "lanes-vps"),
                     client_factory=make_factory({}, []), clock=clock)
        vps.start_thread()
        assert vps.tick() == []
        assert box.session_records.get(sid).pending is not None and box.lanes.get(item.id).state == "idle"
        # The box runner's own tick: the attached session's quiet is its lane's idle stop (B-24).
        box.tick()
        rec, lane = box.session_records.get(sid), box.lanes.get(item.id)
        assert (rec.state, rec.pending, lane.state) == ("parked", None, "stopped")
        notes = [e["text"] for e in box.session_records.transcript(sid) if e.get("kind") == "note"]
        assert IDLE_DENY_NOTE in notes
    finally:
        box.shutdown()
        if vps is not None:
            vps.shutdown()


# -- one result per query ------------------------------------------------------

def test_interrupted_turn_frees_the_gate_once_its_result_is_in(make_host, tmp_path):
    hold = threading.Event()
    s = make_host({0: [init("c-1"), ("hold", hold), result("c-1")], 1: [said("b"), result("c-1")],
                   2: [result("c-1")]})
    s.box.work = [start_work("S-1", "a", new_folder=True)]
    s.h.poll_once(wait=0)
    s.box.work = [work("S-1", "session_deliver", "send", text="one")]
    s.h.poll_once(wait=0)
    s.box.work = [work("S-1", "session_deliver", "send", text="two")]   # mid-turn: the CLI's queue
    s.h.poll_once(wait=0)
    s.box.work = [work("S-1", "session_stop", "interrupt")]
    s.h.poll_once(wait=0)
    assert s.created[0].interrupts == 1 and s.created[0].queries == ["one", "two"]
    hold.set()   # the interrupted turn's result, then the queued one's: one result per query
    wait(lambda: _rec(s.h, "S-1").turns == 2 and _rec(s.h, "S-1").state == "idle")
    live = s.h.runner._owner_sessions["S-1"]
    assert live.gate.pending == 0 and not live.gate.busy()
    out = s.h.runner.session_send("S-1", "after", system=True)
    assert out["queued"] is False   # nothing left in flight holds a system turn


# -- serve's side of a box session-backed lane --------------------------------

def test_remote_lane_stop_parks_the_box_session(store_root, tmp_path, env_back):
    """Task 11 carry: serve's owner stop of a lane whose session runs on the box queues ``park`` (idle or
    mid-turn), so the box session does not stay live behind a stopped lane; an item closed queues ``close``."""
    folder = tmp_path / "work"
    folder.mkdir()
    serve = Runner(Store(store_root), Config(store=store_root, host_role="vps", lane_hosts=["vps"],
                                             lanes_dir=tmp_path / "lanes"),
                   client_factory=make_factory({}, []))
    serve.start_thread()
    try:
        serve.session_records.save(Session(sid="S-1", name="w", host="box", folder=folder.as_posix(),
                                           mode="auto", state="idle", claude_session_id="c-1"))
        item = serve.session_attach("S-1")
        serve.stop(item.id, note="owner")
        actions = [w["action"] for w in serve.session_work("box") if w["sid"] == "S-1"]
        assert actions == ["session_park"]
        assert serve.lanes.get(item.id).state == "stopped"
    finally:
        serve.shutdown()


def test_park_work_parks_the_live_session(make_host):
    s = make_host(ONE_TURN)
    _live_idle(s, "S-1", "a")
    s.box.work = [work("S-1", "session_park", "park")]
    s.h.poll_once(wait=0)
    assert _rec(s.h, "S-1").state == "parked" and s.h.capacity.live() == []


# -- fix round 1 -------------------------------------------------------------

def test_clone_never_removes_a_folder_it_did_not_make(make_host, tmp_path):
    s = make_host()
    keep = s.home / "projects" / "demo"
    keep.mkdir(parents=True)
    (keep / "notes.txt").write_text("mine\n", encoding="utf-8")
    s.box.work = [start_work("S-1", "demo", repo=(tmp_path / "demo.git").as_posix())]
    s.h.poll_once(wait=0)
    error = _acks(s.h, "S-1")[0]["error"]
    assert error.startswith("projects/demo exists and is not a clone of ")
    assert _notes(s.h, "S-1")[-1] == f"session start failed: {error}"
    assert (keep / "notes.txt").read_text(encoding="utf-8") == "mine\n"


def test_clone_note_and_error_never_carry_a_token(make_host):
    s = make_host()
    s.box.work = [start_work("S-1", "demo", repo="https://user:tok-secret@127.0.0.1:9/x/demo.git")]
    s.h.poll_once(wait=0)
    text = " ".join(_notes(s.h, "S-1")) + " " + _acks(s.h, "S-1")[0]["error"]
    assert "cloning https://127.0.0.1:9/x/demo.git" in text and "tok-secret" not in text


def test_start_folder_error_or_parks_run_out_ends_the_start(make_host):
    s = make_host()
    (s.home / "projects").mkdir(parents=True)
    (s.home / "projects" / "_new").write_text("not a folder", encoding="utf-8")   # mkdir raises OSError
    w = start_work("S-1", "a", new_folder=True)
    s.box.work = [w]
    s.h.poll_once(wait=0)
    assert _rec(s.h, "S-1").state == "closed" and _acks(s.h, "S-1")[0].get("error")
    s.box.work = [w]   # the same work again: never acked as a success
    s.h.poll_once(wait=0)
    assert [bool(a.get("error")) for a in _acks(s.h, "S-1")] == [True]
    # Parks that never free the box: the start ends with the line, not a later "started before".
    s.h.capacity.admit_memory = lambda sid: __import__(
        "dragonos.sessionhost.capacity", fromlist=["Admit"]).Admit("park_then_run", "S-9")
    s.box.work = [start_work("S-2", "b", new_folder=True)]
    s.h.poll_once(wait=0)
    assert _acks(s.h, "S-2")[0]["error"] == "box busy: sessions are parking"
    assert _rec(s.h, "S-2").state == "closed"


def test_message_to_parked_session_waits_at_the_memory_line(make_host, tmp_path):
    folder = tmp_path / "home" / "projects" / "w"   # fix round 2: a box folder lives under projects/
    folder.mkdir(parents=True)
    mem = {"now": (int(3.0 * GIB), int(3.5 * GIB))}
    s = make_host(ONE_TURN, mem=lambda: mem["now"])
    s.box.sessions["S-4"] = asdict(Session(sid="S-4", name="old", host="box", folder=folder.as_posix(),
                                           mode="ask", claude_session_id="c-1", state="parked"))
    w = work("S-4", "session_deliver", "send", text="hello")
    s.box.work = [w]
    s.h.poll_once(wait=0)
    assert s.created == [] and _acks(s.h, "S-4") == []
    assert _notes(s.h, "S-4")[-1] == "box memory 3.0 of 3.5 GB" and s.h.stalled
    mem["now"] = (int(1.0 * GIB), int(3.5 * GIB))
    s.box.work = [w]
    s.h.poll_once(wait=0)
    wait(lambda: _rec(s.h, "S-4").turns == 1)
    assert [a.get("error") for a in _acks(s.h, "S-4")] == [None]


def test_restart_never_applies_a_delivery_twice(make_host):
    first = make_host(ONE_TURN)
    _live_idle(first, "S-1", "a")
    sent = first.box.work = [work("S-1", "session_deliver", "send", text="again")]
    first.h.poll_once(wait=0)
    wait(lambda: len(first.created[0].queries) == 2)
    first.h.close(timeout=1)
    second = make_host(ONE_TURN)   # the same config dir: a restarted host
    second.box.work = list(sent)
    second.h.poll_once(wait=0)
    assert second.created == [] and len(_acks(second.h, "S-1")) == 3   # start, hi, again: no fourth


def test_relative_folder_stays_under_projects(make_host, tmp_path):
    s = make_host()
    (s.home / "outside").mkdir(parents=True)
    s.box.work = [start_work("S-1", "../outside")]
    s.h.poll_once(wait=0)
    assert _acks(s.h, "S-1")[0]["error"] == "folder outside projects/: ../outside"
    s.box.sessions["S-2"] = asdict(Session(sid="S-2", name="x", host="box", folder="projects/../../etc",
                                           mode="ask", state="parked"))
    s.box.work = [work("S-2", "session_deliver", "send", text="hi")]
    s.h.poll_once(wait=0)
    assert _rec(s.h, "S-2") is None and s.created == []


# -- fix round 2 -------------------------------------------------------------

def test_absolute_folder_outside_projects_is_refused_on_start_and_reopen(make_host, tmp_path):
    s = make_host(ONE_TURN)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    s.box.work = [start_work("S-1", outside.as_posix())]
    s.h.poll_once(wait=0)
    assert _acks(s.h, "S-1")[0]["error"] == f"folder outside projects/: {outside.as_posix()}"
    assert _rec(s.h, "S-1").state == "closed"
    s.box.sessions["S-2"] = asdict(Session(sid="S-2", name="x", host="box", folder=outside.as_posix(),
                                           mode="auto", state="parked", claude_session_id="c-1"))
    s.box.work = [work("S-2", "session_deliver", "send", text="hi")]
    s.h.poll_once(wait=0)
    assert _rec(s.h, "S-2") is None and s.created == []


def test_absolute_folder_inside_projects_is_accepted(make_host):
    s = make_host(ONE_TURN)
    inside = s.home / "projects" / "demo"
    inside.mkdir(parents=True)
    s.box.work = [start_work("S-1", inside.as_posix())]
    s.h.poll_once(wait=0)
    assert [a.get("error") for a in _acks(s.h, "S-1")] == [None]
    assert _rec(s.h, "S-1").folder == inside.as_posix()


def test_repo_name_error_carries_no_token(make_host):
    s = make_host()
    s.box.work = [start_work("S-1", "demo", repo="https://u:tok-secret@host")]
    s.h.poll_once(wait=0)
    text = _acks(s.h, "S-1")[0]["error"] + " ".join(_notes(s.h, "S-1"))
    assert "not a repo name" in text and "tok-secret" not in text


# -- v0.13.1 Task 5 (harden H2, S-2): serve's mode and folder; the connect guard ---------------------

def _parked(s, sid, folder, **kw):
    """A parked session this host holds (its local record), as a resume finds it."""
    rec = Session(sid=sid, name="w", host="box", folder=folder, mode=kw.pop("mode", "ask"), state="parked",
                  claude_session_id="c-1", **kw)
    s.h.runner.session_records.save(rec)
    return rec


def test_connect_refuses_folder_outside(make_host):
    """A local record edited to ``folder: /`` never connects: the ack carries the refusal, a thread note says it,
    no client is made. A delivery carrying an outside folder is refused the same way."""
    s = make_host(ONE_TURN)
    _parked(s, "S-1", "/")
    s.box.work = [work("S-1", "session_deliver", "send", text="hi")]   # an old serve: no mode, no folder
    s.h.poll_once(wait=0)
    assert _acks(s.h, "S-1")[0]["error"] == "folder outside projects/: /"
    assert "session refused: folder outside projects/: /" in _notes(s.h, "S-1") and s.created == []
    inside = s.home / "projects" / "demo"
    inside.mkdir(parents=True)
    _parked(s, "S-2", inside.as_posix())
    s.box.work = [work("S-2", "session_deliver", "send", text="hi", mode="ask", folder="/etc")]
    s.h.poll_once(wait=0)
    assert _acks(s.h, "S-2")[0]["error"] == "folder outside projects/: /etc"
    assert _rec(s.h, "S-2").folder == inside.as_posix() and s.created == []


def test_send_takes_serve_mode_and_folder(make_host):
    """The delivery's mode and folder go into the local record before the turn: the CLI runs in serve's mode."""
    s = make_host(ONE_TURN)
    inside = s.home / "projects" / "demo"
    inside.mkdir(parents=True)
    _parked(s, "S-1", inside.as_posix(), mode="bypass")
    s.box.work = [work("S-1", "session_deliver", "send", text="hi", mode="ask", folder="demo")]
    s.h.poll_once(wait=0)
    wait(lambda: _rec(s.h, "S-1").turns == 1)
    assert [a.get("error") for a in _acks(s.h, "S-1")] == [None]
    assert s.created[0].options["permission_mode"] == "default" and s.created[0].options["cwd"] == inside.as_posix()
    assert _rec(s.h, "S-1").mode == "ask" and "mode: bypass -> ask" in _notes(s.h, "S-1")


def test_session_guard_settles_relative_and_refuses_a_link_out(make_host, tmp_path):
    """Fix round 1: the guard's folder is ``_local_folder``'s: a relative folder becomes the host's path, an
    absolute one inside ``projects/`` stays as given, and a link inside ``projects/`` that points out is outside."""
    from dragonos.lanes.errors import LaneError
    s = make_host()
    root = s.home / "projects"
    (root / "demo").mkdir(parents=True)
    rec = Session(sid="S-1", name="w", host="box", folder="demo", mode="ask", pinned=True)
    s.h._session_guard(rec)
    assert (rec.folder, rec.pinned) == ((root / "demo").as_posix(), False)
    rec = Session(sid="S-2", name="w", host="box", folder=(root / "demo").as_posix(), mode="ask")
    s.h._session_guard(rec)
    assert rec.folder == (root / "demo").as_posix()
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        os.symlink(outside, root / "out", target_is_directory=True)
    except OSError:
        pytest.skip("no symlink rights here (Windows without developer mode)")
    with pytest.raises(LaneError, match="folder outside projects/"):
        s.h._session_guard(Session(sid="S-3", name="w", host="box", folder=(root / "out").as_posix(), mode="ask"))


def test_connect_ignores_pinned_on_plain_host(make_host):
    """A record that says ``pinned`` on a plain session host runs as any other session: no store tools, no
    Dragon prompt (only the Dragon host, ``DRAGON``, runs a pinned session)."""
    s = make_host(ONE_TURN)
    assert s.h.DRAGON is False
    inside = s.home / "projects" / "demo"
    inside.mkdir(parents=True)
    _parked(s, "S-1", inside.as_posix(), pinned=True)
    s.box.work = [work("S-1", "session_deliver", "send", nonce="n-1", text="file a task")]
    s.h.poll_once(wait=0)
    wait(lambda: _rec(s.h, "S-1").turns == 1)
    options = s.created[0].options
    assert "dragon_store" not in options.get("mcp_servers", {}) and "system_prompt" not in options
    assert [a.get("error") for a in _acks(s.h, "S-1")] == [None]


# -- v0.13.1 Task 6 (harden H3, D2): the Dragon host and the plain host ---------------------------------------
def _dragon_on_serve(s, sid="S-1"):
    s.box.sessions[sid] = asdict(Session(sid=sid, name="Dragon", host="box", folder=DRAGON_FOLDER, mode="auto",
                                         pinned=True, state="idle"))


def test_plain_session_host_skips_pinned(make_host):
    """Work for the session serve says is Dragon reaching the plain host (an old serve): refused with the reason,
    never adopted, no process; the plain host builds no store tools at all."""
    s = make_host(ONE_TURN)
    assert s.h.DRAGON is False and s.h.runner.session_store_server is None and s.h.client.lease is None
    _dragon_on_serve(s)
    w = work("S-1", "session_deliver", "send", nonce="n-1", text="file a task")
    s.box.work = [w]
    s.h.poll_once(wait=0)
    assert s.created == [] and _rec(s.h, "S-1") is None
    assert s.h._acked[w["entry"]["id"]]["error"] == "Dragon runs on its own host"


def test_dragon_host_runs_only_dragon(make_host):
    """The Dragon host: one live session, a lease id on every call, work for any sid serve does not call Dragon
    refused (a send, a start), Dragon's own send runs with the store tools and Dragon's prompt."""
    hold = threading.Event()
    s = make_host({0: [init("c-1"), ("hold", hold), result("c-1")]}, dragon=True)
    assert s.h.DRAGON is True and s.h.capacity.max_live == 1
    lease = s.h.client.lease
    assert isinstance(lease, str) and len(lease) >= 16
    free = s.home / "projects" / "demo"
    free.mkdir(parents=True)
    s.box.sessions["S-2"] = asdict(Session(sid="S-2", name="w", host="box", folder=free.as_posix(), mode="auto",
                                           state="idle"))
    send, start = work("S-2", "session_deliver", "send", text="hi"), start_work("S-3", "pebble", new_folder=True)
    s.box.work = [send, start]
    s.h.poll_once(wait=0)
    assert s.created == [] and _rec(s.h, "S-2") is None and _rec(s.h, "S-3") is None
    assert s.h._acked[send["entry"]["id"]]["error"] == "the Dragon host runs only Dragon"
    assert s.h._acked[start["entry"]["id"]]["error"].startswith("the Dragon host runs only Dragon")
    assert not (s.home / "projects" / "_new").exists()
    _dragon_on_serve(s)
    s.box.work = [work("S-1", "session_deliver", "send", nonce="n-9", text="file a task")]
    s.h.poll_once(wait=0)
    wait(lambda: s.h.runner.dragon_nonce("S-1") == "n-9")
    options = s.created[0].options
    assert "dragon_store" in options["mcp_servers"] and "append" in options["system_prompt"]
    hold.set()
    wait(lambda: s.h.runner.dragon_nonce("S-1") is None)
    sent = [{k.lower(): v for k, v in r["headers"].items()}.get("x-host-lease") for r in s.box.requests]
    assert sent and set(sent) == {lease}   # on every call: polls, record reads, streams


def test_plain_host_never_reads_local_pinned(make_host):
    """Task 5 carried finding (H2: pinned is never read from a record on a host): a locally edited ``pinned: true``
    on the plain host changes none of the store-tool allow, the nonce kept for the turn, the record turn at close
    and the record card at the end."""
    from dragonos.lanes.dragon import STORE_MCP_NAMES
    from dragonos.lanes.session_end import RECORD_TURN_TEXT
    hold = threading.Event()
    s = make_host({0: [init("c-1"), ("hold", hold), result("c-1")], 1: [said("noted"), result("c-1")]})
    inside = s.home / "projects" / "demo"
    inside.mkdir(parents=True)
    _parked(s, "S-1", inside.as_posix(), pinned=True)
    s.box.work = [work("S-1", "session_deliver", "send", nonce="n-1", text="file a task")]
    s.h.poll_once(wait=0)
    wait(lambda: s.created and s.created[0].queries == ["file a task"])
    assert s.h.runner.dragon_nonce("S-1") is None
    assert s.h.runner._session_own_tool("S-1", STORE_MCP_NAMES[0]) == "deny"
    hold.set()
    wait(lambda: _rec(s.h, "S-1").turns == 1)
    cards = []
    s.h.runner.session_record_card = lambda sid, changed, proposals=None: cards.append(sid)
    s.box.work = [work("S-1", "session_close", "close", record_turn=True)]
    s.h.poll_once(wait=0)
    wait(lambda: cards == ["S-1"])
    assert s.created[0].queries[-1] == RECORD_TURN_TEXT and _rec(s.h, "S-1").state == "closed"


def test_dragon_host_lease_refusal_polls_again_soon(make_host):
    """H-R5 / review focus 2: a poll refused ``lease`` (another process held it) is tried again every RETRY_S,
    never after the long backoff, so the lease is taken within one window of the old holder's silence."""
    from dragonos.lanehost.client import BoxRefused
    from dragonos.lanehost.main import BACKOFF_S, LEASE_RETRY_S
    sleeps = []
    stop = threading.Event()

    def sleep(s_):
        sleeps.append(s_)
        if len(sleeps) >= 8:
            stop.set()

    s = make_host(dragon=True, sleep=sleep)

    def refused(*a, **k):
        raise BoxRefused(403, {"error": "lease"})

    announced = []
    s.h._announce_prompts = lambda: announced.append(1)
    s.h.client.work = refused
    s.h.run(stop)
    assert LEASE_RETRY_S == 2 and sleeps == [LEASE_RETRY_S] * 8
    assert s.h.box_away is False and announced == []   # fix r1: serve answered; the box is not away
    s.h.client.work = lambda *a, **k: (_ for _ in ()).throw(BoxRefused(403, {"error": "forbidden"}))
    sleeps.clear()
    stop.clear()
    s.h.run(stop)
    assert BACKOFF_S in sleeps and s.h.box_away is True and announced   # any other refusal as before


def test_dragon_host_writes_before_the_lease_are_kept(make_host):
    """Fix r1: the Dragon host's start rests Dragon (``parked`` PUT, the restart line) before its first poll; serve
    refuses them 403 ``lease`` until that poll holds the lease; they are kept and arrive after it, in order."""
    from dragonos.lanes.sessions import RESTART_LINE

    def seed(h):
        h.runner.session_records.save(Session(sid="S-1", name="Dragon", host="box", folder=DRAGON_FOLDER,
                                              mode="auto", pinned=True, state="working", claude_session_id="c-1"))
        h.mirror.flush()   # the seed's own PUT out of the way

    s = make_host(dragon=True, start=False, seed=seed)
    s.box.session_puts.clear()
    s.box.session_entries.clear()
    lease = {"error": "lease"}
    s.box.fail("PUT", "/api/sessions/", 403, times=1000, body=lease)
    s.box.fail("POST", "/api/sessions/S-1/transcript", 403, times=1000, body=lease)
    s.h.start()                                              # rests Dragon: a write before any poll
    assert s.h.mirror.flush() is False and s.h.mirror.pending() >= 2
    assert s.box.session_puts == [] and s.box.session_entries == []
    s.box._fails.clear()                                     # the first poll holds the lease
    s.h.poll_once(wait=0)
    assert s.h.mirror.flush() is True
    assert [b["state"] for sid, b in s.box.session_puts if sid == "S-1"][-1] == "parked"
    assert RESTART_LINE in [e.get("text") for sid, e in s.box.session_entries if sid == "S-1"]
