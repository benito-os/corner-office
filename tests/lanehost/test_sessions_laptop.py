"""v0.13.0 Task 13 (spec G2, G13, Exercise 6): laptop sessions on the lane host, and the session record and
transcript mirror both session hosts share, against a real served box (serve role ``vps``)."""
from __future__ import annotations

import http.client
import json
import os
import threading
import time
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from dragonos.config import Config, SessionsConfig
from dragonos.desk.events import EventHub
from dragonos.desk.server import make_server
from dragonos.lanehost.client import BoxClient
from dragonos.lanehost.main import LAPTOP_ROOT_UNSET, LaneHost
from dragonos.lanes.errors import IDLE_DENY_NOTE, LANE_ENDED_DENY_NOTE
from dragonos.lanes.records import MAX_WITHDRAWN, Prompt, Session, add_withdrawn
from dragonos.lanes.runner import LaneError, Runner
from dragonos.store.projects import Project
from dragonos.store.store import Store
from lanes.fake import init, make_factory, result, said
from surfaces import OWNER

HELLO = {0: [init("c-1"), said("hi from the laptop"), result("c-1")]}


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
def env_back():
    saved = dict(os.environ)   # a session connect strips CLAUDE* markers from os.environ
    yield
    os.environ.clear()
    os.environ.update(saved)


def _serve(tmp_path: Path, role: str, laptop_root: Path | None = None):
    store = Store(tmp_path / f"store-{role}")
    store.save_project(Project(slug="p", path="/srv/p", name="P", host="laptop", paths={"laptop": "C:/r/p"}))
    cfg = Config(store=store.root, port=0, host_role=role, lane_hosts=[role],
                 remote_lane_hosts=["laptop"] if role != "laptop" else [], surface=OWNER,
                 sessions=SessionsConfig(laptop_root=laptop_root))
    runner = Runner(store, cfg, client_factory=make_factory({}, []))
    clock = Clock()
    runner.hosts.clock = clock   # the 90 s window on a clock the test moves
    runner.start_thread()
    hub = EventHub()
    hub.bind_bus(store.bus)
    server = make_server(store, cfg, runner=runner, hub=hub)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()

    def stop():
        server.shutdown()
        hub.close()
        server.server_close()
        thread.join(timeout=5)
        runner.shutdown()
    return SimpleNamespace(server=server, store=store, runner=runner, records=runner.session_records,
                           clock=clock, stop=stop, token=server.devices.add("lap", "laptop"),
                           url="http://%s:%d" % server.server_address[:2])


@pytest.fixture
def served(tmp_path, env_back):
    s = _serve(tmp_path, "vps")
    hosts: list = []

    def host(script=None, *, laptop_root: Path | None = None) -> SimpleNamespace:
        created: list = []

        def runner_factory(store, cfg, *, lanes):
            return Runner(store, cfg, lanes=lanes, client_factory=make_factory(script or {}, created))

        cfg = Config(store=tmp_path / "unused-store", host_role="vps", lane_hosts=["vps"], desk_url=s.url,
                     sessions=SessionsConfig(laptop_root=laptop_root))
        h = LaneHost(cfg, BoxClient(s.url, s.token, timeout=5), runner_factory=runner_factory,
                     root=tmp_path / f"cfg{len(hosts)}", sleep=lambda _s: None)
        h.start()
        hosts.append(h)
        return SimpleNamespace(h=h, created=created)

    s.host = host
    try:
        yield s
    finally:
        for h in hosts:
            h.close(timeout=1)
        s.stop()


def call(s, method: str, path: str, body=None, *, token: str | None = None, cookie: str | None = None):
    host, port = s.server.server_address[:2]
    conn = http.client.HTTPConnection(host, port, timeout=5)
    headers = {"Content-Type": "application/json"} if body is not None else {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if cookie:
        headers["Cookie"] = cookie
    conn.request(method, path, None if body is None else json.dumps(body).encode("utf-8"), headers)
    r = conn.getresponse()
    out = json.loads(r.read().decode("utf-8") or "null")
    conn.close()
    return r.status, out


def _row(s, cookie, sid):
    status, body = call(s, "GET", "/api/sessions", cookie=cookie)
    assert status == 200, body
    return next(r for r in body["live"] + body["recent"] if r["sid"] == sid)


def _notes(records, sid):
    return [e["text"] for e in records.transcript(sid) if e.get("kind") == "note"]


def _settled(lh, s, sid):
    """The host's writes are at serve (the mirror flushed) and the session rests."""
    wait(lambda: lh.runner.session_records.get(sid) is not None
         and lh.runner.session_records.get(sid).state in ("idle", "parked", "closed"))
    assert lh.mirror.flush()
    return s.records.get(sid)


def _new(s, cookie, folder, **kw):
    body = {"host": "laptop", "folder": str(folder), "mode": "auto", **kw}
    status, out = call(s, "POST", "/api/sessions", body, cookie=cookie)
    assert status == 201, out
    return out


# -- Exercise 6: the laptop away, then back ---------------------------------

def test_waiting_host_when_laptop_away(served, login, tmp_path):
    s = served
    cookie = login(s.server, "phone")
    folder = tmp_path / "work"
    folder.mkdir()
    first = s.host(HELLO)
    first.h.poll_once(wait=0)                  # the laptop polled once ...
    s.clock.t += 91                            # ... over 90 s ago
    out = _new(s, cookie, folder, name="exercise")
    assert out["state"] == "waiting-host"
    row = _row(s, cookie, out["sid"])
    assert (row["state"], row["last_line"], row["host"]) == ("waiting-host", "waiting for the laptop", "laptop")
    status, sent = call(s, "POST", f"/api/sessions/{out['sid']}/send", {"text": "hello"}, cookie=cookie)
    assert status == 200 and sent["queued"] is True
    work = s.runner.session_work("laptop")
    assert [w["action"] for w in work] == ["session_start", "session_deliver"]   # queued as deliveries


def test_queued_message_runs_when_host_returns(served, login, tmp_path):
    s = served
    cookie = login(s.server, "phone")
    folder = tmp_path / "work"
    folder.mkdir()
    out = _new(s, cookie, folder, name="exercise")
    sid = out["sid"]
    assert out["state"] == "waiting-host"      # the laptop never polled
    call(s, "POST", f"/api/sessions/{sid}/send", {"text": "hello"}, cookie=cookie)
    lap = s.host(HELLO, laptop_root=tmp_path)   # harden G3: a laptop session's folder is inside laptop_root
    assert lap.h.poll_once(wait=0) == 2        # the start, then the queued message
    wait(lambda: lap.h.runner.session_records.get(sid).turns == 1)
    _settled(lap.h, s, sid)
    rec = s.records.get(sid)
    assert (rec.host, rec.folder, rec.claude_session_id, rec.turns) == ("laptop", str(folder), "c-1", 1)
    assert rec.state in ("idle", "parked") and rec.name == "exercise"
    texts = [e.get("text") for e in s.records.transcript(sid) if e.get("kind") == "text"]
    assert texts == ["hi from the laptop"]     # the queued message was answered, on serve's transcript
    assert s.runner.session_work("laptop") == []   # both acks retired the work
    assert _row(s, cookie, sid)["last_line"] == "hi from the laptop"   # the laptop is back: no waiting line
    assert lap.created[0].options["cwd"] == str(folder)


# -- folders ----------------------------------------------------------------

def test_laptop_new_folder_under_laptop_root(served, login, tmp_path):
    s = served
    cookie = login(s.server, "phone")
    root = tmp_path / "My Projects"
    root.mkdir()
    lap = s.host(laptop_root=root)
    lap.h.poll_once(wait=0)                    # connected: a start is ``starting``
    out = _new(s, cookie, "pebble", new_folder=True)
    assert out["state"] == "starting"
    lap.h.poll_once(wait=0)
    rec = _settled(lap.h, s, out["sid"])
    target = root / "_new" / "pebble"
    assert target.is_dir() and rec.folder == target.as_posix() and rec.state == "idle"
    assert s.runner.session_work("laptop") == []

    # Without laptop_root the host refuses the start: the row ends with the reason (R16).
    bare = s.host()
    out = _new(s, cookie, "pond", new_folder=True)
    bare.h.poll_once(wait=0)
    rec = _settled(bare.h, s, out["sid"])
    assert rec.state == "closed" and f"session start failed: {LAPTOP_ROOT_UNSET}" in _notes(s.records, rec.sid)
    assert s.runner.session_work("laptop") == []


def test_laptop_serve_new_folder_needs_laptop_root(tmp_path, login, env_back):
    """A laptop serve (role laptop) makes the folder itself; unset laptop_root is a 400 with the reason."""
    for root, want in ((None, 400), (tmp_path / "root", 201)):
        s = _serve(tmp_path / ("a" if root is None else "b"), "laptop", laptop_root=root)
        try:
            cookie = login(s.server, "phone")
            status, body = call(s, "POST", "/api/sessions", {"host": "laptop", "folder": "pebble", "mode": "auto",
                                                             "new_folder": True}, cookie=cookie)
            assert status == want, body
            if root is None:
                # Task 7 conversion (S-5): the reason names the setting
                assert body == {"error": "laptop_root is not set (set sessions.laptop_root)"}
            else:
                assert s.records.get(body["sid"]).folder == (root / "_new" / "pebble").as_posix()
        finally:
            s.stop()


def test_laptop_bypass_never(served, tmp_path):
    """A forged ``bypass`` start for the laptop (serve refuses it at the route) is refused by the host: no
    process, the record closed with the reason, the work acked."""
    s = served
    folder = tmp_path / "work"
    folder.mkdir()
    sid = s.records.new_sid()
    s.records.save(Session(sid=sid, name="forged", host="laptop", folder=folder.as_posix(), mode="bypass",
                           state="starting"))
    s.records.append(sid, {"kind": "delivery", "id": "d-1", "type": "start", "folder": folder.as_posix(),
                           "new_folder": False, "name": "forged", "mode": "bypass"})
    lap = s.host(HELLO)
    lap.h.poll_once(wait=0)
    rec = _settled(lap.h, s, sid)
    assert rec.state == "closed" and "session start failed: bypass is box only" in _notes(s.records, sid)
    acks = [e for e in s.records.transcript(sid) if e.get("kind") == "delivered"]
    assert [(a["ref"], a.get("error")) for a in acks] == [("d-1", "bypass is box only")]
    assert s.runner.session_work("laptop") == [] and lap.created == []


# -- the mirror -------------------------------------------------------------

def test_mirror_session_record_and_entries_idempotent(served):
    s = served
    sid = s.records.new_sid()
    s.records.save(Session(sid=sid, name="mine", host="laptop", folder="C:/w", mode="ask", state="idle",
                           item_id="SES-1", ring_anyway=True, last_owner_turn="2026-11-07T10:00:00Z",
                           created="2026-11-07T09:00:00Z"))
    s.records.append(sid, {"kind": "delivery", "id": "d-1", "type": "send", "text": "hi"})
    assert len(s.runner.session_work("laptop")) == 1
    theirs = asdict(Session(sid=sid, name="mine", host="laptop", folder="C:/w", mode="auto", state="working",
                            claude_session_id="c-1", run="r1", turns=1, created="x"))
    for _ in range(2):   # the same record twice: one record
        status, body = call(s, "PUT", f"/api/sessions/{sid}", theirs, token=s.token)
        assert status == 200, body
    rec = s.records.get(sid)
    assert (rec.state, rec.claude_session_id, rec.turns) == ("working", "c-1", 1)          # the host's
    assert (rec.mode, rec.ring_anyway, rec.last_owner_turn, rec.item_id, rec.created) == (
        "ask", True, "2026-11-07T10:00:00Z", "SES-1", "2026-11-07T09:00:00Z")              # serve's own
    entries = [{"kind": "owner", "text": "hi", "run": "r1", "seq": 1, "n": 1},
               {"kind": "delivered", "ref": "d-1", "n": 2},
               {"kind": "delivery", "id": "x", "type": "send", "text": "echo"},   # only serve mints deliveries
               {"kind": "text", "text": "hello", "run": "r1", "seq": 2, "n": 3}]
    status, body = call(s, "POST", f"/api/sessions/{sid}/transcript", {"entries": entries}, token=s.token)
    assert status == 200 and body == {"appended": 3, "last_seq": {"r1": 2}}
    status, body = call(s, "POST", f"/api/sessions/{sid}/transcript", {"entries": entries}, token=s.token)
    assert status == 200 and body["appended"] == 0     # the repeat: (run, seq) stored, the ack answered
    kinds = [e["kind"] for e in s.records.transcript(sid)]
    assert kinds == ["delivery", "owner", "delivered", "text"]
    assert [e["n"] for e in s.records.transcript(sid)] == [1, 2, 3, 4]   # serve's numbering
    assert s.runner.session_work("laptop") == []        # the mirrored ack retired the work

    # Closed on serve stays closed; reopened on serve is never closed again by a late host record.
    rec = s.records.get(sid)
    s.records.save(replace(rec, state="closed", closed="2026-11-07T11:00:00Z"))
    call(s, "PUT", f"/api/sessions/{sid}", {**theirs, "state": "idle"}, token=s.token)
    assert (s.records.get(sid).state, s.records.get(sid).closed) == ("closed", "2026-11-07T11:00:00Z")
    s.records.save(replace(s.records.get(sid), state="parked", closed=""))
    call(s, "PUT", f"/api/sessions/{sid}", {**theirs, "state": "closed", "closed": "late"}, token=s.token)
    assert (s.records.get(sid).state, s.records.get(sid).closed) == ("parked", "")

    box = s.server.devices.add("box1", "host", role="box")
    assert call(s, "PUT", f"/api/sessions/{sid}", theirs, token=box)[0] == 403
    assert call(s, "POST", f"/api/sessions/{sid}/transcript", {"entries": []}, token=box)[0] == 403
    assert call(s, "PUT", "/api/sessions/S-99", {**theirs, "sid": "S-99"}, token=s.token)[0] == 404
    assert call(s, "PUT", f"/api/sessions/{sid}", {**theirs, "state": "nope"}, token=s.token)[0] == 400


def test_host_frames_carry_serve_numbering(served):
    """B-36: a host frame's ``n`` is put in serve's numbering once one of that host's entries is stored."""
    s = served
    sid = s.records.new_sid()
    s.records.save(Session(sid=sid, name="w", host="laptop", folder="C:/w", mode="ask", state="idle"))
    s.records.append(sid, {"kind": "delivery", "id": "d-1", "type": "send", "text": "hi"})   # serve n 1
    assert "n" not in s.server.threads.host_frame(sid, {"type": "text", "text": "x", "n": 7})
    call(s, "POST", f"/api/sessions/{sid}/transcript",
         {"entries": [{"kind": "owner", "text": "hi", "run": "r1", "seq": 1, "n": 5}]}, token=s.token)
    assert s.server.threads.host_frame(sid, {"type": "text", "text": "x", "n": 6})["n"] == 3


def test_reopen_and_unknown_session_work_reach_the_host(served, login, tmp_path):
    """A session closed on the host and reopened on serve opens again there on the next message; work for a
    session the host never had is still acked to serve (never handed out again)."""
    s = served
    cookie = login(s.server, "phone")
    folder = tmp_path / "work"
    folder.mkdir()
    lap = s.host({0: [init("c-1"), said("one"), result("c-1")], 1: [said("two"), result("c-1")]},
                 laptop_root=tmp_path)   # harden G3: a laptop session's folder is inside laptop_root
    lap.h.poll_once(wait=0)
    sid = _new(s, cookie, folder)["sid"]
    lap.h.poll_once(wait=0)
    _settled(lap.h, s, sid)
    assert call(s, "POST", f"/api/sessions/{sid}/close", {}, cookie=cookie)[0] == 200
    lap.h.poll_once(wait=0)
    wait(lambda: lap.h.runner.session_records.get(sid).state == "closed")
    assert call(s, "POST", f"/api/sessions/{sid}/reopen", {}, cookie=cookie)[0] == 200
    call(s, "POST", f"/api/sessions/{sid}/send", {"text": "again"}, cookie=cookie)
    lap.h.poll_once(wait=0)
    wait(lambda: lap.h.runner.session_records.get(sid).turns >= 1)
    lap.h.mirror.flush()
    acks = [e for e in s.records.transcript(sid) if e.get("kind") == "delivered"]
    assert all(a.get("error") in (None, "cancelled") for a in acks), acks
    assert s.runner.session_work("laptop") == []

    ghost = s.records.new_sid()
    s.records.save(Session(sid=ghost, name="g", host="laptop", folder="C:/w", mode="ask", state="closed"))
    s.records.append(ghost, {"kind": "delivery", "id": "d-9", "type": "close"})
    lap.h.poll_once(wait=0)
    lap.h.mirror.flush()
    assert s.runner.session_work("laptop") == []


# -- a session-backed lane (B-28, G13) ---------------------------------------

def _attached(s, state="idle"):
    sid = s.records.new_sid()
    s.records.save(Session(sid=sid, name="task me", host="laptop", folder="C:/r/p", mode="ask", state=state,
                           claude_session_id="c-1", run="r1"))
    item = s.runner.session_attach(sid)
    return sid, item.id


def _ledger(s, item_id):
    return [line.split(" · ")[-1] for line in s.store.ledger_for(item_id, 50)]


def test_mirrored_record_moves_the_attached_lane_and_serve_denies_its_card(served):
    s = served
    sid, item_id = _attached(s)
    assert s.runner.lanes.get(item_id).state == "idle"
    card = Prompt(id="p-1", kind="permission", created="2026-11-07T10:00:00Z", tool="Bash",
                  input={"command": "ls"})
    asks = asdict(replace(s.records.get(sid), state="asks", pending=card, item_id=""))   # the host has no item_id
    assert call(s, "PUT", f"/api/sessions/{sid}", asks, token=s.token)[0] == 200
    assert s.records.get(sid).item_id == item_id       # kept
    parked = {**asks, "state": "parked"}
    assert call(s, "PUT", f"/api/sessions/{sid}", parked, token=s.token)[0] == 200
    lane = s.runner.lanes.get(item_id)
    assert lane.state == "stopped" and "lane stopped: idle (laptop)" in _ledger(s, item_id)
    # G13 on serve's sweep, once the grace for another host's record is past.
    lane.last_activity = "2026-01-01T00:00:00Z"
    s.runner.lanes.save(lane)
    assert s.runner._deny_dead_prompts() == [item_id]
    assert s.records.get(sid).pending is None and IDLE_DENY_NOTE in _notes(s.records, sid)
    assert "lane permission denied: idle stop" in _ledger(s, item_id)
    # The host still holds the card: serve queued it a withdraw (fix round 1).
    assert [(w["action"], w["entry"]["prompt_id"]) for w in s.runner.session_work("laptop")] == [
        ("session_withdraw", "p-1")]
    # A new process on the host (a new run) resumes the lane; its record still carries the denied card
    # (state asks, as a restart's connect sets it): the card never comes back on serve.
    resumed = {**parked, "state": "asks", "run": "r2"}
    assert resumed["pending"] is not None
    assert call(s, "PUT", f"/api/sessions/{sid}", resumed, token=s.token)[0] == 200
    rec = s.records.get(sid)
    assert rec.pending is None and rec.state == "idle"
    assert s.runner.lanes.get(item_id).state == "idle" and "lane resumed (laptop)" in _ledger(s, item_id)


def test_host_applies_a_withdraw_without_a_process(served, tmp_path):
    """Fix round 1 (G13): a ``withdraw`` delivery clears the host's card with no process start; the ack and the
    cleared record reach serve."""
    s = served
    folder = tmp_path / "work"
    folder.mkdir()
    card = Prompt(id="p-1", kind="permission", created="2026-11-07T10:00:00Z", tool="Bash",
                  input={"command": "ls"})
    sid = s.records.new_sid()
    rec = Session(sid=sid, name="w", host="laptop", folder=str(folder), mode="ask", state="parked",
                  claude_session_id="c-1", pending=card)
    s.records.save(replace(rec, pending=None, withdrawn=["p-1"]))   # as serve's sweep leaves it (B-45)
    s.records.append(sid, {"kind": "delivery", "id": "d-w", "type": "withdraw", "prompt_id": "p-1"})
    lap = s.host(HELLO)
    lap.h.runner.session_records.save(rec)
    lap.h.mirror.flush()
    assert s.records.get(sid).pending is None          # the merge keeps a withdrawn card off serve
    lap.h.poll_once(wait=0)
    assert lap.h.runner.session_records.get(sid).pending is None
    assert lap.h.mirror.flush() and lap.created == []   # no process
    assert s.runner.session_work("laptop") == []
    assert "card withdrawn: denied by serve" in _notes(s.records, sid)


def test_relative_folder_without_laptop_root_and_a_start_without_mode(served, tmp_path):
    """Fix round 1: a relative folder with no laptop_root is refused (never the host's working directory); a start
    with no mode closes with the reason, and its record still reaches serve (the mode is serve's field)."""
    s = served
    lap = s.host()
    for sid_folder, mode in (("rel/x", "auto"), (str(tmp_path), None)):
        sid = s.records.new_sid()
        s.records.save(Session(sid=sid, name="x", host="laptop", folder=sid_folder, mode="auto",
                               state="starting"))
        s.records.append(sid, {"kind": "delivery", "id": f"d-{sid}", "type": "start", "folder": sid_folder,
                               "new_folder": False, "name": "x", "mode": mode})
        lap.h.poll_once(wait=0)
        rec = _settled(lap.h, s, sid)
        assert rec.state == "closed" and rec.mode == "auto", (sid_folder, rec)
        note = next(n for n in _notes(s.records, sid) if n.startswith("session start failed"))
        assert ("laptop_root is not set" in note) if mode else ("unknown mode" in note)
    assert s.runner.session_work("laptop") == []


def test_host_restart_deny_note_ledgers_on_serve_and_box_lane_writes_are_taken(served):
    """Task 12 carry: the host's restart deny (a note in the session transcript) gets the item's ledger line on
    serve; a role-box host token may write a box-hosted lane's record and ledger line."""
    s = served
    sid, item_id = _attached(s)
    status, _ = call(s, "POST", f"/api/sessions/{sid}/transcript",
                     {"entries": [{"kind": "note", "text": LANE_ENDED_DENY_NOTE}]}, token=s.token)
    assert status == 200 and "lane permission denied: lane ended (laptop)" in _ledger(s, item_id)

    bsid = s.records.new_sid()
    s.records.save(Session(sid=bsid, name="box task", host="box", folder="/home/s/projects/x", mode="ask",
                           state="idle", run="r1"))
    box_item = s.runner.session_attach(bsid).id
    box = s.server.devices.add("box1", "host", role="box")
    lane = asdict(replace(s.runner.lanes.get(box_item), state="stopped"))
    assert call(s, "PUT", f"/api/lanes/{box_item}", lane, token=box)[0] == 200
    status, _ = call(s, "POST", f"/api/lanes/{box_item}/transcript",
                     {"entries": [{"kind": "ledger", "note": "lane stopped: idle"}]}, token=box)
    assert status == 200 and "lane stopped: idle (box)" in _ledger(s, box_item)


def _denied(s):
    """An attached laptop session whose card serve's sweep denied (lane stopped idle, grace past)."""
    sid, item_id = _attached(s)
    card = Prompt(id="p-1", kind="permission", created="2026-11-07T10:00:00Z", tool="Bash",
                  input={"command": "ls"})
    asks = asdict(replace(s.records.get(sid), state="asks", pending=card, item_id=""))
    call(s, "PUT", f"/api/sessions/{sid}", asks, token=s.token)
    call(s, "PUT", f"/api/sessions/{sid}", {**asks, "state": "parked"}, token=s.token)
    lane = s.runner.lanes.get(item_id)
    lane.last_activity = "2026-01-01T00:00:00Z"
    s.runner.lanes.save(lane)
    assert s.runner._deny_dead_prompts() == [item_id]
    return sid, item_id, card, asks


def _withdraws(s, sid):
    return [e for e in s.records.transcript(sid, limit=1 << 30) if e.get("type") == "withdraw"]


def test_withdrawn_card_stays_off_serve_after_rotation(served):
    """Fix round 2 (B-45): the withdrawn ids live on serve's record, so a rotated-away transcript (the withdraw
    delivery gone) still keeps a host's stale card off serve."""
    s = served
    sid, _, _, asks = _denied(s)
    assert s.records.get(sid).withdrawn == ["p-1"]
    s.records.rotate_mb, s.records.rotate_keep = 0.001, 1
    for i in range(40):
        s.records.append(sid, {"kind": "note", "text": f"filler {i} " + "x" * 200})
    assert _withdraws(s, sid) == []              # rotated past rotate_keep
    assert call(s, "PUT", f"/api/sessions/{sid}", {**asks, "state": "asks", "run": "r2"}, token=s.token)[0] == 200
    rec = s.records.get(sid)
    assert rec.pending is None and rec.state == "idle"


def test_withdrawn_keeps_the_newest_ids():
    rec = Session(sid="S-1", name="n", host="laptop", folder="C:/w", mode="ask")
    for i in range(MAX_WITHDRAWN + 5):
        assert add_withdrawn(rec, f"p-{i}")
    assert rec.withdrawn == [f"p-{i}" for i in range(5, MAX_WITHDRAWN + 5)] and len(rec.withdrawn) == 50
    assert add_withdrawn(rec, "p-54") is False and len(rec.withdrawn) == 50


def _both(s, lap, folder, *, serve_mode="ask", host_mode="ask"):
    """A parked laptop session on serve and on the host (its local record), as a resume finds it."""
    sid = s.records.new_sid()
    rec = Session(sid=sid, name="w", host="laptop", folder=str(folder), mode=serve_mode, state="parked",
                  claude_session_id="c-1", created="2026-11-08T09:00:00Z")
    s.records.save(rec)
    lap.h.runner.session_records.save(replace(rec, mode=host_mode))
    return sid


def test_host_applies_serve_mode_before_turn(served, login, tmp_path):
    """Harden H2 (S-2): a local record edited to ``bypass`` on the laptop runs serve's ``ask``: the send carries
    serve's mode and folder, the host writes them before the turn, the CLI options are built with ``default``."""
    s = served
    cookie = login(s.server, "phone")
    folder = tmp_path / "work"
    folder.mkdir()
    lap = s.host(HELLO, laptop_root=tmp_path)
    sid = _both(s, lap, folder, host_mode="bypass")
    assert call(s, "POST", f"/api/sessions/{sid}/send", {"text": "hi"}, cookie=cookie)[0] == 200
    lap.h.poll_once(wait=0)
    wait(lambda: lap.h.runner.session_records.get(sid).turns == 1)
    assert lap.created[0].options["permission_mode"] == "default" and lap.created[0].options["resume"] == "c-1"
    assert lap.h.runner.session_records.get(sid).mode == "ask"
    _settled(lap.h, s, sid)
    acks = [e for e in s.records.transcript(sid) if e.get("kind") == "delivered"]
    assert [a.get("error") for a in acks] == [None]


def test_connect_refuses_bypass_on_laptop_record(served, tmp_path):
    """A resume of a laptop record edited to ``bypass`` (an old serve's delivery: no mode) never reaches the CLI:
    the ack carries the refusal, a thread note says it, no client is made."""
    s = served
    folder = tmp_path / "work"
    folder.mkdir()
    lap = s.host(HELLO, laptop_root=tmp_path)
    sid = _both(s, lap, folder, host_mode="bypass")
    s.records.append(sid, {"kind": "delivery", "id": "d-1", "type": "send", "text": "hi"})
    lap.h.poll_once(wait=0)
    assert lap.h.mirror.flush() and lap.created == []
    acks = [e for e in s.records.transcript(sid) if e.get("kind") == "delivered"]
    assert [(a["ref"], a.get("error")) for a in acks] == [("d-1", "bypass is box only")]
    assert "session refused: bypass is box only" in _notes(s.records, sid)


def test_connect_refuses_folder_outside_laptop_root(served, tmp_path):
    """Harden G3: a laptop record whose folder is outside ``laptop_root`` (or with no ``laptop_root``) never
    connects; a send carrying an outside folder is refused before any record change."""
    s = served
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    lap = s.host(HELLO, laptop_root=root)
    sid = _both(s, lap, outside)
    s.records.append(sid, {"kind": "delivery", "id": "d-1", "type": "send", "text": "hi"})
    lap.h.poll_once(wait=0)
    assert lap.h.mirror.flush() and lap.created == []
    acks = [e for e in s.records.transcript(sid) if e.get("kind") == "delivered"]
    assert [a.get("error") for a in acks] == [f"folder outside laptop_root: {outside}"]
    inside = root / "w"
    inside.mkdir()
    sid = _both(s, lap, inside)
    s.records.append(sid, {"kind": "delivery", "id": "d-2", "type": "send", "text": "hi", "mode": "ask",
                           "folder": str(outside)})
    lap.h.poll_once(wait=0)
    assert lap.h.mirror.flush() and lap.created == []
    assert lap.h.runner.session_records.get(sid).folder == str(inside)
    assert f"session refused: folder outside laptop_root: {outside}" in _notes(s.records, sid)
    bare = s.host(HELLO)   # no laptop_root: no laptop session connects
    sid = _both(s, bare, inside)
    s.records.append(sid, {"kind": "delivery", "id": "d-3", "type": "send", "text": "hi"})
    bare.h.poll_once(wait=0)
    assert bare.h.mirror.flush() and bare.created == []
    acks = [e for e in s.records.transcript(sid) if e.get("kind") == "delivered"]
    assert [a.get("error") for a in acks] == [f"{LAPTOP_ROOT_UNSET}: {inside}"]


def test_second_sweep_queues_no_second_withdraw(served):
    s = served
    sid, item_id, card, _ = _denied(s)
    assert len(_withdraws(s, sid)) == 1
    s.records.save(replace(s.records.get(sid), pending=card))   # the same card on serve's record again
    s.runner._deny_dead_prompts()
    assert len(_withdraws(s, sid)) == 1 and s.records.get(sid).withdrawn == ["p-1"]


# -- v0.13.1 Task 7 (harden H3 laptop folders, S-5) ----------------------------------------------------------
def _start(s, lap, folder):
    """A start delivery for ``folder`` (absolute or relative), the host's poll, its settled record at serve."""
    sid = s.records.new_sid()
    s.records.save(Session(sid=sid, name="x", host="laptop", folder=folder, mode="ask", state="starting"))
    s.records.append(sid, {"kind": "delivery", "id": f"d-{sid}", "type": "start", "folder": folder,
                           "new_folder": False, "name": "x", "mode": "ask"})
    lap.h.poll_once(wait=0)
    return _settled(lap.h, s, sid)


def test_laptop_folder_must_be_under_root(served, tmp_path):
    """S-5: every laptop folder, absolute or relative, realpaths inside ``laptop_root``; an absolute one outside, a
    ``..`` one and any folder without ``laptop_root`` are refused with the reason (``set sessions.laptop_root``)."""
    s = served
    root = tmp_path / "root"
    (root / "w").mkdir(parents=True)
    outside = tmp_path / "profile"
    outside.mkdir()
    lap = s.host(laptop_root=root)
    h = lap.h
    assert h._local_folder(str(root / "w")) == str(root / "w")
    assert h._local_folder("w") == (root / "w").as_posix()
    for bad in (str(outside), "../profile", str(root / ".." / "profile"), "w/../../profile"):
        with pytest.raises(LaneError, match="folder outside laptop_root"):
            h._local_folder(bad)
    rec = _start(s, lap, str(outside))
    assert rec.state == "closed"
    assert f"session start failed: folder outside laptop_root: {outside}" in _notes(s.records, rec.sid)
    rec = _start(s, lap, str(root / "w"))
    assert rec.state == "idle" and rec.folder == str(root / "w")
    bare = s.host()
    with pytest.raises(LaneError, match="set sessions.laptop_root"):
        bare.h._local_folder(str(root / "w"))
    rec = _start(s, bare, str(root / "w"))
    assert rec.state == "closed"
    note = next(n for n in _notes(s.records, rec.sid) if n.startswith("session start failed"))
    assert "set sessions.laptop_root" in note


@pytest.mark.skipif(os.name != "nt", reason="Windows junctions")
def test_laptop_folder_realpath_junction(served, tmp_path):
    """S-5 (G3): a folder inside ``laptop_root`` that is a junction into the profile is refused; ``laptop_root``
    itself being a junction is followed (both sides realpath'd): folders under it, by either path, are inside."""
    import _winapi
    s = served
    real_root = tmp_path / "real-root"
    (real_root / "w").mkdir(parents=True)
    profile = tmp_path / "profile"
    (profile / ".ssh").mkdir(parents=True)
    hop = real_root / "hop"
    root_link = tmp_path / "root-link"
    _winapi.CreateJunction(str(profile), str(hop))
    _winapi.CreateJunction(str(real_root), str(root_link))
    try:
        lap = s.host(laptop_root=root_link)
        h = lap.h
        for bad in (str(hop), str(hop / ".ssh"), "hop", "hop/.ssh", str(root_link / "hop")):
            with pytest.raises(LaneError, match="folder outside laptop_root"):
                h._local_folder(bad)
        assert h._local_folder(str(root_link / "w")) == str(root_link / "w")
        assert h._local_folder(str(real_root / "w")) == str(real_root / "w")
        assert h._local_folder("w") == (root_link / "w").as_posix()
        rec = _start(s, lap, str(hop))
        assert rec.state == "closed" and lap.created == []
        rec = _start(s, lap, str(root_link / "w"))
        assert rec.state == "idle"
    finally:
        os.rmdir(hop)          # a junction: removes the link, never the profile behind it
        os.rmdir(root_link)
    assert (profile / ".ssh").is_dir()
