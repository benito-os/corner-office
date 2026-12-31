"""v0.13.0 Task 10 (spec G8, R18, Exercise 7): serve's side of the pinned Dragon session. An owner message to
Dragon opens a turn window whose nonce rides with the delivery (memory only); ``POST /api/dragon/<tool>`` is taken
only from kind ``host`` role ``box``, for Dragon's sid, inside that window and with its nonce."""
from __future__ import annotations

import http.client
import json
import os
import threading
import time
from types import SimpleNamespace

import pytest

from dragonos.cards import payload_digest
from dragonos.config import Config
from dragonos.desk.server import make_server
from dragonos.lanehost.client import BoxClient, BoxRefused
from dragonos.lanes.dragon import STORE_SERVER, ensure_dragon, store_handlers
from dragonos.lanes.records import Prompt, Session
from dragonos.lanes.runner import Runner
from dragonos.store.items import Item, Option
from dragonos.store.projects import Project
from dragonos.store.store import Store
from lanes.fake import init, make_factory, result, said
from lanes.test_dragon import StoreFake

OWNER_TEXT = "file a task in the scratch project: check the exercise"


def wait(cond, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return
        time.sleep(0.01)
    raise AssertionError("condition not met in time")


LEASE = "lease-of-the-dragon-host"   # harden H3: the Dragon host's poll lease in these tests (it polls first)


def _call(server, method, path, body=None, *, cookie=None, token=None, nonce=None, lease=LEASE):
    host, port = server.server_address[:2]
    conn = http.client.HTTPConnection(host, port, timeout=10)
    headers = {"Content-Type": "application/json"}
    if cookie:
        headers["Cookie"] = cookie
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if nonce is not None:
        headers["X-Dragon-Nonce"] = nonce
    if lease is not None:
        headers["X-Host-Lease"] = lease
    data = None if body is None else json.dumps(body).encode("utf-8")
    conn.request(method, path, data, headers)
    r = conn.getresponse()
    out = json.loads(r.read().decode("utf-8"))
    conn.close()
    return r.status, out


@pytest.fixture
def serve(tmp_path, login):
    """``serve(script, role="vps")``: a desk on a runner of ``role``; Dragon is made (host box), so with role
    vps it is remote (the production shape) and with role box it runs here on the StoreFake client. ``s.box``
    is the Dragon host's token (kind host role box, the ``dragon`` flag; harden H3) whose lease ``LEASE`` has
    polled once (it holds the poll lease), ``s.plain`` the sessions uid's box token, ``s.cookie`` a phone session."""
    saved = dict(os.environ)
    made = []

    def make(script=None, role="vps"):
        store = Store(tmp_path / "store")
        store.save_project(Project(slug="scratch", path=(tmp_path / "scratch").as_posix(), name="scratch"))
        cfg = Config(store=store.root, port=0, host_role=role, lane_hosts=[role], lanes_dir=tmp_path / "lanes")
        created: list = []
        runner = Runner(store, cfg, client_factory=make_factory(script or {}, created, client_cls=StoreFake))
        server = make_server(store, cfg, runner=runner)
        dragon = ensure_dragon(runner)
        if role == "box":
            dragon.folder = tmp_path.as_posix()
            runner.session_records.save(dragon)
        runner.start_thread()
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        host, port = server.server_address[:2]
        s = SimpleNamespace(server=server, store=store, runner=runner, created=created, thread=thread,
                            records=runner.session_records, dragon=dragon.sid, cookie=login(server, "phone"),
                            box=server.devices.add("box1", "host", role="box", dragon=True),
                            plain=server.devices.add("sessions1", "host", role="box"),
                            base=f"http://{host}:{port}", frames=[])
        # Task 6 conversion: the Dragon host's token polls first, so its lease holds (H3).
        assert _call(server, "GET", "/api/host/work?sessions=1", token=s.box)[0] == 200
        real = server.threads.on_frame

        def spy(sid, frame):
            s.frames.append((sid, frame))
            real(sid, frame)

        server.threads.on_frame = spy
        made.append(s)
        return s

    yield make
    for s in made:
        s.server.shutdown()
        s.server.server_close()
        s.thread.join(timeout=5)
        s.runner.shutdown()
        s.store.close()
    os.environ.clear()
    os.environ.update(saved)


def _say(s, text, sid=None):
    return _call(s.server, "POST", f"/api/sessions/{sid or s.dragon}/send", {"text": text}, cookie=s.cookie)


def _work(s, token=None):
    status, body = _call(s.server, "GET", "/api/host/work?sessions=1", token=token or s.box)
    assert status == 200
    return body["work"]


def _nonce(s, text):
    """Owner message to the remote Dragon, then the box host's work poll: that delivery's nonce."""
    assert _say(s, text)[0] == 200
    sends = [w for w in _work(s) if w["sid"] == s.dragon and w["action"] == "session_deliver"
             and w["entry"]["text"] == text]
    assert len(sends) == 1
    return sends[0]["nonce"]


def _done(s, turn="owner"):
    """The box host's done frame of Dragon's turn (the stream route)."""
    frame = {"type": "done", "subtype": "success", "turn": turn}
    assert _call(s.server, "POST", f"/api/sessions/{s.dragon}/stream", {"frames": [frame]}, token=s.box)[0] == 200


def _dragon(s, tool, body, nonce, token=None):
    return _call(s.server, "POST", f"/api/dragon/{tool}", {"sid": s.dragon, **body}, token=token or s.box,
                 nonce=nonce)


# -- Exercise 7 ---------------------------------------------------------------------------------------------
def test_file_task_on_owner_turn(serve):
    """Here, end to end: the owner's message, Dragon's file_task through the store server over the box token
    with the turn's nonce, the tool line in the thread and the new item."""
    s = serve({0: [init("c-1"), ("tool", "mcp__dragon_store__file_task",
                                 {"title": "check the exercise", "project": "scratch"}),
                   said("Filed it."), result("c-1")]}, role="box")
    client = BoxClient(s.base, s.box, lease=LEASE)
    used: list = []

    def call(tool, body, nonce):
        used.append(nonce)
        return client.dragon(tool, body, nonce)

    s.runner.session_store_server = lambda rec: {
        "type": "sdk", "name": STORE_SERVER,
        "handlers": store_handlers(call, rec.sid, lambda: s.runner.dragon_nonce(rec.sid))}
    assert _say(s, OWNER_TEXT)[0] == 200
    wait(lambda: any(f.get("type") == "done" for sid, f in s.frames if sid == s.dragon))
    tools = [f for sid, f in s.frames if sid == s.dragon and f.get("type") == "tool"]
    assert [(t["name"], t["ok"]) for t in tools] == [("mcp__dragon_store__file_task", True)]
    items = [i for i in s.store.list_items(project="scratch") if i.title == "check the exercise"]
    assert len(items) == 1 and items[0].kind == "task" and items[0].state == "open"
    assert items[0].source == "dragon" and items[0].id.startswith("DRG-")
    assert any("filed by dragon" in line for line in s.store.ledger_for(items[0].id, 5))
    # the turn is over: the same call with that turn's nonce is refused now
    assert len(used) == 1
    assert _dragon(s, "file_task", {"title": "again", "project": "scratch"}, used[0]) ==         (403, {"error": "no open owner turn"})


def test_remote_nonce_rides_with_the_delivery(serve):
    s = serve()
    nonce = _nonce(s, OWNER_TEXT)
    assert isinstance(nonce, str) and len(nonce) >= 32
    # on disk the delivery has no nonce: only the work reply carries it
    raw = (s.records.dir(s.dragon) / "transcript.jsonl").read_text(encoding="utf-8")
    assert nonce not in raw and OWNER_TEXT in raw
    status, body = _dragon(s, "file_task", {"title": "check the exercise", "project": "scratch"}, nonce)
    assert status == 200 and body["created"] is True
    assert s.store.get(body["id"]).title == "check the exercise"
    status, noted = _dragon(s, "note", {"id": body["id"], "text": "the owner wants it today"}, nonce)
    assert status == 200 and noted == {"id": body["id"], "noted": True}
    assert "[dragon " in s.store.get(body["id"]).body and "the owner wants it today" in s.store.get(body["id"]).body
    assert any(line.endswith("note by dragon") for line in s.store.ledger_for(body["id"], 5))
    # a laptop host's poll never gets it
    lap = s.server.devices.add("lap1", "host", role="laptop")
    assert all("nonce" not in w for w in _work(s, lap))


def test_nonce_handed_out_on_the_first_poll_only(serve):
    """F-3: the delivery is handed out until the host acks it, its nonce only once: a second poller with the
    same token (a box session child) gets the message without the nonce; the first holder's nonce still works."""
    s = serve()
    nonce = _nonce(s, OWNER_TEXT)
    again = [w for w in _work(s) if w["sid"] == s.dragon and w["action"] == "session_deliver"]
    assert len(again) == 1 and again[0]["entry"]["text"] == OWNER_TEXT and "nonce" not in again[0]
    status, body = _dragon(s, "file_task", {"title": "first poller files", "project": "scratch"}, nonce)
    assert status == 200 and body["created"] is True


def test_store_write_refused_outside_owner_turn(serve):
    s = serve()
    refused = (403, {"error": "no open owner turn"})
    assert _dragon(s, "file_task", {"title": "t", "project": "scratch"}, "made-up") == refused
    nonce = _nonce(s, OWNER_TEXT)
    _done(s, turn="system")   # a system turn's done closes nothing
    assert _dragon(s, "note", {"id": "nope", "text": "x"}, nonce)[0] == 400   # in the window: the rule speaks
    _done(s)
    assert _dragon(s, "file_task", {"title": "t", "project": "scratch"}, nonce) == refused
    assert _dragon(s, "file_task", {"title": "t", "project": "scratch"}, "") == refused


def test_stale_nonce_refused(serve):
    s = serve()
    first = _nonce(s, "first message")
    _done(s)
    second = _nonce(s, "second message")
    assert first != second
    assert _dragon(s, "file_task", {"title": "a", "project": "scratch"}, first) == \
        (403, {"error": "no open owner turn"})
    assert _dragon(s, "file_task", {"title": "a", "project": "scratch"}, second)[0] == 200


def test_turn_without_done_never_blocks_the_next(serve):
    """An owner turn that never gets its done (a held turn dropped, a failed send): the next turn's call goes,
    and the older turn closes with it."""
    s = serve()
    lost = _nonce(s, "first message")
    nonce = _nonce(s, "second message")
    assert _dragon(s, "file_task", {"title": "b", "project": "scratch"}, nonce)[0] == 200
    assert _dragon(s, "file_task", {"title": "c", "project": "scratch"}, lost) ==         (403, {"error": "no open owner turn"})
    _done(s)
    assert _dragon(s, "file_task", {"title": "d", "project": "scratch"}, nonce)[0] == 403


def test_parked_state_closes_the_turns(serve):
    s = serve()
    nonce = _nonce(s, OWNER_TEXT)
    frame = {"type": "state", "state": "parked"}
    assert _call(s.server, "POST", f"/api/sessions/{s.dragon}/stream", {"frames": [frame]}, token=s.box)[0] == 200
    assert _dragon(s, "file_task", {"title": "t", "project": "scratch"}, nonce) ==         (403, {"error": "no open owner turn"})


def test_wrong_sid_or_role_refused(serve, login):
    s = serve()
    s.records.save(Session(sid="S-9", name="free", host="box", folder="/x", mode="auto", state="idle"))
    nonce = _nonce(s, OWNER_TEXT)
    refused = (403, {"error": "no open owner turn"})
    body = {"title": "t", "project": "scratch"}
    # another sid, even with Dragon's open nonce
    assert _call(s.server, "POST", "/api/dragon/file_task", {"sid": "S-9", **body}, token=s.box,
                 nonce=nonce) == refused
    assert _call(s.server, "POST", "/api/dragon/file_task", body, token=s.box, nonce=nonce) == refused
    # a host of another role
    lap_host = s.server.devices.add("lap2", "host", role="laptop")
    assert _dragon(s, "file_task", body, nonce, token=lap_host) == refused
    # other kinds never reach the route
    laptop = s.server.devices.add("lap1", "laptop")
    assert _dragon(s, "file_task", body, nonce, token=laptop)[0] == 403
    assert _call(s.server, "POST", "/api/dragon/file_task", {"sid": s.dragon, **body}, cookie=s.cookie,
                 nonce=nonce)[0] == 403
    assert _call(s.server, "POST", "/api/dragon/send_to_session", {"sid": s.dragon}, token=s.box,
                 nonce=nonce)[0] == 404
    assert s.store.list_items(project="scratch") == []
    # and the right one goes
    assert _dragon(s, "file_task", body, nonce)[0] == 200


# -- answer_card ---------------------------------------------------------------------------------------------
def _ask(s, item_id="OPS-90", kind="ask", **kw):
    s.store.save(Item(id=item_id, kind=kind, state="needs-owner", title="Ship it?", project="scratch",
                      options=[Option("yes", "Yes, ship it", True), Option("no", "Not yet")], **kw))
    return s.store.get(item_id)


def test_answer_card_ref_only_from_owner_text(serve):
    s = serve()
    _ask(s)
    s.records.save(Session(sid="S-9", name="exercise", host="box", folder="/x", mode="ask", state="asks",
                           pending=Prompt(id="p1", kind="permission", created="2026-11-07T00:00:00Z",
                                          tool="Bash", input={"command": "mkdir sub"})))
    # Dragon read OPS-90 from a tool result; the owner never named it
    nonce = _nonce(s, "what is waiting on me?")
    status, body = _dragon(s, "answer_card", {"ref": "OPS-90", "option": "yes"}, nonce)
    assert status == 409 and body["error"] == "name the card"
    assert set(body["open"]) == {"OPS-90", "S-9"}
    assert s.store.get("OPS-90").state == "needs-owner"
    _done(s)
    # named, but not an open card
    nonce = _nonce(s, "answer OPS-91 yes")
    assert _dragon(s, "answer_card", {"ref": "OPS-91", "option": "yes"}, nonce)[1]["error"] == "name the card"
    _done(s)
    # named (another case): an unknown option lists the card's options
    nonce = _nonce(s, "answer ops-90 with yes")
    status, body = _dragon(s, "answer_card", {"ref": "ops-90", "option": "maybe"}, nonce)
    assert status == 400 and body == {"error": "unknown option", "options": ["yes", "no"]}
    status, body = _dragon(s, "answer_card", {"ref": "ops-90", "option": "Yes, ship it"}, nonce)
    assert status == 200 and body["option"] == "yes"
    assert s.store.get("OPS-90").state == "done"


def test_answer_card_never_lists_or_answers_mail_items(serve):
    """Hubs build Phase 7b: a mail item (untrusted mail text; a gmail question is read-only) is not an open card for
    Dragon: never in the 409 list, never answered, even when the owner names it."""
    s = serve()
    _ask(s)
    s.store.save(Item(id="G-140@df983492", kind="ask", state="needs-owner", title="Weekly deals", klass="other",
                      source="gmail-queue", options=[Option("archive", "Archive", True), Option("keep", "Keep")]))
    s.store.save(Item(id="MAIL-2026-12-01", kind="flag", state="needs-owner", title="Mail brief",
                      source="mail-brief", options=[Option("seen", "Seen", True)]))
    nonce = _nonce(s, "what is waiting on me?")
    status, body = _dragon(s, "answer_card", {"ref": "OPS-91", "option": "yes"}, nonce)
    assert status == 409 and body["open"] == ["OPS-90"]
    _done(s)
    nonce = _nonce(s, "answer G-140@df983492 archive")
    status, body = _dragon(s, "answer_card", {"ref": "G-140@df983492", "option": "archive"}, nonce)
    assert status == 409 and body["error"] == "name the card" and body["open"] == ["OPS-90"]
    assert s.store.get("G-140@df983492").state == "needs-owner"


def test_answer_card_ledger_via_dragon(serve):
    s = serve()
    _ask(s)
    s.records.save(Session(sid="S-9", name="exercise", host="box", folder="/x", mode="ask", state="asks",
                           pending=Prompt(id="p1", kind="permission", created="2026-11-07T00:00:00Z",
                                          tool="Bash", input={"command": "mkdir sub"})))
    nonce = _nonce(s, "yes to OPS-90, and allow exercise")
    assert _dragon(s, "answer_card", {"ref": "OPS-90", "option": "yes"}, nonce)[0] == 200
    item = s.store.get("OPS-90")
    assert item.state == "done" and item.answer["option_id"] == "yes"
    assert any("dragon: yes" in line for line in s.store.ledger_for("OPS-90", 5))
    # a session card, named by its name: the reply goes to its host, the note says who answered
    status, body = _dragon(s, "answer_card", {"ref": "exercise", "option": "allow"}, nonce)
    assert status == 200 and body["ref"] == "S-9" and body["option"] == "allow"
    replies = [w for w in s.runner.session_work("box") if w["sid"] == "S-9"]
    assert [(w["action"], w["entry"]["decision"]) for w in replies] == [("session_reply", "allow")]
    notes = [e["text"] for e in s.records.transcript("S-9") if e.get("kind") == "note"]
    assert "dragon: allow" in notes


def test_card_only_returns_needs_confirm(serve):
    s = serve()
    _ask(s, "OPS-7", kind="approval")
    pay = {"amount": 5}
    s.records.save(Session(sid="S-9", name="bills", host="box", folder="/x", mode="ask", state="asks",
                           pending=Prompt(id="p9", kind="permission", created="2026-11-07T00:00:00Z",
                                          tool="mcp__x__create_payment", input=pay)))
    nonce = _nonce(s, "yes to OPS-7 and allow S-9")   # Task 7 conversion (S-10): the option is said
    status, body = _dragon(s, "answer_card", {"ref": "OPS-7", "option": "yes"}, nonce)
    assert status == 200 and body == {"status": "needs your confirm", "ref": "OPS-7", "option": "yes"}
    assert s.store.get("OPS-7").state == "needs-owner"   # never answered by the tool
    cards = [f for sid, f in s.frames if sid == s.dragon and f.get("type") == "card"]
    assert cards[-1]["item_id"] == "OPS-7" and cards[-1]["digest"] == payload_digest(cards[-1]["confirm_text"])
    assert cards[-1]["payload"].startswith("Yes, ship it")
    assert cards[-1]["confirm"] is True   # Task 8 (H4): serve's own confirm frame says so
    # the confirm sheet's digest is the desk's own: the owner's answer with it goes through
    cookie = s.cookie
    status, out = _call(s.server, "POST", "/api/items/OPS-7/answer",
                        {"option_id": "yes", "confirm": cards[-1]["digest"]}, cookie=cookie)
    assert status == 200 and s.store.get("OPS-7").state == "done"
    # a card-only session card: the same, with the session's confirm text
    status, body = _dragon(s, "answer_card", {"ref": "S-9", "option": "allow"}, nonce)
    assert status == 200 and body["status"] == "needs your confirm"
    assert s.records.get("S-9").pending is not None
    frame = [f for sid, f in s.frames if sid == s.dragon and f.get("type") == "card"][-1]
    assert frame["sid"] == "S-9" and frame["prompt"]["card_only"] is True and frame["confirm"] is True
    assert "mcp__x__create_payment" in frame["payload"]
    status, out = _call(s.server, "POST", "/api/sessions/S-9/reply",
                        {"prompt_id": "p9", "option": "allow", "confirm": frame["digest"]}, cookie=cookie)
    assert status == 200


# -- start_session -------------------------------------------------------------------------------------------
def test_start_session_default_ask_and_first_turn_is_owner(serve):
    s = serve()
    nonce = _nonce(s, "start a box session in demo called demo-run: list the files")
    status, body = _dragon(s, "start_session", {"host": "box", "folder": "demo", "name": "demo-run",
                                                "first_message": "list the files"}, nonce)
    assert status == 200 and body["mode"] == "ask"
    rec = s.records.get(body["sid"])
    assert (rec.name, rec.host, rec.mode, rec.pinned) == ("demo-run", "box", "ask", False)
    work = [w for w in s.runner.session_work("box") if w["sid"] == body["sid"]]
    assert [w["action"] for w in work] == ["session_start", "session_deliver"]
    send = work[1]["entry"]
    assert send["text"] == "list the files" and send["device"] == "dragon"
    assert send.get("role") is None   # an owner message, not a system turn's context
    assert rec.last_owner_turn
    # no nonce for another session's owner turn: only Dragon's open a window
    assert all("nonce" not in w for w in _work(s) if w["sid"] == body["sid"])
    # the model's own pick of a mode the owner never named runs in ask
    status, body = _dragon(s, "start_session", {"host": "box", "folder": "demo2", "name": "two", "mode": "bypass",
                                                "first_message": "go"}, nonce)
    assert status == 200 and body["mode"] == "ask" and s.records.get(body["sid"]).mode == "ask"
    assert _dragon(s, "start_session", {"host": "box", "folder": "demo3", "name": "four"}, nonce)[0] == 400
    _done(s)


def test_start_session_keeps_the_mode_the_owner_named(serve):
    s = serve()
    # Task 7 conversion (S-5, S-11): the laptop start names its folder verbatim and the mode as a phrase
    nonce = _nonce(s, "start demo2 on the box in auto, then one in C:/x on the laptop in bypass mode")
    status, body = _dragon(s, "start_session", {"host": "box", "folder": "demo2", "name": "two", "mode": "auto",
                                                "first_message": "go"}, nonce)
    assert status == 200 and body["mode"] == "auto" and s.records.get(body["sid"]).mode == "auto"
    # named, but bypass is box only
    assert _dragon(s, "start_session", {"host": "laptop", "folder": "C:/x", "name": "three", "mode": "bypass",
                                        "first_message": "go"}, nonce) == (400, {"error": "bypass is box only"})


def test_open_and_attach_call_the_runner(serve):
    # Task 11 conversion (B-16): was test_open_and_attach_wait_for_task_11 (both answered 501 "lands with Make it a
    # task (Task 11)"); now they reach the runner's session_open_on_item / session_attach, gated as before.
    s = serve()
    nonce = _nonce(s, "open a session on X-1")
    assert _dragon(s, "open_session_on_item", {"id": "X-1"}, nonce)[0] == 404   # no such item
    s.records.save(Session(sid="S-9", name="free", host="box", folder="/x", mode="bypass", state="idle"))
    status, body = _dragon(s, "attach_session", {"target": "S-9"}, nonce)
    assert status == 200 and body["sid"] == "S-9" and body["state"] == "in-progress"
    item = s.store.get(body["item_id"])
    assert item.extra == {"session": "S-9", "lane_mode": "ask"} and s.records.get("S-9").item_id == item.id
    _done(s)
    nonce = _nonce(s, f"open a session on {item.id}")
    # The item now has a lane that points at S-9: opening a session on it is S-9's thread.
    status, body = _dragon(s, "open_session_on_item", {"id": item.id}, nonce)
    assert (status, body) == (200, {"sid": "S-9", "started": False})
    assert _dragon(s, "attach_session", {"target": s.dragon}, nonce)[0] == 409
    assert _dragon(s, "attach_session", {"target": "S-9"}, "wrong")[0] == 403   # the gate holds


def test_box_client_refusal_carries_the_body(serve):
    s = serve()
    client = BoxClient(s.base, s.box, lease=LEASE)
    with pytest.raises(BoxRefused) as e:
        client.dragon("file_task", {"sid": s.dragon, "title": "t", "project": "scratch"}, "nope")
    assert e.value.status == 403 and e.value.body == {"error": "no open owner turn"}


# -- v0.13.1 Task 6 (harden H3, D2, S-3): Dragon's own token, routing, the poll lease, the ledger ------------
OTHER = "lease-of-a-bash-child-x"
LEASE_403 = (403, {"error": "lease"})


def _free_box_session(s, sid="S-9"):
    s.records.save(Session(sid=sid, name="free", host="box", folder="/x", mode="auto", state="idle"))
    return sid


def _host_writes(s, sid, token, lease=LEASE):
    """The four host write routes on ``sid`` with ``token``: their statuses and bodies."""
    rec = {"sid": sid, "name": "x", "host": "box", "folder": "/x", "mode": "auto", "state": "idle"}
    return [_call(s.server, "PUT", f"/api/sessions/{sid}", rec, token=token, lease=lease),
            _call(s.server, "POST", f"/api/sessions/{sid}/transcript",
                  {"entries": [{"kind": "note", "text": "x"}]}, token=token, lease=lease),
            _call(s.server, "POST", f"/api/sessions/{sid}/stream",
                  {"frames": [{"type": "state", "state": "idle"}]}, token=token, lease=lease),
            _call(s.server, "POST", f"/api/sessions/{sid}/proposals",
                  {"notes": [{"ref": "OPS-1", "text": "a note"}]}, token=token, lease=lease)]


def test_plain_box_token_never_gets_dragon_work(serve):
    """Dragon has a waiting send: the sessions uid's poll never carries it (nor its nonce); a free box session's
    work goes to that poll and never to the Dragon host's."""
    s = serve()
    free = _free_box_session(s)
    assert _say(s, OWNER_TEXT)[0] == 200
    assert _say(s, "hello free", sid=free)[0] == 200
    plain = _work(s, s.plain)
    assert [w["sid"] for w in plain] == [free] and all("nonce" not in w for w in plain)
    drg = _work(s)
    assert [w["sid"] for w in drg] == [s.dragon] and drg[0]["entry"]["text"] == OWNER_TEXT and drg[0]["nonce"]


def test_plain_box_token_403_on_dragon_records(serve):
    """PUT, transcript, stream and proposals on Dragon's sid with the sessions uid's token: 403; its read too.
    Nothing reaches Dragon's record or thread."""
    s = serve()
    before = s.records.get(s.dragon)
    for status, body in _host_writes(s, s.dragon, s.plain, lease=None):
        assert (status, body) == (403, {"error": "Dragon runs on its own host"})
    assert _call(s.server, "GET", f"/api/sessions/{s.dragon}", token=s.plain)[0] == 403
    assert s.records.get(s.dragon) == before
    assert not any(e.get("text") == "x" for e in s.records.transcript(s.dragon))
    assert not [f for sid, f in s.frames if sid == s.dragon]


def test_sessions_list_hides_dragon_last_line_from_plain_box_token(serve):
    """Fix r1: ``GET /api/sessions`` with the sessions uid's token keeps Dragon's row but not its ``last_line`` (a
    window into Dragon's thread); the owner's phone and the Dragon token see it."""
    s = serve()
    s.records.append(s.dragon, {"kind": "text", "text": "the owner's private plan"})
    plain = _call(s.server, "GET", "/api/sessions", token=s.plain)
    assert plain[0] == 200 and plain[1]["pinned"]["sid"] == s.dragon and plain[1]["pinned"]["last_line"] is None
    assert "private plan" not in json.dumps(plain[1])
    for kw in ({"cookie": s.cookie}, {"token": s.box}):
        status, body = _call(s.server, "GET", "/api/sessions", **kw)
        assert status == 200 and "private plan" in (body["pinned"]["last_line"] or ""), kw


def test_dragon_token_403_on_other_sids(serve):
    """The Dragon host's token writes only Dragon's session (403 on another box session's); it reads any (its
    dragon_read tools)."""
    s = serve()
    free = _free_box_session(s)
    for status, body in _host_writes(s, free, s.box):
        assert (status, body) == (403, {"error": "the Dragon host runs only Dragon"})
    status, body = _call(s.server, "GET", f"/api/sessions/{free}", token=s.box)
    assert status == 200 and body["session"]["sid"] == free
    # its own writes go (with the lease)
    assert [st for st, _ in _host_writes(s, s.dragon, s.box)] == [200, 200, 200, 200]


def test_dragon_token_with_lease_keeps_its_own_routes(serve):
    """Hook v3 R-S5: with the holder's lease the Dragon token keeps its poll, Dragon's sid routes (read and write),
    its read tools' routes and ``/api/dragon/*``; without it every call is 403 ``lease``; and off those routes
    (a lane record, a lane transcript, a handoff) it is 403 even with the lease. R-S4: its own thread reads."""
    s = serve()
    s.store.save(Item(id="OPS-1", kind="task", state="open", title="t", project="scratch"))
    s.records.append(s.dragon, {"kind": "text", "text": "the owner's private plan"})
    nonce = _nonce(s, OWNER_TEXT)
    status, body = _call(s.server, "GET", f"/api/sessions/{s.dragon}", token=s.box)
    assert status == 200 and body["session"]["sid"] == s.dragon
    status, body = _call(s.server, "GET", "/api/sessions", token=s.box)
    assert status == 200 and "private plan" in (body["pinned"]["last_line"] or "")
    for path in ("/api/items", "/api/items/OPS-1", "/api/projects", "/api/brief", "/api/items/OPS-1/ledger"):
        assert _call(s.server, "GET", path, token=s.box)[0] == 200, path
    assert _dragon(s, "file_task", {"title": "t", "project": "scratch"}, nonce)[0] == 200
    assert [st for st, _ in _host_writes(s, s.dragon, s.box)] == [200, 200, 200, 200]
    # without the lease (a Bash child that read the token): every call refused, reads included
    for path in (f"/api/sessions/{s.dragon}", "/api/sessions", "/api/items", "/api/items/OPS-1", "/api/brief"):
        assert _call(s.server, "GET", path, token=s.box, lease=None) == LEASE_403, path
        assert _call(s.server, "GET", path, token=s.box, lease=OTHER) == LEASE_403, path
    # off Dragon's routes: 403 with the lease too
    lane = {"item_id": "OPS-1", "host": "box", "cwd": "/w", "state": "idle"}
    assert _call(s.server, "PUT", "/api/lanes/OPS-1", lane, token=s.box)[0] == 403
    assert _call(s.server, "POST", "/api/lanes/OPS-1/transcript", {"entries": [{"kind": "text", "text": "x"}]},
                 token=s.box)[0] == 403
    assert _call(s.server, "POST", "/api/items/OPS-1/handoff", {"note": {"next": "go"}}, token=s.box)[0] == 403
    assert s.runner.lanes.get("OPS-1") is None


def test_dragon_routes_need_dragon_flag(serve):
    """``/api/dragon/*`` with the sessions uid's box token: 403, even with the open turn's nonce."""
    s = serve()
    nonce = _nonce(s, OWNER_TEXT)
    body = {"title": "t", "project": "scratch"}
    assert _dragon(s, "file_task", body, nonce, token=s.plain) == (403, {"error": "no open owner turn"})
    assert s.store.list_items(project="scratch") == []
    assert _dragon(s, "file_task", body, nonce)[0] == 200


def test_nonce_only_to_lease_holder(serve):
    """A second Dragon-token poller with another lease (a Bash child of Dragon that read the token) is refused:
    no work, no nonce; the holder's poll carries the nonce."""
    s = serve()
    assert _say(s, OWNER_TEXT)[0] == 200
    assert _call(s.server, "GET", "/api/host/work?sessions=1", token=s.box, lease=OTHER) == LEASE_403
    assert _call(s.server, "GET", "/api/host/work?sessions=1", token=s.box, lease=None) == LEASE_403
    [w] = _work(s)
    assert w["sid"] == s.dragon and w["nonce"]


def test_ack_and_store_call_need_lease(serve):
    """A ``delivered`` ack and a store call without the holder's lease: 403 ``lease`` and a ledger line each; the
    holder's ack retires the work and its call goes."""
    s = serve()
    nonce = _nonce(s, OWNER_TEXT)
    [w] = [w for w in _work(s) if w["sid"] == s.dragon]
    ref = w["entry"]["id"]
    ack = {"entries": [{"kind": "delivered", "ref": ref}]}
    assert _call(s.server, "POST", f"/api/sessions/{s.dragon}/transcript", ack, token=s.box, lease=OTHER) == \
        LEASE_403
    body = {"title": "a lease-less call", "project": "scratch"}
    assert _call(s.server, "POST", "/api/dragon/file_task", {"sid": s.dragon, **body}, token=s.box, nonce=nonce,
                 lease=OTHER) == LEASE_403
    lines = s.store.ledger_for("dragon", 10)
    assert any(line.endswith(f"dragon: ack {ref} (lease)") for line in lines)
    assert any(line.endswith("dragon: file_task a lease-less call (403 lease)") for line in lines)
    assert s.store.list_items(project="scratch") == []
    assert [w["sid"] for w in _work(s)] == [s.dragon]   # not retired by the refused ack
    assert _call(s.server, "POST", f"/api/sessions/{s.dragon}/transcript", ack, token=s.box)[0] == 200
    assert _work(s) == []
    assert _dragon(s, "file_task", body, nonce)[0] == 200


class _Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def test_lease_moves_after_silence(serve):
    """Review focus 2: the Dragon host restarts (a new lease id) while serve runs. The old holder is silent; the
    new process is refused until 90 s of that silence, then holds the lease and gets the nonce; the old lease is
    refused from then on (work, ack, store calls)."""
    s = serve()
    clock = _Clock()
    s.server.dragon_lease.clock = clock
    assert _work(s) == []                    # the old process's last poll, at t=1000
    new = "lease-of-the-new-process"
    clock.t += 89
    assert _call(s.server, "GET", "/api/host/work?sessions=1", token=s.box, lease=new) == LEASE_403
    clock.t += 1                             # 90 s of silence
    assert _call(s.server, "GET", "/api/host/work?sessions=1", token=s.box, lease=new) == (200, {"work": []})
    assert _say(s, OWNER_TEXT)[0] == 200
    status, body = _call(s.server, "GET", "/api/host/work?sessions=1", token=s.box, lease=new)
    assert status == 200 and body["work"][0]["nonce"]
    nonce = body["work"][0]["nonce"]
    assert _call(s.server, "GET", "/api/host/work?sessions=1", token=s.box) == LEASE_403   # the old one
    assert _dragon(s, "file_task", {"title": "t", "project": "scratch"}, nonce) == LEASE_403
    assert _call(s.server, "POST", "/api/dragon/file_task", {"sid": s.dragon, "title": "t", "project": "scratch"},
                 token=s.box, nonce=nonce, lease=new)[0] == 200
    # the holder keeps it while it polls (no silence): a third lease stays out
    clock.t += 60
    assert _call(s.server, "GET", "/api/host/work?sessions=1", token=s.box, lease=new)[0] == 200
    clock.t += 60
    assert _call(s.server, "GET", "/api/host/work?sessions=1", token=s.box, lease=OTHER) == LEASE_403


def test_status_shows_dragon_offline_when_its_host_is_silent(serve):
    """Final review I-3: ``/api/status`` carries the Dragon host's last poll; past the lease's silence window it
    says offline (the phone's Dragon strip shows it), and the next poll brings it back."""
    s = serve()
    clock = _Clock()
    s.server.dragon_lease.clock = clock
    assert _work(s) == []                    # the Dragon host polls at t=1000
    clock.t += 30
    status, body = _call(s.server, "GET", "/api/status", cookie=s.cookie)
    assert status == 200 and body["dragon"] == {"polled_s": 30, "offline": False, "silence_s": 90}
    clock.t += 60                            # 90 s with no poll: the unit is down, or it lost its lease
    assert _call(s.server, "GET", "/api/status", cookie=s.cookie)[1]["dragon"]["offline"] is True
    # the sessions uid's box token polling does not count as Dragon's host
    assert _call(s.server, "GET", "/api/host/work?sessions=1", token=s.plain)[0] == 200
    assert _call(s.server, "GET", "/api/status", cookie=s.cookie)[1]["dragon"]["offline"] is True
    assert _work(s) == []
    assert _call(s.server, "GET", "/api/status", cookie=s.cookie)[1]["dragon"] == \
        {"polled_s": 0, "offline": False, "silence_s": 90}


def _restart(s, **kw):
    """What a serve restart does to the lease and the turns (memory): a new ``DragonLease.load`` of the persisted
    lease file and fresh turns; ``kw`` goes to ``load`` (a test clock)."""
    from dragonos.lanes.dragon import LEASE_FILE, DragonLease, DragonTurns
    handler = s.server.RequestHandlerClass
    lease = DragonLease.load(s.store.root / "sessions" / LEASE_FILE, **kw)
    handler.dragon_lease, handler.dragon_turns = lease, DragonTurns()
    s.server.dragon_lease, s.server.dragon_turns = lease, handler.dragon_turns
    return lease


def _holder_turn(s, lease, text):
    """An owner message, the holder's poll (its nonce), a Dragon call past the gate and the ack."""
    assert _say(s, text)[0] == 200
    status, body = _call(s.server, "GET", "/api/host/work?sessions=1", token=s.box, lease=lease)
    [w] = [w for w in body["work"] if w["entry"]["text"] == text]
    assert status == 200 and w["nonce"]
    assert _call(s.server, "POST", "/api/dragon/note", {"sid": s.dragon, "id": "nope", "text": "x"},
                 token=s.box, nonce=w["nonce"], lease=lease)[0] == 400   # past the gate: the rule speaks
    ack = {"entries": [{"kind": "delivered", "ref": e["entry"]["id"]} for e in body["work"]]}
    assert _call(s.server, "POST", f"/api/sessions/{s.dragon}/transcript", ack, token=s.box, lease=lease)[0] == 200


def test_lease_survives_serve_restart_for_its_holder(serve):
    """Hook v3 H-R5 (converts ``test_lease_kept_across_serve_restart_by_first_poller``): serve persists the
    holder (``<store>/sessions/dragon-lease.json`` = ``{lease, last_poll}``). Serve restarts while the Dragon host
    runs: a Bash child polling first with a new id is refused, the real host (its lease kept in memory) holds it
    at once, its work carries the nonce and its call goes. Both restarted with the old holder silent 90 + 25 s
    before (wall clock): the new host's first poll takes it. No file: the first poller holds it (0.13.1)."""
    from dragonos.lanes.dragon import LEASE_FILE
    s = serve()
    path = s.store.root / "sessions" / LEASE_FILE
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["lease"] == LEASE and isinstance(data["last_poll"], float)
    assert abs(data["last_poll"] - time.time()) < 60
    _restart(s)
    assert _call(s.server, "GET", "/api/host/work?sessions=1", token=s.box, lease=OTHER) == LEASE_403
    assert _call(s.server, "GET", "/api/host/work?sessions=1", token=s.box)[0] == 200
    _holder_turn(s, LEASE, "owner message after the restart")
    # both restarted: the persisted holder was silent 90 + 25 s before this restart (wall clock; last_poll lags the
    # last poll by up to LEASE_PERSIST_S, Task 15 final wave)
    new = "lease-of-a-restarted-host"
    last = json.loads(path.read_text(encoding="utf-8"))["last_poll"]
    _restart(s, wall=lambda: last + 116)
    assert _call(s.server, "GET", "/api/host/work?sessions=1", token=s.box, lease=new)[0] == 200
    assert json.loads(path.read_text(encoding="utf-8"))["lease"] == new   # a holder change is written at once
    assert _call(s.server, "GET", "/api/host/work?sessions=1", token=s.box, lease=OTHER) == LEASE_403
    assert _call(s.server, "GET", "/api/host/work?sessions=1", token=s.box) == LEASE_403   # the old one
    _holder_turn(s, new, "owner message for the restarted host")
    # no file (0.13.1 behaviour): the first poller holds it at once
    path.unlink()
    _restart(s)
    assert _call(s.server, "GET", "/api/host/work?sessions=1", token=s.box, lease=OTHER)[0] == 200
    assert _call(s.server, "GET", "/api/host/work?sessions=1", token=s.box, lease=new) == LEASE_403


def test_new_lease_refused_while_holder_recent(serve):
    """H-R5: after a restart with a recent holder (silent less than 90 s before it, wall clock), a new id is
    refused until the holder stays silent 90 s after the restart (counted from the restart, not from its last
    poll); then it takes the lease. The holder's polls rewrite ``last_poll`` at most once per 25 s. An unreadable
    file is ignored (the first poller holds it)."""
    from dragonos.lanes.dragon import LEASE_FILE
    s = serve()
    path = s.store.root / "sessions" / LEASE_FILE
    last = json.loads(path.read_text(encoding="utf-8"))["last_poll"]
    clock = _Clock()
    _restart(s, clock=clock, wall=lambda: last + 89)   # silent 89 s before the restart: recent
    new = "lease-of-a-bash-child-y"
    assert _call(s.server, "GET", "/api/host/work?sessions=1", token=s.box, lease=new) == LEASE_403
    clock.t += 89.9
    assert _call(s.server, "GET", "/api/host/work?sessions=1", token=s.box, lease=new) == LEASE_403
    assert _call(s.server, "GET", "/api/status", cookie=s.cookie)[1]["dragon"]["offline"] is False
    clock.t += 0.1                                     # silent 90 s after the restart
    assert _call(s.server, "GET", "/api/status", cookie=s.cookie)[1]["dragon"]["offline"] is True
    assert _call(s.server, "GET", "/api/host/work?sessions=1", token=s.box, lease=new)[0] == 200
    assert _call(s.server, "GET", "/api/host/work?sessions=1", token=s.box) == LEASE_403
    assert json.loads(path.read_text(encoding="utf-8"))["lease"] == new
    # the holder's polls: last_poll written at most once per 25 s (wall clock)
    t0 = float(int(time.time()) + 1000)
    wall = [t0]
    lease = _restart(s, wall=lambda: wall[0])          # the persisted holder (new) is stale on this clock
    assert _call(s.server, "GET", "/api/host/work?sessions=1", token=s.box, lease=new)[0] == 200
    assert json.loads(path.read_text(encoding="utf-8")) == {"lease": new, "last_poll": t0}
    wall[0] = t0 + 24.5
    assert _call(s.server, "GET", "/api/host/work?sessions=1", token=s.box, lease=new)[0] == 200
    assert json.loads(path.read_text(encoding="utf-8"))["last_poll"] == t0
    wall[0] = t0 + 25
    assert _call(s.server, "GET", "/api/host/work?sessions=1", token=s.box, lease=new)[0] == 200
    assert json.loads(path.read_text(encoding="utf-8"))["last_poll"] == t0 + 25
    assert lease.check(new)
    # an unreadable file: ignored, the first poller holds it
    path.write_text("{not json", encoding="utf-8")
    _restart(s)
    assert _call(s.server, "GET", "/api/host/work?sessions=1", token=s.box, lease=OTHER)[0] == 200


def test_slow_dragon_start_keeps_the_lease(serve):
    """M-4: the holder's poll that hands it Dragon's work may start Dragon; its poll thread then blocks on the
    connect call (``CONNECT_CALL_TIMEOUT`` 90) and the Claude home pull (``start_wait_s`` 10), then the 25 s
    poll. That silence no longer opens the window: another Dragon-uid poller stays out across the start, the
    holder keeps the lease; once the start is over (the holder's next poll), silence counts from the last poll."""
    from dragonos.lanes.sessions import CONNECT_CALL_TIMEOUT
    s = serve()
    clock = _Clock()
    s.server.dragon_lease.clock = clock
    assert s.server.dragon_lease.start_hold == CONNECT_CALL_TIMEOUT + 10
    assert _say(s, OWNER_TEXT)[0] == 200
    work = _work(s)                                  # handed at t=1000: the Dragon start begins
    assert [w["entry"]["text"] for w in work if w["sid"] == s.dragon] == [OWNER_TEXT]
    clock.t += CONNECT_CALL_TIMEOUT + 10 + 25        # the slowest start, then the next poll
    assert _call(s.server, "GET", "/api/host/work?sessions=1", token=s.box, lease=OTHER) == LEASE_403
    assert _call(s.server, "GET", "/api/status", cookie=s.cookie)[1]["dragon"]["offline"] is False
    ack = {"entries": [{"kind": "delivered", "ref": w["entry"]["id"]} for w in work]}
    assert _call(s.server, "POST", f"/api/sessions/{s.dragon}/transcript", ack, token=s.box)[0] == 200
    assert _work(s) == []                            # the holder polls again: the start is over
    clock.t += 89.9
    assert _call(s.server, "GET", "/api/host/work?sessions=1", token=s.box, lease=OTHER) == LEASE_403
    clock.t += 0.1                                   # 90 s from its last poll, no start: the window opens
    assert _call(s.server, "GET", "/api/host/work?sessions=1", token=s.box, lease=OTHER)[0] == 200


def test_every_dragon_call_ledgered(serve):
    """One ledger line per ``/api/dragon/*`` call from the Dragon host's token, refused or not: ``dragon: <tool>
    <ref or title, 80> (<status>)``. Final review M-3 conversion: another caller's call is refused unledgered."""
    s = serve()
    nonce = _nonce(s, OWNER_TEXT)
    long_title = "check the exercise " + "x" * 120
    status, body = _dragon(s, "file_task", {"title": long_title, "project": "scratch"}, nonce)
    assert status == 200
    assert _dragon(s, "note", {"id": body["id"], "text": "today"}, nonce)[0] == 200
    assert _dragon(s, "answer_card", {"ref": "OPS-1", "option": "allow"}, nonce)[0] == 409
    assert _dragon(s, "file_task", {"title": "t", "project": "scratch"}, "not-the-nonce")[0] == 403
    assert _dragon(s, "file_task", {"title": "p", "project": "scratch"}, nonce, token=s.plain)[0] == 403
    lines = [line.split(" · by: dragonos · ", 1)[-1] for line in s.store.ledger_for("dragon", 10)]
    assert lines == [
        f"dragon: file_task {long_title[:80]} (ok)",
        f"dragon: note {body['id']} (ok)",
        "dragon: answer_card OPS-1 allow (409 name the card)",
        "dragon: file_task t (403 no open owner turn)"]
    assert nonce not in "\n".join(s.store.ledger_for("dragon", 10))


def test_dragon_call_from_other_callers_refused_before_the_ledger(serve, caplog):
    """Final review M-3: the caller is checked before anything is ledgered. The sessions uid's box token, a laptop
    host token get 403 ``no open owner turn`` and write no ``dragon:`` line (only a log line), however many calls
    and whatever text they carry; the phone's cookie is refused by the route access table first."""
    s = serve()
    nonce = _nonce(s, OWNER_TEXT)
    laptop = s.server.devices.add("laptop1", "host", role="laptop")
    before = list(s.store.ledger_for("dragon", 50))
    body = {"sid": s.dragon, "title": "dragon: file_task forged (ok)", "project": "scratch"}
    with caplog.at_level("INFO", logger="dragonos.desk"):
        for _ in range(3):
            for kw in ({"token": s.plain}, {"token": laptop}):
                assert _call(s.server, "POST", "/api/dragon/file_task", body, nonce=nonce, **kw) == \
                    (403, {"error": "no open owner turn"}), kw
            assert _call(s.server, "POST", "/api/dragon/file_task", body, nonce=nonce, cookie=s.cookie)[0] == 403
    assert list(s.store.ledger_for("dragon", 50)) == before
    assert s.store.list_items(project="scratch") == []
    assert any("is not the Dragon host" in r.getMessage() for r in caplog.records)


def test_dragon_adoption_clears_claude_session_id(serve):
    """H-R6: the Dragon host's first read of Dragon's record (its adoption) clears ``claude_session_id`` once (a
    new conversation; memory carries over); later reads leave the new one alone. The sessions uid's token never
    reads it."""
    s = serve()
    rec = s.records.get(s.dragon)
    rec.claude_session_id, rec.state = "c-old", "parked"
    s.records.save(rec)
    # a phone read never adopts
    assert _call(s.server, "GET", f"/api/sessions/{s.dragon}", cookie=s.cookie)[1]["session"][
        "claude_session_id"] == "c-old"
    status, body = _call(s.server, "GET", f"/api/sessions/{s.dragon}?limit=1", token=s.box)
    assert status == 200 and body["session"]["claude_session_id"] is None and body["session"]["state"] == "idle"
    assert s.records.get(s.dragon).claude_session_id is None
    assert any("new conversation" in (e.get("text") or "") for e in s.records.transcript(s.dragon))
    rec = s.records.get(s.dragon)
    rec.claude_session_id = "c-new"   # the Dragon host's first turn under its uid
    s.records.save(rec)
    status, body = _call(s.server, "GET", f"/api/sessions/{s.dragon}?limit=1", token=s.box)
    assert body["session"]["claude_session_id"] == "c-new"
    assert sum("new conversation" in (e.get("text") or "") for e in s.records.transcript(s.dragon)) == 1


# -- v0.13.1 Task 7 (harden H3 owner text rules: S-5, S-10, S-11; H-R10, H-R11) ----------------------------
def _perm(sid, name, host="box"):
    return Session(sid=sid, name=name, host=host, folder="/x", mode="ask", state="asks",
                   pending=Prompt(id=f"p-{sid}", kind="permission", created="2026-11-07T00:00:00Z",
                                  tool="Bash", input={"command": "mkdir sub"}))


def _replied(s, sid):
    return [w["entry"]["decision"] for w in s.runner.session_work("box")
            if w["sid"] == sid and w["action"] == "session_reply"]


def test_answer_card_needs_option_word(serve):
    """S-10: the card's ref AND the option (its id or label) must be in the owner's text, the option not negated;
    otherwise 409 ``say the option`` and nothing is answered."""
    s = serve()
    _ask(s)
    for sid in ("S-7", "S-8"):
        s.records.save(_perm(sid, f"work-{sid}"))
    s.records.save(Session(sid="S-6", name="colours", host="box", folder="/x", mode="ask", state="asks",
                           pending=Prompt(id="p-q", kind="question", created="2026-11-07T00:00:00Z",
                                          questions=[{"question": "Which colour?",
                                                      "options": [{"label": "Red"}, {"label": "Blue"}]}])))
    refused = [("what does S-7 want?", "S-7", "allow"), ("S-7 go ahead", "S-7", "allow"),
               # fix r1: the ref first (a negated ref is "name the card": test_answer_card_ref_negated_refused)
               ("S-7: don't allow it", "S-7", "allow"), ("S-7, do not allow", "S-7", "allow"),
               ("S-7, never allow", "S-7", "allow"), ("OPS-90 please", "OPS-90", "yes"),
               ("S-6, the second one", "S-6", "Blue")]
    for text, ref, option in refused:
        nonce = _nonce(s, text)
        status, body = _dragon(s, "answer_card", {"ref": ref, "option": option}, nonce)
        assert status == 409 and body["error"] == "say the option", (text, body)
        _done(s)
    assert _replied(s, "S-7") == [] and s.store.get("OPS-90").state == "needs-owner"
    assert s.records.get("S-6").pending is not None
    # Task 13 conversion (R-S3): the option next to the ref ("yes, allow it, S-8" is refused by the one grammar)
    for text, ref, option in [("allow S-7 please", "S-7", "allow"), ("yes, allow S-8", "S-8", "allow")]:
        nonce = _nonce(s, text)
        status, body = _dragon(s, "answer_card", {"ref": ref, "option": option}, nonce)
        assert status == 200 and body["option"] == "allow", (text, body)
        _done(s)
    assert _replied(s, "S-7") == ["allow"] and _replied(s, "S-8") == ["allow"]
    nonce = _nonce(s, "S-6: blue")   # a question's label, any case
    assert _dragon(s, "answer_card", {"ref": "S-6", "option": "Blue"}, nonce)[0] == 200
    _done(s)
    nonce = _nonce(s, "OPS-90: yes, ship it")   # the label said; the option passed as its id
    status, body = _dragon(s, "answer_card", {"ref": "OPS-90", "option": "yes"}, nonce)
    assert status == 200 and s.store.get("OPS-90").state == "done"


def test_answer_card_ref_negated_refused(serve):
    """Fix r1 (S-10): the ref must be said too, not negated: "allow S-7, not S-8" never lets Dragon allow S-8."""
    s = serve()
    for sid in ("S-7", "S-8"):
        s.records.save(_perm(sid, f"work-{sid}"))
    nonce = _nonce(s, "allow S-7, not S-8")
    status, body = _dragon(s, "answer_card", {"ref": "S-8", "option": "allow"}, nonce)
    assert status == 409 and body["error"] == "name the card"
    assert _dragon(s, "answer_card", {"ref": "S-7", "option": "allow"}, nonce)[0] == 200
    _done(s)
    nonce = _nonce(s, "don't allow S-8")
    assert _dragon(s, "answer_card", {"ref": "S-8", "option": "allow"}, nonce)[0] == 409
    _done(s)
    assert _replied(s, "S-7") == ["allow"] and _replied(s, "S-8") == []


def test_answer_card_label_with_comma_or_and(serve):
    """Task 13 fix r1 (R-S3): a label holding a comma or "and" is one phrase; a question card answers by it."""
    s = serve()
    s.records.save(Session(sid="S-6", name="colours", host="box", folder="/x", mode="ask", state="asks",
                           pending=Prompt(id="p-q", kind="question", created="2026-11-07T00:00:00Z",
                                          questions=[{"question": "Which look?",
                                                      "options": [{"label": "Black and white"},
                                                                  {"label": "Blue, bold"}]}])))
    nonce = _nonce(s, "S-6: Black and white, not Blue, bold")
    assert _dragon(s, "answer_card", {"ref": "S-6", "option": "Black and white"}, nonce)[1]["error"] == \
        "say the option"   # the other label said in the same message
    _done(s)
    nonce = _nonce(s, "S-6: Blue, bold")
    status, body = _dragon(s, "answer_card", {"ref": "S-6", "option": "Blue, bold"}, nonce)
    assert status == 200 and body["ref"] == "S-6", body


def test_answer_card_short_or_common_name_not_a_ref(serve):
    """H-R10: a session name counts as the card's ref only when it has at least 5 characters and is not a common
    word (``COMMON_WORDS`` plus the open cards' option ids and labels); sids and item ids always count."""
    s = serve()
    s.store.save(Item(id="OPS-91", kind="ask", state="needs-owner", title="Go?", project="scratch",
                      options=[Option("approve", "Approve it", True), Option("hold", "Hold")]))
    s.records.save(_perm("S-21", "ok"))
    s.records.save(_perm("S-22", "make"))
    s.records.save(_perm("S-23", "approve"))
    s.records.save(_perm("S-24", "ops-sync"))
    s.records.save(_perm("S-25", "later-on"))
    s.records.save(_perm("S-26", "build"))   # exactly NAME_REF_MIN (5) characters: it counts (spec H-R10)
    for text, ref in [("ok, allow it", "ok"), ("allow make", "make"), ("allow approve", "approve")]:
        nonce = _nonce(s, text)
        status, body = _dragon(s, "answer_card", {"ref": ref, "option": "allow"}, nonce)
        assert status == 409 and body["error"] == "name the card", (text, body)
        _done(s)
    assert _replied(s, "S-21") == _replied(s, "S-22") == _replied(s, "S-23") == []
    nonce = _nonce(s, "allow ops-sync")
    status, body = _dragon(s, "answer_card", {"ref": "ops-sync", "option": "allow"}, nonce)
    assert status == 200 and body["ref"] == "S-24"
    _done(s)
    # the owner named the session; Dragon passed its sid
    nonce = _nonce(s, "allow later-on")
    assert _dragon(s, "answer_card", {"ref": "S-25", "option": "allow"}, nonce)[1]["ref"] == "S-25"
    _done(s)
    nonce = _nonce(s, "allow build")
    assert _dragon(s, "answer_card", {"ref": "build", "option": "allow"}, nonce)[1]["ref"] == "S-26"
    _done(s)
    # sids always count, short names or not
    nonce = _nonce(s, "allow S-21 and allow S-22")   # Task 13 conversion (R-S3): "allow S-21 and S-22" is refused
    assert _dragon(s, "answer_card", {"ref": "S-21", "option": "allow"}, nonce)[0] == 200
    assert _dragon(s, "answer_card", {"ref": "ok", "option": "allow"}, nonce)[1]["error"] == "name the card"
    assert _dragon(s, "answer_card", {"ref": "S-22", "option": "allow"}, nonce)[0] == 200
    assert _replied(s, "S-21") == ["allow"] and _replied(s, "S-22") == ["allow"]


def test_start_laptop_needs_laptop_and_named_folder(serve):
    """S-5: a laptop start needs the owner's ``laptop`` (not negated) and a folder the owner named: a store project's slug
    (serve sends that project's laptop path) or a folder written verbatim. 403 with the reason otherwise."""
    s = serve()
    s.store.save_project(Project(slug="garden-ops", path="/srv/garden-ops", name="garden-ops", host="laptop",
                                 paths={"laptop": "C:/r/garden-ops", "box": "/srv/garden-ops"}))
    s.store.save_project(Project(slug="boxonly", path="/srv/boxonly", name="boxonly", paths={"box": "/srv/b"}))

    def start(text, folder, **kw):
        nonce = _nonce(s, text)
        out = _dragon(s, "start_session", {"host": "laptop", "folder": folder, "name": "w", "first_message": "go",
                                           **kw}, nonce)
        _done(s)
        return out

    status, body = start("start a session on garden-ops", "garden-ops")
    assert status == 403 and "laptop" in body["error"]
    status, body = start("start a session on garden-ops, not on the laptop", "garden-ops")
    assert status == 403 and "laptop" in body["error"]
    status, body = start("start a session on garden-ops on the laptop in auto mode", "garden-ops", mode="auto")
    assert status == 200 and body["mode"] == "auto"
    rec = s.records.get(body["sid"])
    assert (rec.host, rec.folder, rec.mode) == ("laptop", "C:/r/garden-ops", "auto")
    status, body = start("on the laptop, open C:/work/pebble please", "C:/work/pebble")
    assert status == 200 and s.records.get(body["sid"]).folder == "C:/work/pebble"
    status, body = start("on the laptop, open C:\\work\\pebble please", "C:/work/pebble")
    assert status == 200 and s.records.get(body["sid"]).folder == "C:/work/pebble"
    status, body = start("on the laptop, open pebble", "C:/Users/me/.ssh")
    assert status == 403 and "folder" in body["error"]
    status, body = start("on the laptop, open C:/work/pebble2", "C:/work/pebble")
    assert status == 403 and "folder" in body["error"]
    status, body = start("on the laptop, the ops thing", "garden-ops")   # the slug not named
    assert status == 403 and "folder" in body["error"]
    status, body = start("on the laptop open C:/work, not garden-ops", "garden-ops")   # fix r1: the slug negated
    assert status == 403 and "folder" in body["error"]
    status, body = start("on the laptop open C:/work, not C:/x", "C:/x")           # fix r1: the folder negated
    assert status == 403 and "folder" in body["error"]
    status, body = start("on the laptop open c:/Work/Pebble/ please", "C:/work/pebble")   # drive case, slash
    assert status == 200 and s.records.get(body["sid"]).folder == "C:/work/pebble"
    status, body = start("start boxonly on the laptop", "boxonly")
    assert (status, body) == (403, {"error": "project boxonly has no laptop folder"})
    status, body = start("a new folder pebble3 on the laptop", "pebble3", new_folder=True)
    assert status == 200 and s.records.get(body["sid"]).folder == "_new/pebble3"
    starts = [w for w in s.runner.session_work("laptop") if w["action"] == "session_start"]
    assert [w["entry"]["folder"] for w in starts] == ["C:/r/garden-ops", "C:/work/pebble", "C:/work/pebble",
                                                      "C:/work/pebble", "pebble3"]


def test_plain_box_token_cannot_read_laptop_transcript(serve):
    """H-R11: the sessions uid's box token gets 403 on a laptop session's thread and sees no laptop (or Dragon)
    card text under ``?needs=owner``; the list still has the laptop row. The Dragon token and the phone read it."""
    s = serve()
    s.records.save(_perm("S-5", "laptop-work", host="laptop"))
    s.records.append("S-5", {"kind": "text", "text": "the laptop's private notes"})
    s.records.save(_perm("S-6", "box-work"))
    dragon = s.records.get(s.dragon)
    dragon.pending = Prompt(id="p-d", kind="permission", created="2026-11-07T00:00:00Z", tool="Bash",
                            input={"command": "cat the-owner-secret"})
    s.records.save(dragon)
    assert _call(s.server, "GET", "/api/sessions/S-5", token=s.plain) == (403, {"error": "laptop session"})
    assert _call(s.server, "GET", "/api/sessions/S-6", token=s.plain)[0] == 200
    status, body = _call(s.server, "GET", "/api/sessions", token=s.plain)
    assert status == 200 and "S-5" in [r["sid"] for r in body["live"] + body["recent"]]
    for kw in ({"token": s.box}, {"cookie": s.cookie}):
        status, body = _call(s.server, "GET", "/api/sessions/S-5", **kw)
        assert status == 200 and any("private notes" in (e.get("text") or "") for e in body["entries"]), kw
    status, rows = _call(s.server, "GET", "/api/sessions?needs=owner", token=s.plain)
    assert status == 200
    by_sid = {r["sid"]: r for r in rows if r.get("sid")}
    assert by_sid["S-5"]["card"] is None and by_sid[s.dragon]["card"] is None
    assert by_sid["S-6"]["card"] is not None
    assert "mkdir sub" not in json.dumps(by_sid["S-5"]) and "the-owner-secret" not in json.dumps(rows)
    status, rows = _call(s.server, "GET", "/api/sessions?needs=owner", cookie=s.cookie)
    assert all(r["card"] is not None for r in rows) and "the-owner-secret" in json.dumps(rows)


# -- v0.13.2 hook v3 Task 19: three serve minors -------------------------------------------------------------
def test_open_session_on_item_needs_the_ref(serve):
    """The owner's text names the item (not negated); a laptop-hosted item also needs the owner's ``laptop``."""
    s = serve()
    s.store.save(Item(id="X-5", kind="task", state="open", title="Check it", project="scratch"))
    nonce = _nonce(s, "open a session on the thing we talked about")
    assert _dragon(s, "open_session_on_item", {"id": "X-5"}, nonce) == (403, {"error": "the owner did not name the item"})
    _done(s)
    nonce = _nonce(s, "open a session on X-4, not X-5")
    assert _dragon(s, "open_session_on_item", {"id": "X-5"}, nonce)[0] == 403
    _done(s)
    nonce = _nonce(s, "open a session on X-5")
    assert _dragon(s, "open_session_on_item", {"id": "X-5"}, nonce)[0] != 403   # the runner decides from here
    _done(s)
    # a laptop-hosted item (placed there by its project) needs the laptop phrase too
    s.runner.placement = lambda item_id: SimpleNamespace(role="laptop")
    nonce = _nonce(s, "please open a session on X-5")
    assert _dragon(s, "open_session_on_item", {"id": "X-5"}, nonce) == (403, {"error": "the owner did not say laptop"})
    _done(s)
    nonce = _nonce(s, "open a session on X-5 on the laptop")
    assert _dragon(s, "open_session_on_item", {"id": "X-5"}, nonce)[0] != 403
    _done(s)
    # final review M-7: a live laptop lane wins over a box placement
    s.runner.placement = lambda item_id: SimpleNamespace(role="box")
    real_get = s.runner.lanes.get
    s.runner.lanes.get = lambda item_id: (SimpleNamespace(host="laptop", state="idle") if item_id == "X-5"
                                          else real_get(item_id))
    try:
        nonce = _nonce(s, "open a session on X-5 where it runs")
        assert _dragon(s, "open_session_on_item", {"id": "X-5"}, nonce) == \
            (403, {"error": "the owner did not say laptop"})
        _done(s)
        nonce = _nonce(s, "open a session on X-5, the laptop one")
        assert _dragon(s, "open_session_on_item", {"id": "X-5"}, nonce)[0] != 403
    finally:
        s.runner.lanes.get = real_get


def test_dragon_cannot_answer_laptop_session_cards(serve):
    """``_dragon_cards`` leaves out every laptop-host session, not only laptop-source items."""
    s = serve()
    s.records.save(_perm("S-31", "work-laptop", host="laptop"))
    s.records.save(_perm("S-32", "work-box"))
    nonce = _nonce(s, "allow S-31")
    status, body = _dragon(s, "answer_card", {"ref": "S-31", "option": "allow"}, nonce)
    assert status == 409 and body["error"] == "name the card" and body["open"] == ["S-32"]
    _done(s)
    nonce = _nonce(s, "allow S-32")
    assert _dragon(s, "answer_card", {"ref": "S-32", "option": "allow"}, nonce)[0] == 200
