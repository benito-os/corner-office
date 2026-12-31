"""GET /api/events over a real socket: 401 before a hello, change frames, replay, restarts."""
from __future__ import annotations

import http.client
import json
import threading
import time
import urllib.request

import pytest

from dragonos.config import Config
from dragonos.desk.devices import DeviceRegistry
from dragonos.desk.events import EventHub
from dragonos.desk.server import make_server
from dragonos.store.items import Item, Option
from dragonos.store.store import Store

TIMEOUT = 5


def _start(store: Store):
    hub = EventHub()
    hub.bind_bus(store.bus)
    server = make_server(store, Config(store=store.root, port=0), hub=hub)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05},
                              daemon=True)
    thread.start()
    return server, hub, thread


def _stop(server, hub, thread):
    server.shutdown()
    hub.close()
    server.server_close()
    thread.join(timeout=5)


@pytest.fixture
def desk(tmp_path):
    store = Store(tmp_path / "store")
    store.save(Item(id="S-1", kind="ask", state="needs-owner", title="one",
                    options=[Option("yes", "Yes", True), Option("no", "No")]))
    store.save(Item(id="S-2", kind="ask", state="needs-owner", title="two",
                    options=[Option("yes", "Yes", True)]))
    server, hub, thread = _start(store)
    try:
        yield server, store
    finally:
        _stop(server, hub, thread)
        store.close()


def _conn(server) -> http.client.HTTPConnection:
    host, port = server.server_address[:2]
    return http.client.HTTPConnection(host, port, timeout=TIMEOUT)


def _post(server, path: str, body: dict, cookie: str | None = None):
    conn = _conn(server)
    headers = {"Content-Type": "application/json"}
    if cookie:
        headers["Cookie"] = cookie
    conn.request("POST", path, json.dumps(body).encode("utf-8"), headers)
    r = conn.getresponse()
    data = json.loads(r.read().decode("utf-8"))
    cookie_out = r.getheader("Set-Cookie")
    conn.close()
    return r.status, data, cookie_out


class SSE:
    """An open /api/events response, read line by line."""

    def __init__(self, server, cookie: str | None, last_event_id: int | None = None):
        self.conn = _conn(server)
        headers = {"Cookie": cookie} if cookie else {}
        if last_event_id is not None:
            headers["Last-Event-ID"] = str(last_event_id)
        self.conn.request("GET", "/api/events", headers=headers)
        self.r = self.conn.getresponse()

    def frames(self, until, limit: float = TIMEOUT) -> list[tuple[int, dict]]:
        """Frames read until ``until(frames)`` is true (or the time limit)."""
        out, frame_id = [], None
        deadline = time.monotonic() + limit
        while not until(out) and time.monotonic() < deadline:
            line = self.r.fp.readline()
            if not line:
                break
            line = line.decode("utf-8").rstrip("\n")
            if line.startswith("id: "):
                frame_id = int(line[4:])
            elif line.startswith("data: "):
                out.append((frame_id, json.loads(line[6:])))
        return out

    def close(self):
        self.r.close()   # the response's file holds the socket open until it is closed too
        self.conn.close()


def _changes_for(key: str, state: str):
    return lambda frames: any(f.get("type") == "change" and f.get("key") == key
                              and f.get("state") == state for _, f in frames)


def test_events_without_session_401(desk):
    server, _ = desk
    conn = _conn(server)
    conn.request("GET", "/api/events")
    r = conn.getresponse()
    assert r.status == 401
    assert r.getheader("Content-Type").startswith("application/json")
    assert json.loads(r.read()) == {"error": "hello first"}
    conn.close()


def test_events_stream_change_after_answer(desk, login):
    server, store = desk
    cookie = login(server)
    sse = SSE(server, cookie)
    try:
        assert sse.r.status == 200
        assert sse.r.getheader("Content-Type") == "text/event-stream; charset=utf-8"
        assert sse.r.getheader("Cache-Control") == "no-store"
        assert sse.r.getheader("X-Accel-Buffering") == "no"
        assert sse.r.getheader("Content-Length") is None
        assert sse.r.fp.readline() == b"retry: 3000\n"
        assert sse.r.fp.readline() == b"\n"
        status, body, _ = _post(server, "/api/items/S-1/answer", {"option_id": "yes"}, cookie)
        assert status == 200 and body["state"] == "done"
        frames = sse.frames(_changes_for("S-1", "done"))
        assert _changes_for("S-1", "done")(frames), frames
        assert all(isinstance(i, int) for i, _ in frames)
    finally:
        sse.close()


def test_last_event_id_replay(desk, login):
    server, store = desk
    cookie = login(server)
    sse = SSE(server, cookie)
    try:
        store.transition("S-1", "open", by="owner")
        first = sse.frames(_changes_for("S-1", "open"))
    finally:
        sse.close()
    last = first[-1][0]
    store.transition("S-2", "open", by="owner")
    time.sleep(0.3)   # the bus thread rings the frame while no stream is attached
    again = SSE(server, cookie, last_event_id=last)
    try:
        frames = again.frames(_changes_for("S-2", "open"))
        assert [f["key"] for _, f in frames] == ["S-2"]
        assert all(i > last for i, _ in frames)
    finally:
        again.close()


def test_events_401_after_restart(tmp_path, login):
    store = Store(tmp_path / "store")
    server, hub, thread = _start(store)
    try:
        cookie = login(server)
        sse = SSE(server, cookie)
        assert sse.r.status == 200
        sse.close()
    finally:
        _stop(server, hub, thread)
    hub2 = EventHub()
    server2 = make_server(store, Config(store=store.root, port=0), hub=hub2)
    # The same cookie value under the new port's name: only the session is unknown.
    cookie = f"dragonos_session_{server2.server_address[1]}={cookie.split('=', 1)[1]}"
    thread2 = threading.Thread(target=server2.serve_forever, kwargs={"poll_interval": 0.05},
                               daemon=True)
    thread2.start()
    try:
        sse = SSE(server2, cookie)
        assert sse.r.status == 401
        assert json.loads(sse.r.read()) == {"error": "hello first"}
        sse.close()
    finally:
        _stop(server2, hub2, thread2)
        store.close()


def test_two_tabs_one_cookie_both_stream(desk, login):
    server, _ = desk
    cookie = login(server)
    tab1, tab2 = SSE(server, cookie), SSE(server, cookie)
    try:
        assert tab1.r.status == 200 and tab2.r.status == 200
        status, _, _ = _post(server, "/api/items/S-1/answer", {"option_id": "yes"}, cookie)
        assert status == 200
        for tab in (tab1, tab2):
            assert _changes_for("S-1", "done")(tab.frames(_changes_for("S-1", "done")))
    finally:
        tab1.close()
        tab2.close()


def test_stream_does_not_block_desk(desk, login):
    server, store = desk
    cookie = login(server)
    sse = SSE(server, cookie)
    try:
        assert sse.r.status == 200
        host, port = server.server_address[:2]
        started = time.monotonic()
        with urllib.request.urlopen(f"http://{host}:{port}/api/items", timeout=2) as r:
            assert r.status == 200
        status, _, _ = _post(server, "/api/items/S-2/answer", {"option_id": "yes"}, cookie)
        assert status == 200
        assert time.monotonic() - started < 2
    finally:
        sse.close()


def test_events_keepalive_and_touch(desk, monkeypatch, login):
    from dragonos.desk import events
    monkeypatch.setattr(events, "KEEPALIVE_S", 0.1)
    server, _ = desk
    cookie = login(server)
    sid = cookie.split("=", 1)[1]
    sessions = server.RequestHandlerClass.sessions
    sse = SSE(server, cookie)
    try:
        sse.r.fp.readline(), sse.r.fp.readline()   # retry
        sessions._sessions[sid].seen_at -= 500
        # v0.14.4: a named event (the page's watchdog times it; onmessage never sees it), not a comment
        assert sse.r.fp.readline() == b"event: keepalive\n"
        assert sse.r.fp.readline() == b"data: {}\n"
        assert sse.r.fp.readline() == b"\n"
        assert sse.r.fp.readline() == b"event: keepalive\n"   # the first write's touch is done
        assert sessions.clock() - sessions._sessions[sid].seen_at < 5
    finally:
        sse.close()


def test_hello_collects_idle_sessions(desk, login):
    server, _ = desk
    sessions = server.RequestHandlerClass.sessions
    old = login(server).split("=", 1)[1]
    sessions._sessions[old].seen_at -= sessions.ttl_s + 1
    login(server)
    assert old not in sessions._sessions


# --- final review I1: an open stream ends with its session -----------------------------------------------


@pytest.fixture
def tv_desk(tmp_path, monkeypatch):
    from dragonos.desk import events
    monkeypatch.setattr(events, "KEEPALIVE_S", 0.1)   # the loop wakes often; never wait 15 s
    store = Store(tmp_path / "store")
    store.save(Item(id="S-1", kind="ask", state="needs-owner", title="one",
                    options=[Option("yes", "Yes", True)]))
    devices = DeviceRegistry(tmp_path / "devices.yml")
    hub = EventHub()
    hub.bind_bus(store.bus)
    server = make_server(store, Config(store=store.root, port=0), devices=devices, hub=hub)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05},
                              daemon=True)
    thread.start()
    try:
        yield server, store, devices, hub
    finally:
        server.engine.close()
        _stop(server, hub, thread)
        store.close()


def _tv_hello(server, token: str) -> str:
    status, _, cookie = _post(server, "/api/hello", {"device": "tv", "mode": "tv", "token": token})
    assert status == 200
    return cookie.split(";", 1)[0]


def _ends(sse: SSE, limit: float = 3.0) -> bool:
    """True once the server closes the stream (read to EOF) within ``limit`` seconds."""
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        if not sse.r.fp.readline():
            return True
    return False


def test_revoke_ends_an_open_stream(tv_desk):
    server, _, devices, hub = tv_desk
    token = devices.add("tv-living", "tv")
    cookie = _tv_hello(server, token)
    sid = cookie.split("=", 1)[1]
    sse = SSE(server, cookie)
    try:
        assert sse.r.status == 200
        assert sid in hub._streams
        devices.revoke("tv-living")
        started = time.monotonic()
        assert _ends(sse)
        assert time.monotonic() - started < 2
    finally:
        sse.close()
    assert sid not in hub._streams and sid not in hub._rings
    again = SSE(server, cookie)
    try:
        assert again.r.status == 401
    finally:
        again.close()


def test_rehello_moves_the_stream_to_the_new_session(tv_desk):
    """A POST got 401 (the session went away under the stream) and re-helloed: the old stream ends,
    and the page's reconnect with the new cookie streams the new session."""
    server, store, devices, hub = tv_desk
    token = devices.add("tv-living", "tv")
    old = _tv_hello(server, token)
    sse = SSE(server, old)
    try:
        assert sse.r.status == 200
        server.RequestHandlerClass.sessions.drop(old.split("=", 1)[1])
        new = _tv_hello(server, token)
        assert _ends(sse)
    finally:
        sse.close()
    fresh = SSE(server, new)
    try:
        assert fresh.r.status == 200
        assert new.split("=", 1)[1] in hub._streams
        store.transition("S-1", "open", by="owner")
        assert _changes_for("S-1", "open")(fresh.frames(_changes_for("S-1", "open")))
    finally:
        fresh.close()


def _status_of_events(server, cookie: str) -> int:
    """GET /api/events, the status only; a 200 stream is closed at once (the slot frees by itself)."""
    sse = SSE(server, cookie)
    try:
        return sse.r.status
    finally:
        sse.close()


def test_closed_stream_frees_its_slot(desk, login):
    """v0.13.2 Task 21: a closed page's slot frees within a second or two, not at the 15 s keepalive."""
    from dragonos.desk import events
    server, _ = desk
    cookie = login(server)
    socks = [SSE(server, cookie) for _ in range(events.MAX_STREAMS - events.TV_RESERVED)]
    try:
        assert all(s.r.status == 200 for s in socks)
        assert _status_of_events(server, cookie) == 503
        socks[0].close()
        deadline = time.monotonic() + 3
        status = 503
        while time.monotonic() < deadline and status == 503:
            time.sleep(0.2)
            status = _status_of_events(server, cookie)
        assert status == 200   # well before the 15 s keepalive
    finally:
        for s in socks:
            s.close()


def _get(server, path: str, cookie: str):
    conn = _conn(server)
    conn.request("GET", path, headers={"Cookie": cookie})
    r = conn.getresponse()
    data = json.loads(r.read().decode("utf-8"))
    conn.close()
    return r.status, data


def test_replay_after_seq_then_live_has_no_duplicate(desk, login):
    """v0.13.0 Task 7 (G4, B-8): a watching page reads the transcript after its last n, then the live
    frames go on from the next n; a delta carries the n its block will become."""
    from dragonos.lanes.records import Session, SessionStore
    server, store = desk
    records = SessionStore(store)
    sid = records.new_sid()
    records.save(Session(sid=sid, name="t", host="box", folder="/srv/t", mode="ask", run="r1"))
    for i in range(6):
        records.append(sid, {"kind": "text", "text": f"line {i}", "run": "r1", "seq": i + 1})
    cookie = login(server)
    sse = SSE(server, cookie)
    try:
        assert sse.r.status == 200
        assert _post(server, f"/api/sessions/{sid}/watch", {}, cookie)[0] == 200
        status, body = _get(server, f"/api/sessions/{sid}?after=3", cookie)
        assert status == 200
        n_last = body["entries"][-1]["n"]
        assert [e["n"] for e in body["entries"]] == list(range(4, n_last + 1)) and n_last == 6
        assert body["partial"] is None and body["session"]["sid"] == sid
        threads = server.threads
        threads.on_frame(sid, {"type": "delta", "text": "Hel"})
        assert _get(server, f"/api/sessions/{sid}?after={n_last}", cookie)[1]["partial"]["text"] == "Hel"
        stored = records.append(sid, {"kind": "text", "text": "Hello", "run": "r1", "seq": 7})
        threads.on_frame(sid, {"type": "text", "text": "Hello", "n": stored["n"], "run": "r1", "seq": 7})
        got = sse.frames(lambda fs: any(f.get("kind") == "text" and f.get("type") == "thread" for _, f in fs))
        live = [f for _, f in got if f.get("type") == "thread"]
        assert [f["kind"] for f in live] == ["delta", "text"]
        assert [f["n"] for f in live] == [n_last + 1, n_last + 1]   # nothing at or below n_last again
        assert _get(server, f"/api/sessions/{sid}?after={n_last}", cookie)[1]["partial"] is None
        assert _get(server, f"/api/sessions/{sid}?after=x", cookie)[0] == 400
    finally:
        sse.close()


def test_dropped_response_ends_the_stream(desk, login):
    """Task 21 / fix round 1: http.client closes a will_close response's socket when the response object is
    dropped; the server sees EOF and frees the slot (this is why a held response keeps a stream open)."""
    server, _ = desk
    cookie = login(server)
    sid = cookie.split("=", 1)[1]
    hub = server.hub
    conn = _conn(server)
    conn.request("GET", "/api/events", headers={"Cookie": cookie})
    assert conn.getresponse().status == 200   # the response object is dropped at once
    try:
        deadline = time.monotonic() + 5
        while sid in hub.live_sessions() and time.monotonic() < deadline:
            time.sleep(0.1)
        assert sid not in hub.live_sessions()
    finally:
        conn.close()
