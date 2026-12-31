"""v0.13.0 Task 7: thread frames on the one event stream (ThreadHub units, the watch and stream routes)."""
from __future__ import annotations

import http.client
import json
import threading

import pytest

from dragonos.config import Config
from dragonos.desk import access
from dragonos.desk.events import CLOSED, EventHub
from dragonos.desk.server import make_server
from dragonos.desk.sessions import Session as DeskSession
from dragonos.desk.threads import ThreadHub
from dragonos.lanes.records import Session, SessionStore
from dragonos.store.store import Store


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _desk(sid: str) -> DeskSession:
    return DeskSession(id=sid, device=f"dev-{sid}", kind="desk", mode="desk", created=0.0, seen_at=0.0)


def _drain(stream) -> list[dict]:
    out = []
    while True:
        got = stream.get(0)
        if got is None or got is CLOSED:
            return out
        out.append(got[1])


def _thread(frames, kind=None) -> list[dict]:
    return [f for f in frames if f.get("type") == "thread" and (kind is None or f.get("kind") == kind)]


@pytest.fixture
def rig():
    clock, scheduled = Clock(), []
    hub = EventHub(clock=clock)
    threads = ThreadHub(hub, clock, schedule=lambda delay, fn: scheduled.append((delay, fn)))
    yield hub, threads, clock, scheduled
    hub.close()


def test_deltas_only_to_watchers(rig):
    hub, threads, _, _ = rig
    a, b = hub.attach(_desk("a"), None), hub.attach(_desk("b"), None)
    threads.watch("a", "S-1")
    threads.on_frame("S-1", {"type": "delta", "text": "Hi"})
    threads.on_frame("S-1", {"type": "tool", "name": "Bash", "input": "ls", "ok": True, "result": "ok",
                             "n": 2, "run": "r1", "seq": 2})
    got_a, got_b = _drain(a), _drain(b)
    assert [f["kind"] for f in _thread(got_a)] == ["delta", "tool"]
    assert _thread(got_b) == []
    delta = _thread(got_a, "delta")[0]
    assert delta == {"type": "thread", "kind": "delta", "sid": "S-1", "run": "", "seq": 1, "n": 1, "text": "Hi"}
    assert _thread(got_a, "tool")[0]["n"] == 2


def test_delta_coalescing_rate(rig):
    hub, threads, clock, scheduled = rig
    a = hub.attach(_desk("a"), None)
    threads.watch("a", "S-1")
    words = [f"w{i} " for i in range(40)]
    start = clock.now
    for i, word in enumerate(words):   # 40 deltas in one second
        clock.now = start + i * 0.025
        threads.on_frame("S-1", {"type": "delta", "text": word})
    in_second = _thread(_drain(a), "delta")
    assert 1 <= len(in_second) <= 4
    clock.now = start + 1.0   # the scheduled flush sends what is held
    while scheduled:
        scheduled.pop(0)[1]()
    rest = _thread(_drain(a), "delta")
    assert len(rest) == 1
    assert "".join(f["text"] for f in in_second + rest) == "".join(words)
    assert {f["n"] for f in in_second + rest} == {1}   # one block: the n it will become


def test_partial_is_returned_and_cleared_on_text(rig):
    hub, threads, clock, _ = rig
    assert threads.partial("S-1") is None
    threads.on_frame("S-1", {"type": "text", "text": "before", "n": 4, "run": "r1", "seq": 4})
    threads.on_frame("S-1", {"type": "delta", "text": "Hel"})
    clock.now += 1
    threads.on_frame("S-1", {"type": "delta", "text": "lo"})
    assert threads.partial("S-1") == {"run": "r1", "seq": 5, "n": 5, "text": "Hello"}
    threads.on_frame("S-1", {"type": "text", "text": "Hello", "n": 5, "run": "r1", "seq": 5})
    assert threads.partial("S-1") is None
    threads.on_frame("S-1", {"type": "delta", "text": "next"})
    assert threads.partial("S-1")["n"] == 6
    threads.on_frame("S-1", {"type": "done", "subtype": "success", "n": 6, "run": "r1", "seq": 6})
    assert threads.partial("S-1") is None   # the turn ended (an interrupt leaves no stale block)


def test_card_done_state_in_ring_deltas_not(rig):
    hub, threads, clock, _ = rig
    a = hub.attach(_desk("a"), None)
    hub.attach(_desk("b"), None)
    threads.watch("a", "S-1")
    cur = {"n": 1, "run": "r1", "seq": 1}
    threads.on_frame("S-1", {"type": "delta", "text": "x"})
    threads.on_frame("S-1", {"type": "text", "text": "x", **cur})
    threads.on_frame("S-1", {"type": "tool", "name": "Bash", "input": "ls", "ok": True, "result": "ok", **cur})
    threads.on_frame("S-1", {"type": "card", "prompt": {"id": "p1"}})
    threads.on_frame("S-1", {"type": "answer", "decision": "allow", **cur})
    threads.on_frame("S-1", {"type": "done", "subtype": "success", **cur})
    threads.on_frame("S-1", {"type": "state", "state": "idle"})
    live = _thread(_drain(a))
    assert [f["kind"] for f in live] == ["delta", "text", "tool", "card", "answer", "done", "state"]
    assert all(f["sid"] == "S-1" and {"run", "seq", "n"} <= f.keys() for f in live)
    assert live[3]["n"] == 1 and live[6]["n"] == 1   # card and state carry the last cursor
    ringed = [f for _, _, f in hub._rings["a"]]
    assert [f["kind"] for f in _thread(ringed)] == ["card", "done", "state"]
    assert _thread([f for _, _, f in hub._rings["b"]]) == []   # b watches nothing
    change = {"type": "change", "kind": "session", "key": "S-1", "sid": "S-1", "state": "idle"}
    assert change in [f for _, _, f in hub._rings["b"]]   # every session hears the state change


def test_reconnect_after_an_unringed_frame_replays(rig):
    hub, threads, _, _ = rig
    s = _desk("a")
    first = hub.attach(s, None)
    threads.watch("a", "S-1")
    threads.on_frame("S-1", {"type": "text", "text": "x", "n": 1, "run": "r", "seq": 1})
    last = hub._next_id   # the id of that text frame: not in the ring
    hub.detach(first)
    threads.on_frame("S-1", {"type": "done", "subtype": "success", "n": 1, "run": "r", "seq": 1})
    calls = []
    hub.add_listener(on_attach=lambda session, resync: calls.append(resync))
    again = hub.attach(s, last)
    assert calls == [False]
    assert [f["kind"] for f in _thread(_drain(again))] == ["done"]


def test_unwatch_and_session_end_forget(rig):
    hub, threads, clock, _ = rig
    a, b = hub.attach(_desk("a"), None), hub.attach(_desk("b"), None)
    threads.watch("a", "S-1")
    threads.watch("b", "S-1")
    threads.unwatch("a", "S-1")
    threads.on_frame("S-1", {"type": "text", "text": "x", "n": 1, "run": "r", "seq": 1})
    assert _thread(_drain(a)) == [] and len(_thread(_drain(b))) == 1
    assert threads.watchers("S-1") == ["b"]
    hub.forget("b")   # the desk session ended
    assert threads.watchers("S-1") == []
    assert threads.watched_recently("S-1", 120)
    clock.now += 121
    assert not threads.watched_recently("S-1", 120)
    threads.watch("a", "S-1")
    assert threads.watched_recently("S-1", 0)


def test_closed_page_stops_counting_as_watching(rig):
    """Fix round 1: a watcher without a live stream (page closed, no unwatch) is not watching."""
    hub, threads, clock, _ = rig
    s = _desk("a")
    stream = hub.attach(s, None)
    threads.watch("a", "S-1")
    clock.now += 500
    assert threads.watched_recently("S-1", 120)   # live stream: watching now
    hub.detach(stream)   # the page went away without unwatch
    assert threads.watched_recently("S-1", 120)   # it left just now
    clock.now += 121
    threads.on_frame("S-1", {"type": "text", "text": "x", "n": 1, "run": "r", "seq": 1})
    assert not threads.watched_recently("S-1", 120)   # frames to its ring do not refresh it
    assert threads.watchers("S-1") == ["a"]   # still registered: a reconnect goes on
    again = hub.attach(s, None)
    assert threads.watched_recently("S-1", 0)
    threads.on_frame("S-1", {"type": "text", "text": "y", "n": 2, "run": "r", "seq": 2})
    assert [f["text"] for f in _thread(_drain(again))] == ["y"]


def test_held_delta_never_follows_its_text(rig):
    """Fix round 1 (minor): the scheduled flush after the block's text frame sends nothing."""
    hub, threads, clock, scheduled = rig
    a = hub.attach(_desk("a"), None)
    threads.watch("a", "S-1")
    threads.on_frame("S-1", {"type": "delta", "text": "He"})
    clock.now += 0.1
    threads.on_frame("S-1", {"type": "delta", "text": "llo"})   # held, flush scheduled
    threads.on_frame("S-1", {"type": "text", "text": "Hello", "n": 1, "run": "r", "seq": 1})
    clock.now += 1
    while scheduled:
        scheduled.pop(0)[1]()
    assert [f["kind"] for f in _thread(_drain(a))] == ["delta", "text"]


# -- routes -------------------------------------------------------------------
@pytest.fixture
def served(tmp_path):
    store = Store(tmp_path / "store")
    records = SessionStore(store)
    box_sid, lap_sid = records.new_sid(), records.new_sid()
    records.save(Session(sid=box_sid, name="box one", host="box", folder="/srv/x", mode="ask", run="r1"))
    records.save(Session(sid=lap_sid, name="lap one", host="laptop", folder="C:/x", mode="ask", run="r1"))
    hub = EventHub()
    hub.bind_bus(store.bus)
    server = make_server(store, Config(store=store.root, port=0), hub=hub)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield server, store, records, box_sid, lap_sid
    finally:
        server.shutdown()
        hub.close()
        server.server_close()
        thread.join(timeout=5)
        store.close()


def _call(server, method, path, body=None, *, token=None, cookie=None, raw: bytes | None = None):
    host, port = server.server_address[:2]
    conn = http.client.HTTPConnection(host, port, timeout=5)
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if cookie:
        headers["Cookie"] = cookie
    data = raw if raw is not None else (None if body is None else json.dumps(body).encode("utf-8"))
    conn.request(method, path, data, headers)
    r = conn.getresponse()
    out = json.loads(r.read().decode("utf-8"))
    conn.close()
    return r.status, out


def test_stream_route_role_checked(served):
    server, _, records, box_sid, lap_sid = served
    laptop = server.devices.add("lap", "laptop")
    box = server.devices.add("box1", "host", role="box")
    frames = {"run": "r1", "frames": [{"type": "delta", "text": "hi"}]}
    assert _call(server, "POST", f"/api/sessions/{box_sid}/stream", frames, token=laptop)[0] == 403
    assert _call(server, "POST", f"/api/sessions/{lap_sid}/stream", frames, token=box)[0] == 403
    status, body = _call(server, "POST", f"/api/sessions/{box_sid}/stream", frames, token=box)
    assert (status, body) == (200, {"ok": True, "frames": 1})
    assert _call(server, "POST", f"/api/sessions/{lap_sid}/stream", frames, token=laptop)[0] == 200
    assert server.threads.partial(box_sid)["text"] == "hi"
    assert _call(server, "POST", "/api/sessions/S-99/stream", frames, token=box)[0] == 404
    bad = {"run": "r1", "frames": [{"type": "nope"}]}
    assert _call(server, "POST", f"/api/sessions/{box_sid}/stream", bad, token=box)[0] == 400
    # nothing written to disk
    assert not (records.dir(box_sid) / "transcript.jsonl").exists()


def test_stream_route_caps(served):
    server, _, _, box_sid, _ = served
    box = server.devices.add("box1", "host", role="box")
    many = {"run": "r1", "frames": [{"type": "delta", "text": "x"}] * 51}
    status, body = _call(server, "POST", f"/api/sessions/{box_sid}/stream", many, token=box)
    assert status == 413 and body["limit"] == 50
    big = {"run": "r1", "frames": [{"type": "delta", "text": "x" * (70 * 1024)}]}
    assert _call(server, "POST", f"/api/sessions/{box_sid}/stream", big, token=box)[0] == 413
    fifty = {"run": "r1", "frames": [{"type": "delta", "text": "x"}] * 50}
    assert _call(server, "POST", f"/api/sessions/{box_sid}/stream", fifty, token=box)[0] == 200


def test_watch_routes_and_kinds(served, login):
    server, _, _, box_sid, _ = served
    cookie = login(server, "phone")
    status, body = _call(server, "POST", f"/api/sessions/{box_sid}/watch", cookie=cookie)
    assert (status, body["watching"]) == (200, True)
    assert len(server.threads.watchers(box_sid)) == 1
    assert _call(server, "POST", "/api/sessions/S-99/watch", cookie=cookie)[0] == 404
    assert _call(server, "POST", f"/api/sessions/{box_sid}/unwatch", cookie=cookie)[0] == 200
    assert server.threads.watchers(box_sid) == []
    tv = login(server, "tv")
    assert _call(server, "POST", f"/api/sessions/{box_sid}/watch", cookie=tv)[0] == 403
    assert _call(server, "POST", f"/api/sessions/{box_sid}/stream", {"frames": []}, cookie=cookie)[0] == 403
    for kind in ("phone", "desk"):
        assert access.allowed(kind, "POST", "/api/sessions/S-1/watch")
        assert access.allowed(kind, "GET", "/api/sessions/S-1")
        assert not access.allowed(kind, "POST", "/api/sessions/S-1/stream")
    for kind in ("laptop", "host"):
        assert access.allowed(kind, "POST", "/api/sessions/S-1/stream")
        assert not access.allowed(kind, "POST", "/api/sessions/S-1/watch")
    assert not access.allowed("tv", "GET", "/api/sessions/S-1")


def test_make_server_wires_runner_on_thread(tmp_path):
    class R:   # the attributes make_server and the default engine read
        on_thread = None
    store = Store(tmp_path / "store")
    runner = R()
    server = make_server(store, Config(store=store.root, port=0), runner=runner)
    try:
        # Task 10 conversion: on_thread passes each frame to Dragon's turn window, then to threads.on_frame
        # (was: on_thread is threads.on_frame itself).
        seen = []
        server.threads.on_frame = lambda sid, frame: seen.append((sid, frame))
        turn = server.dragon_turns.open("S-1", "hello")
        runner.on_thread("S-1", {"type": "text", "text": "hi"})
        runner.on_thread("S-1", {"type": "done", "turn": "system"})
        assert server.dragon_turns.check("S-1", turn.nonce) is turn   # neither closes an owner turn
        runner.on_thread("S-1", {"type": "done", "turn": "owner"})
        assert seen == [("S-1", {"type": "text", "text": "hi"}), ("S-1", {"type": "done", "turn": "system"}),
                        ("S-1", {"type": "done", "turn": "owner"})]
        assert server.dragon_turns.check("S-1", turn.nonce) is None   # the owner turn's done closed it
    finally:
        server.engine.close()
        server.hub.close()
        server.server_close()
        store.close()


# -- v0.13.1 Task 8 (harden H4, S-4): host frames never carry serve's confirm or pending ----------------------
def _host_posts(served, frames):
    """POST ``frames`` with the box host's token; (status, the frames that reached the thread hub)."""
    server, _, _, box_sid, _ = served
    if getattr(server, "_t8_box", None) is None:
        server._t8_box = server.devices.add("box1", "host", role="box")
    box = server._t8_box
    seen = []
    server.threads.on_frame = lambda sid, frame: seen.append((sid, frame))
    status, _ = _call(server, "POST", f"/api/sessions/{box_sid}/stream", {"frames": frames}, token=box)
    return status, [f for _, f in seen]


def test_host_card_with_digest_dropped(served):
    prompt = {"id": "p1", "kind": "permission", "tool": "Bash", "input": {"command": "git push"}}
    status, seen = _host_posts(served, [
        {"type": "card", "prompt": prompt, "ref": "OPS-7", "digest": "a" * 64},
        {"type": "card", "prompt": prompt, "ref": "OPS-7", "confirm_text": "yes", "confirm": True},
        {"type": "text", "text": "after"}])
    assert status == 200
    assert [f["type"] for f in seen] == ["text"]   # both forged confirm cards are gone (and logged)


def test_host_card_keys_stripped(served):
    prompt = {"id": "p1", "kind": "permission", "tool": "Bash", "input": {"command": "ls"}}
    status, seen = _host_posts(served, [
        {"type": "card", "prompt": prompt, "ref": "S-2", "item_id": "OPS-7", "sid": "S-2", "option": "allow",
         "payload": "allow: ls", "confirm": True},
        {"type": "text", "text": "hi", "confirm": True}])
    assert status == 200
    assert seen[0] == {"type": "card", "prompt": prompt}
    assert seen[1] == {"type": "text", "text": "hi"}   # serve's confirm flag is stripped from any host frame


def test_host_frame_clean_strips_serves_by():   # final review M-5: the answer-frame forgery guard
    from dragonos.desk.stream_routes import host_frame_clean
    assert host_frame_clean("S-1", {"type": "answer", "by": "serve", "prompt_id": "p"}) == \
        {"type": "answer", "prompt_id": "p"}
    assert "by" not in host_frame_clean("S-1", {"type": "card", "by": "serve", "prompt": {"id": "p"}})


def test_host_answer_frame_reaches_the_watcher_without_by(served):   # final review M-5
    status, seen = _host_posts(served, [{"type": "answer", "by": "serve", "prompt_id": "p1"}])
    assert status == 200 and seen == [{"type": "answer", "prompt_id": "p1"}]


def test_runner_answer_frame_is_stamped_by_serve(tmp_path):   # final review M-5: serve's own answer
    class R:
        on_thread = None
    store = Store(tmp_path / "store")
    runner = R()
    server = make_server(store, Config(store=store.root, port=0), runner=runner)
    try:
        seen = []
        server.threads.on_frame = lambda sid, frame: seen.append(frame)
        runner.on_thread("S-1", {"type": "answer", "prompt_id": "p1"})
        runner.on_thread("S-1", {"type": "text", "text": "hi"})
        assert seen == [{"type": "answer", "prompt_id": "p1", "by": "serve"}, {"type": "text", "text": "hi"}]
    finally:
        server.engine.close()
        server.hub.close()
        server.server_close()
        store.close()


def test_host_cannot_post_pending(served):
    status, seen = _host_posts(served, [{"type": "pending", "stage": "delivered"}])
    assert status == 400 and seen == []
    status, seen = _host_posts(served, [{"type": "text", "text": "x"}, {"type": "pending", "stage": "queued"}])
    assert status == 400 and seen == []   # the whole batch is refused
