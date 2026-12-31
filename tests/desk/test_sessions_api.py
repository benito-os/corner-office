"""v0.13.0 Task 8: the sessions API (list, needs, new, thread read, send, reply, stop, close, reopen, mode,
ring) and the restart pass. A session whose host is the runner's own role runs here on the fake client; any
other is queued for its host as ``delivery`` entries (the host's work with ``sessions=1``)."""
from __future__ import annotations

import http.client
import json
import os
import sqlite3
import threading
import time
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest
from claude_agent_sdk import AssistantMessage, TextBlock, ToolResultBlock, ToolUseBlock, UserMessage

from dragonos.cards import payload_digest
from dragonos.config import Config, SessionsConfig
from dragonos.desk import access
from dragonos.desk.server import make_server
from dragonos.lanes.dragon import LEASE_HEADER
from dragonos.lanes.records import Lane, Prompt, Session, SessionStore
from dragonos.lanes.runner import Runner
from dragonos.lanes.session_end import RECORD_TURN_TEXT
from dragonos.lanes.sessions import RESTART_LINE
from dragonos.store.items import Item
from dragonos.store.store import Store
from lanes.fake import delta, init, make_factory, result, said

from .test_sse_api import SSE

ACTIONS = ("send", "reply", "stop", "close", "reopen", "mode", "ring")


def wait(cond, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return
        time.sleep(0.01)
    raise AssertionError("condition not met in time")


def _call(server, method, path, body=None, *, cookie=None, token=None, headers=None):
    host, port = server.server_address[:2]
    conn = http.client.HTTPConnection(host, port, timeout=10)
    headers = {"Content-Type": "application/json", **(headers or {})}
    if cookie:
        headers["Cookie"] = cookie
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None if body is None else json.dumps(body).encode("utf-8")
    conn.request(method, path, data, headers)
    r = conn.getresponse()
    out = json.loads(r.read().decode("utf-8"))
    conn.close()
    return r.status, out


@pytest.fixture
def serve(tmp_path, login):
    """``serve(script, role="box")``: a desk on a runner of ``role`` with the fake client factory; a box
    session runs here when ``role`` is box. ``s.cookie`` is a phone session."""
    saved = dict(os.environ)   # a session connect strips CLAUDE* markers from os.environ
    made = []

    def make(script=None, role="box", store=None, laptop_root=None):
        store = store or Store(tmp_path / "store")
        cfg = Config(store=store.root, port=0, host_role=role, lane_hosts=[role],
                     lanes_dir=tmp_path / "lanes", sessions=SessionsConfig(laptop_root=laptop_root))
        created: list = []
        runner = Runner(store, cfg, client_factory=make_factory(script or {}, created))
        runner.start_thread()
        server = make_server(store, cfg, runner=runner)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        s = SimpleNamespace(server=server, store=store, runner=runner, created=created, thread=thread,
                            records=runner.session_records, folder=_folder(tmp_path),
                            cookie=login(server, "phone"))
        made.append(s)
        return s

    yield make
    for s in made:
        stop(s)
    os.environ.clear()
    os.environ.update(saved)


def stop(s):
    if getattr(s, "stopped", False):
        return
    s.stopped = True
    s.server.shutdown()
    s.server.server_close()
    s.thread.join(timeout=5)
    s.runner.shutdown()


def _folder(tmp_path: Path) -> str:
    folder = tmp_path / "work"
    folder.mkdir(exist_ok=True)
    return folder.as_posix()


def _new(s, **kw):
    body = {"host": "box", "folder": s.folder, "name": "exercise", "mode": "auto", **kw}
    return _call(s.server, "POST", "/api/sessions", body, cookie=s.cookie)


def _act(s, sid, action, body=None):
    return _call(s.server, "POST", f"/api/sessions/{sid}/{action}", body, cookie=s.cookie)


def _thread(frames, kind=None):
    return [f for _, f in frames if f.get("type") == "thread" and (kind is None or f.get("kind") == kind)]


def _items_rows(store: Store) -> int:
    with sqlite3.connect(store.db_path) as db:
        return db.execute("SELECT count(*) FROM items").fetchone()[0]


def _notes(records, sid):
    return [e["text"] for e in records.transcript(sid) if e.get("kind") == "note"]


# -- Exercise 1 ------------------------------------------------------------------
def test_exercise_start_and_stream(serve):
    write = ToolUseBlock(id="t1", name="Write", input={"file_path": "hello.txt", "content": "hello"})
    s = serve({0: [init("c-1"), delta("Wri"), delta("ting it"),
                   AssistantMessage(content=[TextBlock(text="Writing it"), write], model="fake"),
                   UserMessage(content=[ToolResultBlock(tool_use_id="t1", content="written", is_error=False)]),
                   said("hello.txt: hello"), result("c-1")]})
    status, body = _new(s)
    assert status == 201 and set(body) == {"sid", "state"} and body["state"] == "idle"
    sid = body["sid"]
    assert s.created == []   # no turn, no process, before the first message
    sse = SSE(s.server, s.cookie)
    try:
        assert _act(s, sid, "watch")[0] == 200
        status, sent = _act(s, sid, "send", {"text": "write hello.txt with one line, then show it"})
        assert status == 200 and sent["queued"] is False
        frames = sse.frames(lambda fs: any(f.get("kind") == "done" for f in _thread(fs)))
    finally:
        sse.close()
    kinds = [f["kind"] for f in _thread(frames)]
    assert "delta" in kinds and "text" in kinds and "done" in kinds
    tool = next(f for f in _thread(frames, "tool"))
    assert tool["name"] == "Write" and tool["ok"] is True and tool["sid"] == sid
    # A delta carries the run/seq/n its block becomes: the same as the text frame that follows.
    first_delta, first_text = _thread(frames, "delta")[0], _thread(frames, "text")[0]
    assert first_text["text"] == "Writing it"
    assert [first_delta[k] for k in ("run", "seq", "n")] == [first_text[k] for k in ("run", "seq", "n")]
    rec = s.records.get(sid)
    assert first_text["run"] == rec.run and rec.run   # the record's run is the runner's stamp run
    # The thread read returns the same entries, n strictly increasing.
    status, got = _call(s.server, "GET", f"/api/sessions/{sid}", cookie=s.cookie)
    assert status == 200 and set(got) == {"session", "entries", "partial"}
    ns = [e["n"] for e in got["entries"]]
    assert ns == sorted(set(ns)) and ns[0] == 1
    texts = [e["text"] for e in got["entries"] if e["kind"] == "text"]
    assert texts == [f["text"] for f in _thread(frames, "text")]
    by_n = {e["n"]: e for e in got["entries"]}
    assert all(by_n[f["n"]]["kind"] == "text" for f in _thread(frames, "text"))
    assert got["entries"][0]["kind"] == "owner" and got["entries"][0]["device"] == "phone"
    assert got["session"]["claude_session_id"] == "c-1"


def test_thread_read_pages_after_and_before(serve):
    s = serve()
    sid = _new(s)[1]["sid"]
    for i in range(5):
        s.records.append(sid, {"kind": "note", "text": f"n{i}"})
    url = f"/api/sessions/{sid}"
    assert [e["n"] for e in _call(s.server, "GET", url + "?after=2", cookie=s.cookie)[1]["entries"]] == [3, 4, 5]
    assert [e["n"] for e in _call(s.server, "GET", url + "?before=3", cookie=s.cookie)[1]["entries"]] == [1, 2]
    assert [e["n"] for e in _call(s.server, "GET", url + "?after=1&before=4",
                                  cookie=s.cookie)[1]["entries"]] == [2, 3]
    assert _call(s.server, "GET", url + "?before=x", cookie=s.cookie)[0] == 400
    assert _call(s.server, "GET", "/api/sessions/S-99", cookie=s.cookie)[0] == 404


# -- Exercise 2 ------------------------------------------------------------------
def test_exercise_card_inline_and_needs_you(serve):
    mkdir = {"command": "mkdir sub"}
    s = serve({0: [init("c-2"),
                   AssistantMessage(content=[ToolUseBlock(id="t1", name="Bash", input=mkdir)], model="fake"),
                   ("permission", "Bash", mkdir),
                   UserMessage(content=[ToolResultBlock(tool_use_id="t1", content="", is_error=False)]),
                   result("c-2")]})
    rows_before = _items_rows(s.store)
    sid = _new(s, mode="ask")[1]["sid"]
    sse = SSE(s.server, s.cookie)
    try:
        _act(s, sid, "watch")
        _act(s, sid, "send", {"text": "run `mkdir sub`"})
        frames = sse.frames(lambda fs: bool(_thread(fs, "card")))
        card = _thread(frames, "card")[0]
        assert card["prompt"]["kind"] == "permission" and card["prompt"]["tool"] == "Bash"
        status, needs = _call(s.server, "GET", "/api/sessions?needs=owner", cookie=s.cookie)
        assert status == 200
        assert needs == [{"ref": sid, "sid": sid, "name": "exercise", "card": card["prompt"]}]
        assert _items_rows(s.store) == rows_before   # a session card never enters store.db
        status, out = _act(s, sid, "reply", {"prompt_id": card["prompt"]["id"], "option": "allow"})
        assert status == 200 and out["answer"]["decision"] == "allow"
        frames = sse.frames(lambda fs: any(f.get("kind") == "done" for f in _thread(fs)))
    finally:
        sse.close()
    assert _thread(frames, "answer")[0]["decision"] == "allow"
    assert _thread(frames, "tool")[0]["ok"] is True
    assert _call(s.server, "GET", "/api/sessions?needs=owner", cookie=s.cookie)[1] == []
    assert _items_rows(s.store) == rows_before


def test_needs_owner_lists_session_card_without_store_row(serve):
    s = serve(role="vps")
    s.store.save(Item(id="X-1", kind="task", state="in-progress", title="Fix the thing"))
    rows_before = _items_rows(s.store)
    ask = Prompt(id="p1", kind="permission", created="2026-11-07T00:00:00Z", tool="Bash",
                 input={"command": "mkdir x"})
    s.records.save(Session(sid="S-1", name="one", host="box", folder="/x", mode="ask", state="parked",
                           pending=ask, end_cards=[{"id": "e1", "kind": "record"}]))
    s.records.save(Session(sid="S-2", name="quiet", host="box", folder="/y", mode="ask", state="idle"))
    lane_q = Prompt(id="p2", kind="question", created="2026-11-07T00:00:00Z",
                    questions=[{"question": "Merge?", "options": []}])
    s.runner.lanes.save(Lane(item_id="X-1", host="vps", cwd="/w", state="idle", pending=lane_q))
    status, needs = _call(s.server, "GET", "/api/sessions?needs=owner", cookie=s.cookie)
    assert status == 200
    assert [(r["ref"], r["card"].get("id")) for r in needs] == [("S-1", "p1"), ("S-1", "e1"), ("X-1", "p2")]
    assert needs[2] == {"ref": "X-1", "item_id": "X-1", "name": "Fix the thing", "card": needs[2]["card"]}
    assert "sid" not in needs[2] and "item_id" not in needs[0]
    assert _items_rows(s.store) == rows_before
    assert _call(s.server, "GET", "/api/sessions?needs=me", cookie=s.cookie)[0] == 400


# -- the list ---------------------------------------------------------------------
def test_list_shape_pinned_live_recent_more(serve):
    s = serve(role="vps")
    s.store.save(Item(id="X-1", kind="task", state="in-progress", title="Lane task"))
    old, now = "2026-01-01T00:00:00Z", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    s.records.save(Session(sid="S-1", name="Dragon", host="box", folder="/p", mode="auto", state="parked",
                           pinned=True, last_activity=now))
    s.records.save(Session(sid="S-2", name="live", host="laptop", folder="C:/a", mode="ask", state="working",
                           last_activity=now, item_id="X-9"))
    s.records.save(Session(sid="S-3", name="recent", host="box", folder="/b", mode="auto", state="closed",
                           last_activity=now, closed=now))
    s.records.save(Session(sid="S-4", name="old", host="box", folder="/c", mode="auto", state="parked",
                           last_activity=old))
    s.records.append("S-2", {"kind": "text", "text": "first\nlast words"})
    s.runner.lanes.save(Lane(item_id="X-1", host="vps", cwd="/w", state="running", last_activity=old,
                             mode="auto"))
    s.runner.lanes.save(Lane(item_id="X-2", host="vps", cwd="/w2", state="stopped"))
    s.runner.hosts.seen("laptop")   # Task 13 (G2): a laptop row reads "waiting for the laptop" while it is away
    status, body = _call(s.server, "GET", "/api/sessions", cookie=s.cookie)
    assert status == 200
    assert set(body) == {"pinned", "live", "recent", "more", "memory_line"}
    assert body["pinned"]["sid"] == "S-1" and body["pinned"]["host"] == "box"
    assert [r["sid"] for r in body["live"]] == ["S-2", None]   # newest first; the item lane last
    row = body["live"][0]
    assert set(row) == {"sid", "name", "host", "folder", "mode", "state", "item_id", "last_line", "age",
                        "waits_on_owner"}
    assert row["host"] == "laptop" and row["last_line"] == "last words" and row["item_id"] == "X-9"
    assert row["waits_on_owner"] is False and isinstance(row["age"], int)
    lane_row = body["live"][1]
    assert (lane_row["item_id"], lane_row["name"], lane_row["host"], lane_row["state"], lane_row["mode"]) == \
        ("X-1", "Lane task", "box", "working", "auto")
    assert [r["sid"] for r in body["recent"]] == ["S-3"] and body["more"] == 1
    assert body["memory_line"] is None


# -- a new session ------------------------------------------------------------------
def test_new_session_validation(serve):
    s = serve()
    assert _new(s, host="moon")[0] == 400
    assert _new(s, mode="yolo")[0] == 400
    assert _new(s, folder="")[0] == 400
    assert _new(s, folder=s.folder + "/missing")[0] == 400   # here: the folder must exist
    assert _new(s, new_folder="yes")[0] == 400
    status, body = _new(s, name=None)
    assert status == 201 and s.records.get(body["sid"]).name == "work"   # the folder's name


def test_bypass_refused_on_laptop(serve):
    s = serve(role="vps")
    assert _new(s, host="laptop", mode="bypass") == (400, {"error": "bypass is box only"})
    sid = _new(s, host="laptop", mode="ask")[1]["sid"]
    assert _act(s, sid, "mode", {"mode": "bypass"}) == (400, {"error": "bypass is box only"})
    status, body = _new(s, host="box", mode="bypass")
    assert status == 201


def test_box_start_goes_to_the_session_host_work(serve):
    s = serve(role="vps")   # serve's own role: every box session belongs to the box session host
    status, body = _new(s, folder="pebble", new_folder=True, mode="ask")
    assert status == 201 and body["state"] == "starting"
    sid = body["sid"]
    assert s.records.get(sid).folder == "_new/pebble" and s.created == []
    box = s.server.devices.add("box1", "host", role="box")
    laptop = s.server.devices.add("lap", "laptop")
    work = _call(s.server, "GET", "/api/host/work?sessions=1", token=box)[1]["work"]
    assert [(w["sid"], w["action"]) for w in work] == [(sid, "session_start")]
    assert work[0]["entry"]["folder"] == "pebble" and work[0]["entry"]["new_folder"] is True
    assert work[0]["entry"]["mode"] == "ask"
    # A host that does not ask for session work never gets it; another role never sees this one.
    assert _call(s.server, "GET", "/api/host/work", token=box)[1]["work"] == []
    assert _call(s.server, "GET", "/api/host/work?sessions=1", token=laptop)[1]["work"] == []
    # A send and a reply wait as deliveries, in order; the host's ack clears them.
    status, sent = _act(s, sid, "send", {"text": "hi"})
    assert (status, sent["queued"], sent["state"]) == (200, True, "starting") and sent["send_id"]
    work = _call(s.server, "GET", "/api/host/work?sessions=1", token=box)[1]["work"]
    assert [w["action"] for w in work] == ["session_start", "session_deliver"]
    assert work[1]["entry"]["text"] == "hi" and work[1]["entry"]["device"] == "phone"
    s.records.append(sid, {"kind": "delivered", "ref": work[0]["entry"]["id"]})
    work = _call(s.server, "GET", "/api/host/work?sessions=1", token=box)[1]["work"]
    assert [w["action"] for w in work] == ["session_deliver"]
    assert s.records.get(sid).last_owner_turn


def test_box_start_on_a_store_project_carries_its_clone_url(serve, tmp_path):
    """F-1: a box start on a store project slug carries ``repo`` (serve's own clone's origin, never its userinfo)
    and the folder the box clone gets; a project that is no git clone carries no ``repo``."""
    import subprocess
    from dragonos.store.projects import Project
    s = serve(role="vps")
    clone = tmp_path / "serve-clone"
    clone.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=clone, check=True)
    subprocess.run(["git", "remote", "add", "origin", "https://someone:sekrit-token@git.example/owner/pebble.git"],
                   cwd=clone, check=True)
    s.store.save_project(Project(slug="pebble-proj", path=clone.as_posix(), name="pebble"))
    plain = tmp_path / "plain"
    plain.mkdir()
    s.store.save_project(Project(slug="plain-proj", path=plain.as_posix(), name="plain"))
    box = s.server.devices.add("box1", "host", role="box")
    status, body = _new(s, folder="pebble-proj", mode="ask")
    assert status == 201
    assert s.records.get(body["sid"]).folder == "pebble"
    status, other = _new(s, folder="plain-proj", mode="ask")
    assert status == 201
    work = _call(s.server, "GET", "/api/host/work?sessions=1", token=box)[1]["work"]
    entries = {w["sid"]: w["entry"] for w in work}
    first = entries[body["sid"]]
    assert first["repo"] == "https://git.example/owner/pebble.git" and first["folder"] == "pebble"
    assert "sekrit" not in json.dumps(work) and "someone" not in json.dumps(work)
    assert "repo" not in entries[other["sid"]] and entries[other["sid"]]["folder"] == "plain-proj"


def test_laptop_start_waits_for_the_host(serve):
    s = serve(role="vps")
    status, body = _new(s, host="laptop", folder="C:/proj", mode="ask")
    assert (status, body["state"]) == (201, "waiting-host")
    s.runner.hosts.seen("laptop")
    assert _new(s, host="laptop", folder="C:/proj", mode="ask")[1]["state"] == "starting"


# -- the actions ------------------------------------------------------------------
def test_send_validation_and_closed(serve):
    s = serve(role="vps")
    sid = _new(s)[1]["sid"]
    assert _act(s, sid, "send", {})[0] == 400
    assert _act(s, sid, "send", {"text": "x" * 8001})[0] == 400
    assert _act(s, "S-99", "send", {"text": "x"})[0] == 404
    assert _act(s, sid, "close")[0] == 200
    assert _act(s, sid, "send", {"text": "x"}) == (409, {"error": "session closed; reopen it first"})


def test_reply_remote_is_a_delivery(serve):
    s = serve(role="vps")
    q = Prompt(id="p1", kind="question", created="2026-11-07T00:00:00Z",
               questions=[{"question": "Which?", "options": [{"label": "A"}, {"label": "B"}]}])
    s.records.save(Session(sid="S-1", name="q", host="box", folder="/x", mode="ask", state="asks", pending=q))
    assert _act(s, "S-1", "reply", {"prompt_id": "nope", "option": "A"})[0] == 409
    assert _act(s, "S-1", "reply", {"prompt_id": "p1"})[0] == 400
    assert _act(s, "S-1", "reply", {"prompt_id": "p1", "option": "A", "confirm": "zz"})[0] == 400
    status, out = _act(s, "S-1", "reply", {"card": "p1", "option": "A", "text": "go"})
    assert status == 200 and out["answer"]["answers"] == {"Which?": "A"}
    work = s.runner.session_work("box")
    assert [w["action"] for w in work] == ["session_reply"]
    assert work[0]["entry"]["prompt_id"] == "p1" and work[0]["entry"]["text"] == "go"
    assert s.records.get("S-1").pending is not None   # as a remote lane: the host's record clears it


def test_stop_interrupts(serve):
    hold = threading.Event()
    s = serve({0: [init("c-1"), ("hold", hold), result("c-1")]})
    try:
        sid = _new(s)[1]["sid"]
        _act(s, sid, "send", {"text": "long job"})
        wait(lambda: s.records.get(sid).state == "working")
        assert _act(s, sid, "stop")[0] == 200
        assert s.created[0].interrupts == 1 and "interrupted by the owner" in _notes(s.records, sid)
    finally:
        hold.set()
    # Remote: an interrupt is queued only while a turn is in flight.
    s.records.save(Session(sid="S-50", name="r", host="laptop", folder="/x", mode="ask", state="idle"))
    assert _act(s, "S-50", "stop")[0] == 200 and s.runner.session_work("laptop") == []
    s.records.save(Session(sid="S-50", name="r", host="laptop", folder="/x", mode="ask", state="working"))
    _act(s, "S-50", "stop")
    assert [w["action"] for w in s.runner.session_work("laptop")] == ["session_stop"]


def test_close_and_reopen(serve):
    # Task 16: an owner turn and no proposals: the close sends the record turn first (query 1 answers it).
    s = serve({0: [init("c-1"), result("c-1")], 1: [result("c-1")]})
    sid = _new(s)[1]["sid"]
    _act(s, sid, "send", {"text": "hi"})
    wait(lambda: s.records.get(sid).state == "idle" and s.records.get(sid).turns == 1)
    assert _act(s, sid, "close") == (200, {"sid": sid, "state": "closed"})
    assert s.created[0].queries[-1] == RECORD_TURN_TEXT
    assert _act(s, sid, "reopen") == (200, {"sid": sid, "state": "parked"})
    # Remote: the waiting work is cancelled and the host gets a close; reopen needs no host.
    s.records.save(Session(sid="S-60", name="r", host="laptop", folder="/x", mode="ask", state="waiting-host"))
    _act(s, "S-60", "send", {"text": "queued"})
    assert _act(s, "S-60", "close") == (200, {"sid": "S-60", "state": "closed"})
    assert [w["action"] for w in s.runner.session_work("laptop")] == ["session_close"]
    assert s.runner.session_work("laptop")[0]["entry"]["record_turn"] is True   # serve's word: an owner turn
    assert _act(s, "S-60", "reopen") == (200, {"sid": "S-60", "state": "idle"})
    assert _notes(s.records, "S-60")[-2:] == ["session closed", "session reopened"]


def test_attached_session_has_no_close(serve):
    s = serve(role="vps")
    s.records.save(Session(sid="S-1", name="t", host="box", folder="/x", mode="ask", state="idle", item_id="X-1"))
    # Task 11 conversion: the brief's words (was "an attached session stops with its task")
    assert _act(s, "S-1", "close") == (409, {"error": "stop the lane or move the item"})


def test_dragon_close_409(serve):
    s = serve(role="vps")
    s.records.save(Session(sid="S-1", name="Dragon", host="box", folder="/p", mode="auto", state="idle",
                           pinned=True))
    assert _act(s, "S-1", "close") == (409, {"error": "Dragon does not close"})
    assert s.records.get("S-1").state == "idle"


def test_mode_change(serve):
    s = serve()
    sid = _new(s, mode="auto")[1]["sid"]
    assert _act(s, sid, "mode", {"mode": "nope"})[0] == 400
    assert _act(s, sid, "mode", {"mode": "ask"}) == (200, {"mode": "ask", "applied": True, "state": "idle"})
    assert "mode: auto -> ask" in _notes(s.records, sid)
    s.records.save(Session(sid="S-70", name="r", host="laptop", folder="/x", mode="ask", state="idle"))
    assert _act(s, "S-70", "mode", {"mode": "auto"})[1]["mode"] == "auto"
    assert [w["entry"]["mode"] for w in s.runner.session_work("laptop")] == ["auto"]


def test_ring_flag_and_note(serve):
    s = serve()
    sid = _new(s)[1]["sid"]
    assert _act(s, sid, "ring", {"on": "yes"})[0] == 400
    assert _act(s, sid, "ring", {"on": True}) == (200, {"sid": sid, "ring_anyway": True})
    assert s.records.get(sid).ring_anyway is True and "ring anyway: on" in _notes(s.records, sid)
    s.records.save(Session(sid="S-80", name="r", host="laptop", folder="/x", mode="ask", state="idle"))
    assert _act(s, "S-80", "ring", {"on": True})[1]["ring_anyway"] is True
    assert s.records.get("S-80").ring_anyway is True


# -- Exercise 3: restart ----------------------------------------------------------
def test_restart_parks_and_adds_interrupted_line(serve, tmp_path):
    hold = threading.Event()
    s = serve([{0: [init("c-1"), said("wrote hello.txt"), result("c-1")],
                1: [init("c-1"), ("hold", hold), result("c-1")]}])
    sid = _new(s)[1]["sid"]
    _act(s, sid, "send", {"text": "write hello.txt"})
    wait(lambda: s.records.get(sid).state == "idle" and s.records.get(sid).turns == 1)
    _act(s, sid, "send", {"text": "and another"})
    wait(lambda: s.records.get(sid).state == "working")
    stop(s)   # serve restart: the turn in flight is cut
    hold.set()
    rec = s.records.get(sid)
    assert rec.state == "parked" and rec.claude_session_id == "c-1"
    assert _notes(s.records, sid)[-1] == RESTART_LINE
    t = serve({0: [said("hello.txt"), result("c-1")]}, store=Store(s.store.root))
    status, body = _call(t.server, "GET", "/api/sessions", cookie=t.cookie)
    row = next(r for r in body["recent"] if r["sid"] == sid)
    assert (row["name"], row["state"], row["last_line"]) == ("exercise", "parked", RESTART_LINE)
    assert _act(t, sid, "send", {"text": "what file did you write?"})[0] == 200
    assert t.created[0].options["resume"] == "c-1"   # the same Claude session id
    wait(lambda: t.records.get(sid).state == "idle")
    assert t.records.get(sid).claude_session_id == "c-1"


def test_sessions_on_start_after_a_crash(tmp_path):
    """No shutdown ran (a crash): the next start parks this host's sessions; the working one gets the line;
    a free session's card stays; another host's records are not touched; nothing is re-sent."""
    store = Store(tmp_path / "store")
    records = SessionStore(store)
    card = Prompt(id="p1", kind="permission", created="2026-11-07T00:00:00Z", tool="Bash")
    records.save(Session(sid="S-1", name="w", host="box", folder="/a", mode="auto", state="working",
                         claude_session_id="c-1"))
    records.save(Session(sid="S-2", name="a", host="box", folder="/a", mode="ask", state="asks",
                         claude_session_id="c-2", pending=card))
    records.save(Session(sid="S-3", name="i", host="box", folder="/a", mode="ask", state="idle"))
    records.save(Session(sid="S-4", name="l", host="laptop", folder="/a", mode="ask", state="working"))
    records.save(Session(sid="S-5", name="c", host="box", folder="/a", mode="ask", state="closed"))
    created: list = []
    runner = Runner(store, Config(store=store.root, host_role="box", lane_hosts=["box"],
                                  lanes_dir=tmp_path / "lanes"),
                    client_factory=make_factory({}, created))
    runner.start_thread()
    try:
        got = {sid: runner.session_records.get(sid) for sid in ("S-1", "S-2", "S-3", "S-4", "S-5")}
        assert {sid: r.state for sid, r in got.items()} == \
            {"S-1": "parked", "S-2": "parked", "S-3": "idle", "S-4": "working", "S-5": "closed"}
        assert got["S-2"].pending is not None and got["S-2"].pending.id == "p1"
        assert _notes(runner.session_records, "S-1") == [RESTART_LINE]
        assert _notes(runner.session_records, "S-2") == []
        assert created == []
    finally:
        runner.shutdown()


# -- kinds -----------------------------------------------------------------------
def test_tv_kind_has_no_session_routes(serve, login):
    s = serve(role="vps")
    sid = _new(s)[1]["sid"]
    tv = login(s.server, "tv")
    assert _call(s.server, "GET", "/api/sessions", cookie=tv)[0] == 403
    assert _call(s.server, "POST", "/api/sessions", {"host": "box"}, cookie=tv)[0] == 403
    assert _call(s.server, "GET", f"/api/sessions/{sid}", cookie=tv)[0] == 403
    for action in ACTIONS:
        assert _call(s.server, "POST", f"/api/sessions/{sid}/{action}", {}, cookie=tv)[0] == 403
        for kind in ("phone", "desk"):
            assert access.allowed(kind, "POST", f"/api/sessions/S-1/{action}")
        for kind in ("tv", "laptop", "host", "bridge"):
            assert not access.allowed(kind, "POST", f"/api/sessions/S-1/{action}")
    for kind in ("tv", "laptop", "host"):
        assert not access.allowed(kind, "POST", "/api/sessions")
    # Task 9 conversion (R13): a host token reads the list for the read tools; the tv still does not.
    assert not access.allowed("tv", "GET", "/api/sessions")
    for kind in ("laptop", "host"):
        assert access.allowed(kind, "GET", "/api/sessions")


# -- fix round 1: card-only session cards (G7) ------------------------------------
def test_card_only_session_card_needs_the_confirm_digest(serve):
    pay = {"amount": 5}
    s = serve({0: [init("c-3"), ("permission", "mcp__x__create_payment", pay), result("c-3")]})
    sid = _new(s, mode="ask")[1]["sid"]
    _act(s, sid, "send", {"text": "pay the bill"})
    wait(lambda: s.records.get(sid).pending is not None)
    pid = s.records.get(sid).pending.id
    needs = _call(s.server, "GET", "/api/sessions?needs=owner", cookie=s.cookie)[1]
    assert (needs[0]["card"]["card_class"], needs[0]["card"]["card_only"]) == ("money", True)
    pending = _call(s.server, "GET", f"/api/sessions/{sid}", cookie=s.cookie)[1]["session"]["pending"]
    assert (pending["card_class"], pending["card_only"]) == ("money", True)
    status, body = _act(s, sid, "reply", {"prompt_id": pid, "option": "allow"})
    assert status == 409 and body["error"] == "confirm"
    assert "mcp__x__create_payment" in body["payload"] and pid in body["confirm_text"]
    assert _act(s, sid, "reply", {"prompt_id": pid, "option": "allow", "confirm": "0" * 64})[0] == 409
    assert s.records.get(sid).pending is not None   # nothing answered yet
    digest = payload_digest(body["confirm_text"])
    status, out = _act(s, sid, "reply", {"prompt_id": pid, "option": "allow", "confirm": digest})
    assert status == 200 and out["answer"]["decision"] == "allow"
    assert f"phone: allow · confirm: {digest[:12]}" in _notes(s.records, sid)
    # A deny binds its own text: the allow's digest does not fit it.
    s.records.save(Session(sid="S-90", name="r", host="laptop", folder="/x", mode="ask", state="asks",
                           pending=Prompt(id="p9", kind="permission", created="2026-11-07T00:00:00Z",
                                          tool="mcp__x__create_payment", input=pay)))
    status, body = _act(s, "S-90", "reply", {"prompt_id": "p9", "option": "deny"})
    assert status == 409 and body["error"] == "confirm"
    ok = payload_digest(body["confirm_text"])
    assert _act(s, "S-90", "reply", {"prompt_id": "p9", "option": "deny", "confirm": ok})[0] == 200
    assert [w["action"] for w in s.runner.session_work("laptop")] == ["session_reply"]


def test_ordinary_session_card_needs_no_confirm(serve):
    s = serve(role="vps")
    s.records.save(Session(sid="S-1", name="r", host="box", folder="/x", mode="ask", state="asks",
                           pending=Prompt(id="p1", kind="permission", created="2026-11-07T00:00:00Z",
                                          tool="Bash", input={"command": "mkdir sub"})))
    needs = _call(s.server, "GET", "/api/sessions?needs=owner", cookie=s.cookie)[1]
    assert (needs[0]["card"]["card_class"], needs[0]["card"]["card_only"]) == (None, False)
    assert _act(s, "S-1", "reply", {"prompt_id": "p1", "option": "allow"})[0] == 200


def test_remote_mode_mid_turn_is_not_applied_yet(serve):
    s = serve(role="vps")
    s.records.save(Session(sid="S-1", name="r", host="box", folder="/x", mode="ask", state="working"))
    assert _act(s, "S-1", "mode", {"mode": "auto"}) == (200, {"mode": "auto", "applied": False,
                                                              "state": "working"})


# -- Exercise 5 (Task 11): Make it a task, Open a session on this ------------------------------------------------
def test_exercise_make_it_a_task(serve):
    s = serve({0: [init("c-1"), said("Done: hello.txt written"), result("c-1")], 1: [result("c-1")]})
    sid = _new(s)[1]["sid"]
    _act(s, sid, "send", {"text": "write hello.txt"})
    wait(lambda: s.records.get(sid).state == "idle" and s.records.get(sid).turns == 1)
    status, out = _act(s, sid, "task")
    assert status == 200 and out["sid"] == sid and out["state"] == "in-progress"
    item_id = out["item_id"]
    item = s.store.get(item_id)
    assert item.extra["session"] == sid and item.project == "inbox"   # this store has no project for the folder
    lane = _call(s.server, "GET", f"/api/items/{item_id}/lane", cookie=s.cookie)[1]["lane"]
    assert lane["session_id"] == "c-1" and lane["session"] == sid
    rows = _call(s.server, "GET", "/api/sessions", cookie=s.cookie)[1]["live"]
    assert [r["item_id"] for r in rows if r["sid"] == sid] == [item_id]   # the task badge
    assert all(r["sid"] for r in rows)                                    # no second row for its lane
    # Open a session on this: the session's thread, nothing starts.
    assert _call(s.server, "POST", f"/api/items/{item_id}/session", {}, cookie=s.cookie) == (
        200, {"sid": sid, "started": False})
    # The item card's lane send is an owner message to the session (one client, the session's mode).
    status, view = _call(s.server, "POST", f"/api/items/{item_id}/lane/send", {"text": "more"}, cookie=s.cookie)
    assert status == 200 and view["sid"] == sid
    wait(lambda: s.records.get(sid).turns == 2)
    assert len(s.created) == 1 and s.created[0].query_modes == ["auto", "auto"]
    # Close is refused; the lane's stop parks it with no git.
    assert _act(s, sid, "close") == (409, {"error": "stop the lane or move the item"})
    status, view = _call(s.server, "POST", f"/api/items/{item_id}/lane/stop", {}, cookie=s.cookie)
    assert status == 200 and view["lane"]["state"] == "stopped"
    assert s.records.get(sid).state == "parked"
    assert _act(s, "S-404", "task")[0] == 404   # an unknown sid


def test_open_a_session_on_an_item_without_a_lane(serve, tmp_path):
    from dragonos.store.projects import Project
    s = serve({0: [init("l-1"), result("l-1")], 1: [result("l-1")]})
    s.store.save_project(Project(slug="demo", path=s.folder, name="demo", host="box"))
    s.store.save(Item(id="X-1", kind="task", state="open", title="Fix the thing", project="demo"))
    status, out = _call(s.server, "POST", "/api/items/X-1/session", {"first_line": "look at the logs"},
                        cookie=s.cookie)
    assert (status, out) == (200, {"item_id": "X-1", "started": True})
    wait(lambda: len(s.created) == 1 and len(s.created[0].queries) == 2)
    assert s.created[0].queries[1] == "look at the logs"
    assert _call(s.server, "POST", "/api/items/X-1/session", {}, cookie=s.cookie)[1] == {
        "item_id": "X-1", "started": False}
    assert _call(s.server, "POST", "/api/items/NOPE/session", {}, cookie=s.cookie)[0] == 404
    assert _call(s.server, "POST", "/api/items/X-1/session", {"first_line": 3}, cookie=s.cookie)[0] == 400


# -- v0.13.1 Task 2 (L7-4): serve's clock on a mirrored entry -------------------------------------
def test_mirrored_entry_gets_serve_time(serve):
    s = serve(role="vps")   # every box session belongs to the box session host
    sid = _new(s, folder="pebble", new_folder=True, mode="ask")[1]["sid"]
    box = s.server.devices.add("box1", "host", role="box")
    entries = [{"kind": "note", "text": "from the host", "t": "2000-01-01T00:00:00Z", "n": 7},
               {"kind": "note", "text": "no stamp"},
               {"kind": "note", "text": "forged", "host_t": "1999-01-01T00:00:00Z"}]
    before = time.strftime("%Y-%m-%dT%H:%M", time.gmtime())
    status, out = _call(s.server, "POST", f"/api/sessions/{sid}/transcript", {"entries": entries}, token=box)
    assert status == 200 and out["appended"] == 3
    got = {e.get("text"): e for e in s.records.transcript(sid)}
    stored = got["from the host"]
    assert stored["host_t"] == "2000-01-01T00:00:00Z"
    assert stored["t"] != stored["host_t"] and stored["t"] >= before   # serve's now, not the host's clock
    assert "host_t" not in got["no stamp"] and got["no stamp"]["t"] >= before
    assert "host_t" not in got["forged"] and got["forged"]["t"] >= before   # a sent host_t is never kept


# -- v0.13.1 Task 5 (harden H2: S-2, S-12, S-13) --------------------------------------------------
def test_send_delivery_carries_mode_and_folder(serve):
    """Serve is the source of a remote session's mode and folder on every turn: send and reply deliveries carry
    serve's (the host writes them into its record before the turn)."""
    s = serve(role="vps")
    sid = _new(s, folder="pebble", new_folder=True, mode="ask")[1]["sid"]
    assert _act(s, sid, "send", {"text": "hi"})[0] == 200
    send = [w["entry"] for w in s.runner.session_work("box") if w["action"] == "session_deliver"][0]
    assert (send["mode"], send["folder"]) == ("ask", "_new/pebble")
    q = Prompt(id="p1", kind="question", created="2026-11-07T00:00:00Z",
               questions=[{"question": "Which?", "options": [{"label": "A"}, {"label": "B"}]}])
    s.records.save(Session(sid="S-9", name="q", host="box", folder="/home/s/projects/x", mode="auto",
                           state="asks", pending=q))
    assert _act(s, "S-9", "reply", {"prompt_id": "p1", "option": "A"})[0] == 200
    reply = [w["entry"] for w in s.runner.session_work("box") if w["sid"] == "S-9"][0]
    assert (reply["type"], reply["mode"], reply["folder"]) == ("reply", "auto", "/home/s/projects/x")


# -- v0.13.1 Task 8 (harden H4, S-4): the pending frames -------------------------------------------------------
def test_owner_send_emits_pending_queued_then_delivered(serve):
    """An owner send (and reply) queued for a remote host is a ``pending`` ``queued`` thread frame; the host's
    ack of it is ``delivered``. Serve's own frames: the host's stream cannot post them (test_threads)."""
    s = serve(role="vps")
    sid = _new(s, folder="pebble", new_folder=True, mode="ask")[1]["sid"]
    box = s.server.devices.add("box1", "host", role="box")
    seen = []
    real = s.server.threads.on_frame
    s.server.threads.on_frame = lambda f_sid, f: (seen.append((f_sid, f)), real(f_sid, f))
    pending = lambda: [(f_sid, f) for f_sid, f in seen if f.get("type") == "pending"]   # noqa: E731
    assert _act(s, sid, "send", {"text": "hi"})[0] == 200
    assert pending() == [(sid, {"type": "pending", "stage": "queued"})]
    send = [w["entry"] for w in s.runner.session_work("box") if w["action"] == "session_deliver"][0]
    acks = {"entries": [{"kind": "delivered", "ref": send["id"]}]}
    assert _call(s.server, "POST", f"/api/sessions/{sid}/transcript", acks, token=box)[0] == 200
    assert pending()[-1] == (sid, {"type": "pending", "stage": "delivered"}) and len(pending()) == 2
    # a repeated ack retires nothing: no second delivered frame
    assert _call(s.server, "POST", f"/api/sessions/{sid}/transcript", acks, token=box)[0] == 200
    assert len(pending()) == 2
    # a reply queued for the host: queued too
    q = Prompt(id="p1", kind="question", created="2026-11-07T00:00:00Z",
               questions=[{"question": "Which?", "options": [{"label": "A"}, {"label": "B"}]}])
    s.records.save(Session(sid="S-9", name="q", host="box", folder="/x", mode="ask", state="asks", pending=q))
    assert _act(s, "S-9", "reply", {"prompt_id": "p1", "option": "A"})[0] == 200
    assert pending()[-1] == ("S-9", {"type": "pending", "stage": "queued"})


def _box_put(s, sid, **fields):
    if getattr(s, "box_token", None) is None:
        s.box_token = s.server.devices.add("box1", "host", role="box")
    body = {**asdict(s.records.get(sid)), **fields}
    return _call(s.server, "PUT", f"/api/sessions/{sid}", body, token=s.box_token)


def test_host_put_cannot_set_item_id(serve):
    s = serve(role="vps")
    sid = _new(s, folder="pebble", new_folder=True, mode="ask")[1]["sid"]
    status, _ = _box_put(s, sid, state="idle", item_id="X-1")
    assert status == 200 and s.records.get(sid).item_id == "" and s.records.get(sid).state == "idle"


def test_host_put_clamps_future_last_activity(serve):
    s = serve(role="vps")
    sid = _new(s, folder="pebble", new_folder=True, mode="ask")[1]["sid"]
    before = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    assert _box_put(s, sid, state="idle", last_activity="2999-01-01T00:00:00Z")[0] == 200
    stamp = s.records.get(sid).last_activity
    assert before <= stamp <= time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def test_host_put_limits(serve):
    """A host PUT's pending card has at most 8 questions, its end cards at most 8, no string over 8,000
    characters: over is 413 and serve's record stays as it was."""
    s = serve(role="vps")
    sid = _new(s, folder="pebble", new_folder=True, mode="ask")[1]["sid"]
    q = {"id": "p1", "kind": "question", "created": "2026-11-08T00:00:00Z",
         "questions": [{"question": f"Q{i}?", "options": [{"label": "A"}]} for i in range(9)]}
    status, body = _box_put(s, sid, state="asks", pending=q)
    assert status == 413, body
    card = {"id": "c", "kind": "note", "title": "t"}
    assert _box_put(s, sid, state="idle", end_cards=[card] * 9)[0] == 413
    assert _box_put(s, sid, state="idle", end_cards=[{**card, "title": "x" * 9000}])[0] == 413
    perm = {"id": "p2", "kind": "permission", "created": "2026-11-08T00:00:00Z", "tool": "Bash",
            "input": {"command": "x" * 9000}}
    assert _box_put(s, sid, state="asks", pending=perm)[0] == 413
    rec = s.records.get(sid)
    assert rec.pending is None and rec.end_cards == [] and rec.state == "starting"
    # At the limits: taken. A home-change card's diff keeps its own cut (claudehome.pending.MAX_DIFF).
    home = {"id": "home-change-x", "kind": "home-change", "title": "t",
            "files": [{"path": "skills/a/SKILL.md", "diff": "d" * 20_000}]}
    ok = {**q, "questions": q["questions"][:8]}
    status, body = _box_put(s, sid, state="asks", pending=ok, end_cards=[card] * 7 + [home])
    assert status == 200, body
    assert len(s.records.get(sid).pending.questions) == 8 and len(s.records.get(sid).end_cards) == 8


def _home_card(sid, n=1, diff="+one\n", sha="1" * 64, cut=False, path="skills/a/SKILL.md"):
    return {"id": f"home-change-{sid}-{n}", "kind": "home-change", "title": "t", "base": "b" * 40,
            "files": [{"path": path, "diff": diff, "sha256": sha, "cut": cut}]}


def _home_reply(card, accept=(), decline=None, **over):
    """R-S2: the page's home-change reply: it names the card it showed (``card_id``) and the digest of the shown
    files' sha256 (``session_routes.home_digest``, mirrored by sessions.js)."""
    from dragonos.desk.session_routes import home_digest   # local: the module's other tests run without it
    body = {"card": "home-change", "card_id": card["id"], "digest": home_digest(card), "accept": list(accept)}
    if decline is not None:
        body["decline"] = list(decline)
    return {**body, **over}


def test_second_home_card_while_one_open_is_409(serve):
    """R-S2: one home-change card per session: a PUT that adds a second while one is open is 409 "a home-change
    card is open" and serve's record stays as it was; the host's next push (the open card answered and dropped,
    the next one alone) is taken."""
    s = serve(role="vps")
    sid = _new(s, folder="pebble", new_folder=True, mode="ask")[1]["sid"]
    first = _home_card(sid)
    assert _box_put(s, sid, state="idle", end_cards=[first])[0] == 200
    nxt = _home_card(sid, n=2, diff="+two\n", sha="3" * 64)
    status, body = _box_put(s, sid, state="working", end_cards=[first, nxt])
    assert status == 409 and body["error"] == "a home-change card is open", body
    rec = s.records.get(sid)
    assert rec.end_cards == [first] and rec.state == "idle"
    assert set(rec.home_seen) == {first["id"]}
    # two new cards at once on a session with none open: refused the same way
    sid2 = _new(s, folder="cobble", new_folder=True, mode="ask")[1]["sid"]
    two = [_home_card(sid2), _home_card(sid2, n=2, sha="3" * 64)]
    assert _box_put(s, sid2, state="idle", end_cards=two)[0] == 409
    assert s.records.get(sid2).end_cards == [] and s.records.get(sid2).home_seen == {}
    # the retry: the open card gone, the next alone
    assert _box_put(s, sid, state="idle", end_cards=[nxt])[0] == 200
    rec = s.records.get(sid)
    assert rec.end_cards == [nxt] and set(rec.home_seen) == {first["id"], nxt["id"]}
    from dragonos.desk.session_routes import home_digest
    assert rec.home_seen[nxt["id"]]["files"] == home_digest(nxt) and rec.home_seen[nxt["id"]]["first_seen"]
    # home_seen is serve's own: a host PUT never writes it
    assert _box_put(s, sid, state="idle", end_cards=[nxt], home_seen={})[0] == 200
    assert set(s.records.get(sid).home_seen) == {first["id"], nxt["id"]}


def test_reply_with_matching_card_id_and_digest_commits(serve):
    """R-S2: a reply naming the open card and the digest of its files is queued with the files as shown; a reply
    with no card_id, another card's id, no digest or another digest is 409 and queues nothing."""
    s = serve(role="vps")
    sid = _new(s, folder="pebble", new_folder=True, mode="ask")[1]["sid"]
    card = _home_card(sid)
    assert _box_put(s, sid, state="idle", end_cards=[card])[0] == 200
    accept = ["skills/a/SKILL.md"]
    bad = [{"card": "home-change", "accept": accept},
           _home_reply(card, accept=accept, card_id=f"home-change-{sid}-2"),
           {k: v for k, v in _home_reply(card, accept=accept).items() if k != "digest"},
           _home_reply(card, accept=accept, digest="0" * 64)]
    for body in bad:
        status, out = _act(s, sid, "reply", body)
        assert status == 409, (body, out)
    assert not [x for x in s.runner.session_work("box") if x["action"] == "session_home_change"]
    status, out = _act(s, sid, "reply", _home_reply(card, accept=accept))
    assert status == 200 and out["accept"] == accept, out
    work = [x for x in s.runner.session_work("box") if x["action"] == "session_home_change"]
    assert work[-1]["entry"]["files"] == {"skills/a/SKILL.md": {"sha256": "1" * 64, "diff": "+one\n"}}


def test_accepted_list_served_to_laptop_and_host_tokens(serve, login):
    """Hook v3 I-1: an accepted home-change reply appends ``{sid, card_id, path, sha256, when}`` per accepted file
    to ``<store>/claude-home/accepted.jsonl`` (a declined file, or a refused reply, appends nothing);
    ``GET /api/claude-home/accepted?since=`` serves ``{accepted, next}`` to laptop and host tokens; the Dragon
    token, a page and a bridge get 403; a bad ``since`` is 400."""
    s = serve(role="vps")
    sid = _new(s, folder="pebble", new_folder=True, mode="ask")[1]["sid"]
    card = _home_card(sid)
    card["files"].append({"path": "plugins.txt", "diff": "+p\n", "sha256": "4" * 64, "cut": False})
    assert _box_put(s, sid, state="idle", end_cards=[card])[0] == 200
    assert _act(s, sid, "reply", _home_reply(card, accept=["skills/a/SKILL.md"], digest="0" * 64))[0] == 409
    status, out = _act(s, sid, "reply", _home_reply(card, accept=["skills/a/SKILL.md"], decline=["plugins.txt"]))
    assert status == 200, out
    lines = (s.store.root / "claude-home" / "accepted.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert {k: entry[k] for k in ("sid", "card_id", "path", "sha256")} == \
        {"sid": sid, "card_id": card["id"], "path": "skills/a/SKILL.md", "sha256": "1" * 64}
    assert entry["when"]
    laptop = s.server.devices.add("lap", "laptop")
    host = s.server.devices.add("box2", "host", role="box")
    for token in (laptop, host):
        status, body = _call(s.server, "GET", "/api/claude-home/accepted?since=0", token=token)
        assert status == 200 and body == {"accepted": [entry], "next": 1}, body
        assert _call(s.server, "GET", "/api/claude-home/accepted", token=token)[1]["next"] == 1
        assert _call(s.server, "GET", "/api/claude-home/accepted?since=1", token=token)[1] == \
            {"accepted": [], "next": 1}
        assert _call(s.server, "GET", "/api/claude-home/accepted?since=x", token=token)[0] == 400
        assert _call(s.server, "GET", "/api/claude-home/accepted?since=-1", token=token)[0] == 400
    dragon = s.server.devices.add("dragon", "host", role="box", dragon=True)
    assert _call(s.server, "GET", "/api/claude-home/accepted", token=dragon)[0] == 403
    assert _call(s.server, "GET", "/api/claude-home/accepted", cookie=s.cookie)[0] == 403
    assert _call(s.server, "GET", "/api/claude-home/accepted", cookie=login(s.server, "desk"))[0] == 403
    for kind in ("tv", "phone", "desk", "bridge"):
        assert not access.allowed(kind, "GET", "/api/claude-home/accepted")
    for kind in ("laptop", "host"):
        assert access.allowed(kind, "GET", "/api/claude-home/accepted")
    assert not access.dragon_allowed("GET", "/api/claude-home/accepted")


def test_serve_keeps_first_seen_home_card(serve):
    """Harden H5 (S-8, H-R16): a home-change card never changes once serve has seen it; a later PUT with another
    diff under the same id leaves serve's card as it was; the next card (``-<n+1>``) is taken."""
    s = serve(role="vps")
    sid = _new(s, folder="pebble", new_folder=True, mode="ask")[1]["sid"]
    card = _home_card(sid)
    assert _box_put(s, sid, state="idle", end_cards=[card])[0] == 200
    forged = _home_card(sid, diff="+evil\n", sha="2" * 64)
    assert _box_put(s, sid, state="idle", end_cards=[forged])[0] == 200
    assert s.records.get(sid).end_cards == [card]
    nxt = _home_card(sid, n=2, diff="+two\n", sha="3" * 64)
    assert _box_put(s, sid, state="idle", end_cards=[nxt])[0] == 200
    assert s.records.get(sid).end_cards == [nxt]
    # the accept delivery carries the files as serve showed them
    status, out = _act(s, sid, "reply", _home_reply(nxt, accept=["skills/a/SKILL.md"]))
    assert status == 200, out
    work = [x for x in s.runner.session_work("box") if x["action"] == "session_home_change"]
    assert work[-1]["entry"]["files"] == {"skills/a/SKILL.md": {"sha256": "3" * 64, "diff": "+two\n"}}


def test_cut_card_cannot_be_accepted(serve):
    """Harden H5 (S-8): a card with a cut diff is Decline only; serve refuses an accept with 409."""
    s = serve(role="vps")
    sid = _new(s, folder="pebble", new_folder=True, mode="ask")[1]["sid"]
    card = _home_card(sid, diff="x" * 100 + "\n... (diff cut)\n", cut=True)
    card["files"].append({"path": "plugins.txt", "diff": "+p\n", "sha256": "4" * 64, "cut": False})
    assert _box_put(s, sid, state="idle", end_cards=[card])[0] == 200
    for accept in (["skills/a/SKILL.md"], ["plugins.txt"]):
        status, out = _act(s, sid, "reply", _home_reply(card, accept=accept))
        assert status == 409 and "too large" in out["error"], out
    assert not [x for x in s.runner.session_work("box") if x["action"] == "session_home_change"]
    status, out = _act(s, sid, "reply", _home_reply(card, accept=[],
                                                    decline=["skills/a/SKILL.md", "plugins.txt"]))
    assert status == 200 and out["decline"] == ["skills/a/SKILL.md", "plugins.txt"]
    work = [x for x in s.runner.session_work("box") if x["action"] == "session_home_change"]
    assert work[-1]["entry"]["accept"] == [] and work[-1]["entry"]["files"] == {}
    # fix r1: a binary file's card (no cut flag) is Decline only too
    sid2 = _new(s, folder="cobble", new_folder=True, mode="ask")[1]["sid"]
    binary = _home_card(sid2, diff="(binary file changed)\n")
    assert _box_put(s, sid2, state="idle", end_cards=[binary])[0] == 200
    status, out = _act(s, sid2, "reply", _home_reply(binary, accept=["skills/a/SKILL.md"]))
    assert status == 409 and "too large" in out["error"], out


def test_host_put_keeps_serve_folder_once_reported(serve):
    """Fix round 1 (S-2): a host PUT sets serve's folder only while serve's is not yet the host's real path (a
    start, or a relative ``_new/<name>``/repo/``projects`` folder); after that serve's folder stands."""
    s = serve(role="vps")
    sid = _new(s, folder="pebble", new_folder=True, mode="ask")[1]["sid"]
    real = "/home/s/projects/_new/pebble"
    assert _box_put(s, sid, state="idle", folder=real)[0] == 200
    assert s.records.get(sid).folder == real                      # the start's real path is taken
    assert _box_put(s, sid, state="idle", folder="/home/s/projects/other")[0] == 200
    assert s.records.get(sid).folder == real                      # a sibling cannot repoint it
    s.records.save(Session(sid="S-8", name="Dragon", host="box", folder="projects", mode="ask", state="idle"))
    assert _box_put(s, "S-8", folder="/home/s/projects")[0] == 200
    assert s.records.get("S-8").folder == "/home/s/projects"      # relative: not yet the host's path
    # Fix round 2: the host's state never opens the folder again (PUT starting, then a new folder).
    assert _box_put(s, sid, state="starting")[0] == 200
    assert _box_put(s, sid, state="idle", folder="/home/s/projects/evil")[0] == 200
    assert s.records.get(sid).folder == real
    # A relative host folder is never taken (serve's stays repointable only toward a real path).
    rel = _new(s, folder="cobble", new_folder=True, mode="ask")[1]["sid"]
    assert _box_put(s, rel, state="idle", folder="evil")[0] == 200
    assert s.records.get(rel).folder == "_new/cobble"
    # A PUT without a folder keeps serve's.
    body = {k: v for k, v in asdict(s.records.get(sid)).items() if k != "folder"}
    status, _ = _call(s.server, "PUT", f"/api/sessions/{sid}", {**body, "state": "idle"}, token=s.box_token)
    assert status == 200 and s.records.get(sid).folder == real
    # A Windows path is absolute too (a laptop record on serve): once there it stays.
    s.records.save(Session(sid="S-7", name="w", host="box", folder="C:/r/p", mode="ask", state="idle"))
    assert _box_put(s, "S-7", folder="/home/s/projects/x")[0] == 200
    assert s.records.get("S-7").folder == "C:/r/p"


def _proposals(s, sid, token, body):
    return _call(s.server, "POST", f"/api/sessions/{sid}/proposals", body, token=token)


def test_proposals_total_cap(serve):
    s = serve(role="vps")
    sid = _new(s, folder="pebble", new_folder=True, mode="ask")[1]["sid"]
    box = s.server.devices.add("box1", "host", role="box")
    note = {"ref": "X-1", "text": "n"}
    for _ in range(10):   # 20 per call (the per-call cap), 200 in all
        assert _proposals(s, sid, box, {"notes": [note] * 20})[0] == 200
    assert _proposals(s, sid, box, {"notes": [note]}) == (409, {"error": "proposal cap"})
    assert len(s.records.get(sid).proposals["notes"]) == 200
    assert _proposals(s, sid, box, {"status": [{"project": "p", "text": "green"}]})[0] == 200   # per kind
    # Fix round 1: a session this runner holds is capped by the runner itself (the in-process read tools too).
    local = serve(role="box", store=Store(s.store.root.parent / "store-box"))
    lsid = _new(local)[1]["sid"]
    host = local.server.devices.add("box2", "host", role="box")
    for _ in range(10):
        assert _proposals(local, lsid, host, {"notes": [note] * 20})[0] == 200
    assert _proposals(local, lsid, host, {"notes": [note]}) == (409, {"error": "proposal cap"})
    from dragonos.lanes.storetools import ProposalCap
    with pytest.raises(ProposalCap):
        local.runner.session_propose_here(lsid, [("notes", note)])   # LocalAccess.propose's path
    assert len(local.records.get(lsid).proposals["notes"]) == 200


def test_proposal_entry_names_source_device(serve):
    s = serve(role="vps")
    sid = _new(s, folder="pebble", new_folder=True, mode="ask")[1]["sid"]
    box = s.server.devices.add("box1", "host", role="box")
    status, body = _proposals(s, sid, box, {"notes": [{"ref": "X-1", "text": "n", "from": "phone"}]})
    assert status == 200
    assert s.records.get(sid).proposals["notes"] == [{"ref": "X-1", "text": "n", "from": "box1"}]
    local = serve(role="box", store=Store(s.store.root.parent / "store-box"))   # a session this runner holds
    lsid = _new(local)[1]["sid"]
    host = local.server.devices.add("box2", "host", role="box")
    assert _proposals(local, lsid, host, {"notes": [{"ref": "X-1", "text": "here"}]})[0] == 200
    assert local.records.get(lsid).proposals["notes"] == [{"ref": "X-1", "text": "here", "from": "box2"}]


# -- hook v3 H-R1 (Task 17): the owner-command card -----------------------------------------------------------------
OWNER_ROOT = "C:/r/Projects"   # a laptop root as serve's config holds it (read lexically on the box)
OWNER_PATH = "/api/sessions/owner-command"


def _owner(s, body, **kw):
    return _call(s.server, "POST", OWNER_PATH, body, **kw)


def test_owner_command_card_needs_cookie_and_confirm(serve, login):
    """Only a phone or desk cookie makes an owner-command card (a laptop, host or Dragon token and the TV: 403); the
    first POST is 409 ``card-only`` with ``payload_text`` and ``payload_digest``, a wrong digest too; a folder off
    ``laptop_root`` is 400; the confirmed one is an owner-only laptop record whose one card is the command, queued
    as ``owner-command`` work. It takes no message or task; a host PUT keeps serve's command and closes it."""
    s = serve(role="vps", laptop_root=Path(OWNER_ROOT))
    body = {"command": "gh auth status", "folder": "work"}
    laptop = s.server.devices.add("lap", "laptop")
    box = s.server.devices.add("box2", "host", role="box")
    dragon = s.server.devices.add("dragon", "host", role="box", dragon=True)
    for token in (laptop, box, dragon):
        assert _owner(s, body, token=token)[0] == 403
    assert _owner(s, body, cookie=login(s.server, "tv"))[0] == 403
    for kind in ("tv", "laptop", "host", "bridge"):
        assert not access.allowed(kind, "POST", OWNER_PATH)
    assert not access.dragon_allowed("POST", OWNER_PATH)
    assert s.records.list() == []
    status, out = _owner(s, body, cookie=s.cookie)
    assert status == 409 and out["error"] == "card-only", out
    assert out["payload_text"] == ("Run a command on the laptop (PowerShell 7, as you)\n"
                                   "in: C:/r/Projects/work\ngh auth status")
    assert out["payload_digest"] == payload_digest(out["payload_text"])
    assert _owner(s, {**body, "confirm": "0" * 64}, cookie=s.cookie)[0] == 409
    for folder in ("C:/elsewhere", "../x", "C:/r/Projects/../x", "D:/r/Projects/w", ""):
        assert _owner(s, {**body, "folder": folder, "confirm": out["payload_digest"]}, cookie=s.cookie)[0] == 400
    assert s.records.list() == []
    status, made = _owner(s, {**body, "confirm": out["payload_digest"]}, cookie=s.cookie)
    assert status == 201, made
    sid = made["sid"]
    rec = s.records.get(sid)
    assert (rec.kind, rec.host, rec.folder, rec.state) == ("owner-command", "laptop", "C:/r/Projects/work",
                                                          "waiting-host")
    assert [c["kind"] for c in rec.end_cards] == ["owner-command"]
    card = rec.end_cards[0]
    assert (card["id"], card["command"], card["folder"]) == (made["card_id"], "gh auth status", "C:/r/Projects/work")
    work = s.runner.session_work("laptop")
    assert [(w["action"], w["entry"]["command"], w["entry"]["card_id"]) for w in work] == \
        [("session_owner_command", "gh auth status", made["card_id"])]
    # A desk cookie too; an absolute folder under the root (Windows paths compare without case).
    desk = login(s.server, "desk")
    other = {"command": "dir", "folder": "c:/r/projects/x"}
    status, out2 = _owner(s, other, cookie=desk)
    assert status == 409
    assert _owner(s, {**other, "confirm": out2["payload_digest"]}, cookie=desk)[0] == 201
    for action, b in (("send", {"text": "x"}), ("task", None), ("mode", {"mode": "auto"}), ("reopen", None)):
        assert _act(s, sid, action, b)[0] == 409
    needs = _call(s.server, "GET", "/api/sessions?needs=owner", cookie=s.cookie)[1]
    assert all(r.get("sid") != sid for r in needs)
    put = {**asdict(rec), "state": "closed", "closed": "2026-11-11T00:00:00Z", "kind": "",
           "end_cards": [{**card, "command": "rm -r x", "state": "closed", "code": 0, "line": "exit 0"}]}
    assert _call(s.server, "PUT", f"/api/sessions/{sid}", put, token=laptop)[0] == 200
    rec = s.records.get(sid)
    assert (rec.state, rec.kind) == ("closed", "owner-command")
    assert {k: rec.end_cards[0][k] for k in ("command", "state", "code", "line")} == \
        {"command": "gh auth status", "state": "closed", "code": 0, "line": "exit 0"}
    plain = serve(role="vps", store=Store(s.store.root.parent / "store-plain"))   # no laptop_root: 400
    assert _owner(plain, body, cookie=plain.cookie)[0] == 400


def test_owner_command_hidden_from_tokens(serve, login):
    """Fix round 1: an owner-command record is the owner's: the Dragon token and a box host token get 403 on its
    thread and no row in the list or Needs; the laptop token reads its thread (its lane host checks serve's card)
    but gets no row; a cookie sees both."""
    s = serve(role="vps", laptop_root=Path(OWNER_ROOT))
    body = {"command": "gh auth status -t", "folder": "work"}
    digest = _owner(s, body, cookie=s.cookie)[1]["payload_digest"]
    sid = _owner(s, {**body, "confirm": digest}, cookie=s.cookie)[1]["sid"]
    other = _new(s, folder="pebble", new_folder=True, mode="ask")[1]["sid"]
    laptop = s.server.devices.add("lap", "laptop")
    box = s.server.devices.add("box2", "host", role="box")
    dragon = s.server.devices.add("dragon", "host", role="box", dragon=True)
    lease = {LEASE_HEADER: "lease-of-the-dragon-host"}
    assert _call(s.server, "GET", "/api/host/work?sessions=1", token=dragon, headers=lease)[0] == 200   # the lease
    for token in (dragon, box):
        status, out = _call(s.server, "GET", f"/api/sessions/{sid}", token=token, headers=lease)
        # the plain box token meets H-R11's laptop line first; Dragon (which reads laptop threads) meets this one
        assert (status, out) == (403, {"error": "owner command" if token == dragon else "laptop session"}), out
        assert _call(s.server, "GET", f"/api/sessions/{other}", token=token, headers=lease)[0] == 200
    assert _call(s.server, "POST", f"/api/sessions/{sid}/proposals", {"notes": []}, token=box)[0] == 403
    for token in (dragon, box, laptop):
        status, listed = _call(s.server, "GET", "/api/sessions", token=token, headers=lease)
        assert status == 200, listed
        rows = [r for k in ("live", "recent") for r in listed[k]]
        assert sid not in {r["sid"] for r in rows} and other in {r["sid"] for r in rows}
        assert "gh auth status" not in json.dumps(listed)
        status, needs = _call(s.server, "GET", "/api/sessions?needs=owner", token=token, headers=lease)
        assert status == 200 and "gh auth status" not in json.dumps(needs)
    status, out = _call(s.server, "GET", f"/api/sessions/{sid}", token=laptop)
    assert status == 200 and out["session"]["kind"] == "owner-command"
    assert _call(s.server, "POST", f"/api/sessions/{sid}/proposals", {"notes": []}, token=laptop)[0] == 403
    status, listed = _call(s.server, "GET", "/api/sessions", cookie=s.cookie)
    assert status == 200 and sid in {r["sid"] for k in ("live", "recent") for r in listed[k]}
    assert _call(s.server, "GET", f"/api/sessions/{sid}", cookie=s.cookie)[0] == 200


def test_status_offers_the_owner_command_sheet_to_a_cookie_only(serve, login):
    """Hook v3 Task 18: ``/api/status`` carries ``owner_command`` ({laptop_root}) only for a phone or desk cookie, only
    on a serve with a laptop lane host and ``sessions.laptop_root``; tokens never see the path."""
    s = serve(role="vps", laptop_root=Path(OWNER_ROOT))
    assert _call(s.server, "GET", "/api/status", cookie=s.cookie)[1]["owner_command"] is None   # no laptop host yet
    s.runner.cfg.remote_lane_hosts = ["laptop"]
    view = _call(s.server, "GET", "/api/status", cookie=s.cookie)[1]["owner_command"]
    assert view == {"laptop_root": Path(OWNER_ROOT).as_posix()}
    tv = login(s.server, "tv")   # final review M-4: a tv cookie is never offered the sheet (its POST is 403)
    assert _call(s.server, "GET", "/api/status", cookie=tv)[1]["owner_command"] is None
    laptop = s.server.devices.add("lap", "laptop")
    assert "owner_command" not in (_call(s.server, "GET", "/api/status", token=laptop)[1] or {})   # a token never sees the path
    local = serve(role="laptop", laptop_root=Path(OWNER_ROOT))
    local.runner.cfg.remote_lane_hosts = ["laptop"]
    assert _call(local.server, "GET", "/api/status", cookie=local.cookie)[1]["owner_command"] is None
    bare = serve(role="vps")
    bare.runner.cfg.remote_lane_hosts = ["laptop"]
    assert _call(bare.server, "GET", "/api/status", cookie=bare.cookie)[1]["owner_command"] is None
