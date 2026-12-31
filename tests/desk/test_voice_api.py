"""The voice endpoints over a real socket: POST /api/control|seen|choose and GET /badge (tv sessions only,
outside the desk lock), and the engine's frames on /api/events."""
from __future__ import annotations

import base64
import http.client
import json
import threading
import time

import pytest

from dragonos.config import Config
from dragonos.desk.devices import DeviceRegistry
from dragonos.desk.events import EventHub
from dragonos.desk.server import make_server
from dragonos.store.items import Item, Option
from dragonos.store.store import Store
from dragonos.voice.engine import VoiceEngine

TIMEOUT = 5


@pytest.fixture
def desk(tmp_path):
    store = Store(tmp_path / "store")
    for iid, title in (("T-1", "First thing"), ("T-2", "Second thing")):
        store.save(Item(id=iid, kind="task", state="needs-owner", title=title,
                        options=[Option("approve", "Approve", True), Option("skip", "Skip")]))
    devices = DeviceRegistry(None)
    tokens = {"tv": devices.add("tv", "tv"), "bridge": devices.add("br", "bridge")}
    server = make_server(store, Config(store=store.root, port=0), devices=devices)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield server, store, tokens
    finally:
        server.shutdown()
        server.engine.close()
        server.hub.close()
        server.server_close()
        thread.join(timeout=5)
        store.close()


def _conn(server) -> http.client.HTTPConnection:
    host, port = server.server_address[:2]
    return http.client.HTTPConnection(host, port, timeout=TIMEOUT)


def _post(server, path: str, body, cookie: str | None = None):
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


def _get(server, path: str):
    conn = _conn(server)
    conn.request("GET", path)
    r = conn.getresponse()
    data = json.loads(r.read().decode("utf-8"))
    conn.close()
    return r.status, data


def _hello(server, body: dict) -> str:
    status, data, cookie = _post(server, "/api/hello", body)
    assert status == 200, data
    return cookie.split(";", 1)[0]


def _tv(server, tokens) -> str:
    return _hello(server, {"token": tokens["tv"], "device": "tv", "mode": "tv"})


VOICE_POSTS = (("/api/control", {"action": "star"}), ("/api/seen", {"shown_id": "T-1", "show_seq": 1}),
               ("/api/choose", {"item_id": "T-1", "option_id": "approve"}))


def test_voice_endpoints_need_tv_session(desk, login):
    server, _, _ = desk
    desk_cookie = login(server)
    for path, body in VOICE_POSTS:
        assert _post(server, path, body)[:2] == (401, {"error": "hello first"})
        assert _post(server, path, body, desk_cookie)[:2] == (403, {"error": "not allowed for desk"})


def test_voice_endpoints_ok(desk):
    server, store, tokens = desk
    cookie = _tv(server, tokens)
    for path, body in VOICE_POSTS:
        assert _post(server, path, body, cookie)[:2] == (200, {"ok": True}), path
    assert store.get("T-1").state == "needs-owner"            # choose never answers


def test_control_bad_action_400(desk):
    server, _, tokens = desk
    cookie = _tv(server, tokens)
    assert _post(server, "/api/control", {"action": "dance"}, cookie)[:2] == (400, {"error": "unknown action"})
    assert _post(server, "/api/control", {}, cookie)[:2] == (400, {"error": "unknown action"})
    for bad in ({"action": "goto"}, {"action": "goto", "index": "2"}, {"action": "goto", "index": True}):
        assert _post(server, "/api/control", bad, cookie)[:2] == (
            400, {"error": "index must be an integer for goto"}), bad
    assert _post(server, "/api/control", {"action": "goto", "index": 2}, cookie)[:2] == (200, {"ok": True})
    assert _post(server, "/api/control", ["star"], cookie)[0] == 400       # not an object


def test_seen_and_choose_bad_bodies(desk):
    server, _, tokens = desk
    cookie = _tv(server, tokens)
    for bad in ({"shown_id": 1, "show_seq": 1}, {"shown_id": "T-1", "show_seq": "1"},
                {"shown_id": "T-1", "show_seq": False}, {"shown_id": "T-1"}):
        status, data, _ = _post(server, "/api/seen", bad, cookie)
        assert status == 400 and "show_seq" in data["error"], bad
    assert _post(server, "/api/choose", {"item_id": "T-9", "option_id": "approve"}, cookie)[:2] == (
        404, {"error": "unknown item"})
    assert _post(server, "/api/choose", {"item_id": "T-1", "option_id": "nope"}, cookie)[:2] == (
        404, {"error": "unknown option"})
    status, data, _ = _post(server, "/api/choose", {"item_id": 1, "option_id": "approve"}, cookie)
    assert status == 400 and "item_id" in data["error"]


def test_badge_auth_and_shape(desk):
    server, store, tokens = desk
    assert _get(server, "/badge") == (401, {"error": "unauthorized"})
    assert _get(server, "/badge?token=nope") == (401, {"error": "unauthorized"})
    assert _get(server, f"/badge?token={tokens['bridge']}") == (401, {"error": "unauthorized"})
    status, data = _get(server, f"/badge?token={tokens['tv']}")
    front = server.engine.visible("tv")[0]
    assert status == 200 and data == {"count": 2, "source": "TASK", "title": front.title}


def test_voice_endpoints_not_under_desk_lock(desk):
    server, _, tokens = desk
    cookie = _tv(server, tokens)
    done = {}

    def call():
        done["reply"] = _post(server, "/api/control", {"action": "star"}, cookie)[:2]
        done["badge"] = _get(server, f"/badge?token={tokens['tv']}")[0]

    with server.desk_lock:
        t = threading.Thread(target=call, daemon=True)
        t.start()
        t.join(timeout=2)
        assert not t.is_alive()
    assert done == {"reply": (200, {"ok": True}), "badge": 200}


def test_unknown_post_still_404s(desk):
    server, _, tokens = desk
    cookie = _tv(server, tokens)
    assert _post(server, "/api/controls", {"action": "star"}, cookie)[:2] == (404, {"error": "not found"})


class SSE:
    def __init__(self, server, cookie: str):
        self.conn = _conn(server)
        self.conn.request("GET", "/api/events", headers={"Cookie": cookie})
        self.r = self.conn.getresponse()

    def frames(self, until, limit: float = TIMEOUT) -> list[dict]:
        out: list[dict] = []
        deadline = time.monotonic() + limit
        while not until(out) and time.monotonic() < deadline:
            line = self.r.fp.readline()
            if not line:
                break
            line = line.decode("utf-8").rstrip("\n")
            if line.startswith("data: "):
                out.append(json.loads(line[6:]))
        return out

    def close(self):
        self.conn.close()


def _has(kind: str, **fields):
    return lambda frames: any(f.get("type") == kind and all(f.get(k) == v for k, v in fields.items())
                              for f in frames)


def test_tv_stream_gets_engine_frames_desk_stream_does_not(desk):
    server, store, tokens = desk
    cookie = _tv(server, tokens)
    sse = SSE(server, cookie)
    try:
        assert sse.r.status == 200
        frames = sse.frames(_has("queue"))
        assert [f["type"] for f in frames] == ["config", "question", "queue"]
        assert _post(server, "/api/control", {"action": "goto", "index": 7}, cookie)[0] == 200
        frames = sse.frames(_has("say"))
        assert frames[-1]["text"] == "There's no item 7." and frames[-1]["wav_b64"] == ""   # SilentSpeaker
    finally:
        sse.close()


def test_control_details(desk):
    """5c B12: the details chip's ``POST /api/control {"action":"details"}`` sends the details frame for the
    shown card on the tv stream; nothing is answered."""
    server, store, tokens = desk
    cookie = _tv(server, tokens)
    sse = SSE(server, cookie)
    try:
        frames = sse.frames(_has("queue"))
        shown = [f for f in frames if f["type"] == "question"][-1]["question"]
        assert "details" not in shown
        assert _post(server, "/api/control", {"action": "details"}, cookie)[:2] == (200, {"ok": True})
        frames = sse.frames(_has("details"))
        [d] = [f for f in frames if f["type"] == "details"]
        q = next(q for q in server.engine.visible("tv") if q.id == shown["id"])
        assert d["text"] == (q.details or q.body)
    finally:
        sse.close()
    assert store.get(shown["id"]).state == "needs-owner"


def test_desk_answer_moves_the_tv_on_and_the_desk_gets_change_frames_only(desk, login):
    server, store, tokens = desk
    server.hub.bind_bus(store.bus)
    tv_cookie = _tv(server, tokens)
    desk_cookie = login(server)
    tv_sse, desk_sse = SSE(server, tv_cookie), SSE(server, desk_cookie)
    try:
        first, second = [q.id for q in server.engine.visible("tv")]
        assert tv_sse.frames(_has("queue"))[1]["question"]["id"] == first
        status, _, _ = _post(server, f"/api/items/{first}/answer", {"option_id": "approve"}, desk_cookie)
        assert status == 200
        frames = tv_sse.frames(_has("question"))
        assert [f for f in frames if f["type"] == "question"][-1]["question"]["id"] == second
        frames = desk_sse.frames(_has("change", key=first, state="done"))
        assert frames and {f["type"] for f in frames} == {"change"}
    finally:
        tv_sse.close()
        desk_sse.close()


def test_make_server_takes_a_caller_built_engine(tmp_path):
    """Task 7's construction: the caller builds hub, lock and engine (with its clock); make_server takes them."""
    store = Store(tmp_path / "store")
    hub, lock = EventHub(), threading.Lock()
    engine = VoiceEngine(store, hub, Config(store=store.root).voice, desk_lock=lock, clock=lambda: 5.0)
    server = make_server(store, Config(store=store.root, port=0), engine=engine)
    try:
        assert server.engine is engine and server.hub is hub and server.desk_lock is lock
        with pytest.raises(ValueError):
            make_server(store, Config(store=store.root, port=0), hub=EventHub(), engine=engine)
        with pytest.raises(ValueError):
            make_server(store, Config(store=store.root, port=0), desk_lock=threading.Lock(), engine=engine)
    finally:
        engine.close()
        server.server_close()
        store.close()


def test_make_server_default_engine_shares_hub_and_lock(tmp_path):
    store = Store(tmp_path / "store")
    hub, lock = EventHub(), threading.Lock()
    server = make_server(store, Config(store=store.root, port=0), hub=hub, desk_lock=lock)
    try:
        assert server.hub is hub and server.desk_lock is lock
        assert server.engine.hub is hub and server.engine.desk_lock is lock
        assert server.engine._thread is None              # make_server never starts the tick thread
    finally:
        server.engine.close()
        server.server_close()
        store.close()


# --- Task 5: POST /api/utterance and POST /api/audio ---------------------------------------------------------

PCM_200K = base64.b64encode(b"\x00\x00" * 75_000).decode("ascii")      # a 200 KB body: over the desk's 64 KiB


def _raw_post(server, path: str, raw: bytes, cookie: str):
    conn = _conn(server)
    conn.request("POST", path, raw, {"Content-Type": "application/json", "Cookie": cookie})
    r = conn.getresponse()
    data = json.loads(r.read().decode("utf-8"))
    conn.close()
    return r.status, data


def test_utterance_and_audio_need_tv_session(desk, login):
    server, _, _ = desk
    desk_cookie = login(server)
    for path, body in (("/api/utterance", {"text": "hi"}),
                       ("/api/audio", {"pcm16_b64": "AAAA", "rate": 16000})):
        assert _post(server, path, body)[:2] == (401, {"error": "hello first"})
        assert _post(server, path, body, desk_cookie)[:2] == (403, {"error": "not allowed for desk"})


def test_utterance_bad_types_400(desk):
    server, _, tokens = desk
    cookie = _tv(server, tokens)
    for bad in ({}, {"text": 3}, {"text": "hi", "shown_id": 1}, {"text": "hi", "show_seq": "1"},
                {"text": "hi", "show_seq": True}):
        status, data, _ = _post(server, "/api/utterance", bad, cookie)
        assert status == 400 and "error" in data, bad
    assert _post(server, "/api/utterance", {"text": "help", "shown_id": None, "show_seq": None},
                 cookie)[:2] == (200, {"route": "help"})


def test_audio_bad_fields_400(desk):
    server, _, tokens = desk
    cookie = _tv(server, tokens)
    for bad in ({"rate": 16000}, {"pcm16_b64": 5, "rate": 16000}, {"pcm16_b64": "AAAA"},
                {"pcm16_b64": "AAAA", "rate": 0}, {"pcm16_b64": "AAAA", "rate": True},
                {"pcm16_b64": "AAAA", "rate": 16000, "show_seq": "x"}):
        status, data, _ = _post(server, "/api/audio", bad, cookie)
        assert status == 400 and "error" in data, bad


def test_audio_body_over_desk_cap_accepted(desk):
    server, _, tokens = desk
    cookie = _tv(server, tokens)
    body = {"pcm16_b64": PCM_200K, "rate": 16000, "shown_id": None, "show_seq": None}
    assert len(json.dumps(body)) > 64 * 1024
    assert _post(server, "/api/audio", body, cookie)[:2] == (200, {"route": "missed", "text": ""})  # NoTranscriber
    status, data, _ = _post(server, "/api/utterance", {"text": "x" * 70_000}, cookie)
    assert status == 413 and data["limit"] == 64 * 1024                       # the 3 MiB cap is audio's only


def test_audio_over_cap_413(desk):
    server, _, tokens = desk
    cookie = _tv(server, tokens)
    raw = json.dumps({"pcm16_b64": "A" * (3 * 1024 * 1024), "rate": 16000}).encode("utf-8")
    assert _raw_post(server, "/api/audio", raw, cookie) == (413, {"error": "body too large", "limit": 3145728})
    pcm = base64.b64encode(b"\x00" * (2 * 1024 * 1024 + 2)).decode("ascii")
    assert len(pcm) < 3 * 1024 * 1024
    assert _post(server, "/api/audio", {"pcm16_b64": pcm, "rate": 16000}, cookie)[:2] == (
        413, {"error": "audio too long"})


def test_audio_bad_base64_400(desk):
    server, _, tokens = desk
    cookie = _tv(server, tokens)
    for bad in ("not base64!", "AAA"):
        assert _post(server, "/api/audio", {"pcm16_b64": bad, "rate": 16000}, cookie)[:2] == (
            400, {"error": "audio is not base64"}), bad


def test_audio_busy_429(tmp_path):
    from dragonos.desk.devices import DeviceRegistry as Registry

    store = Store(tmp_path / "store")
    inside, go = threading.Event(), threading.Event()

    class Slow:
        def transcribe(self, pcm, rate):
            inside.set()
            go.wait(5)
            return "hello"

    hub, lock = EventHub(), threading.Lock()
    cfg = Config(store=store.root, port=0)
    engine = VoiceEngine(store, hub, cfg.voice, desk_lock=lock, transcriber=Slow())
    devices = Registry(None)
    token = devices.add("tv", "tv")
    server = make_server(store, cfg, devices=devices, engine=engine)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        cookie = _hello(server, {"token": token, "device": "tv", "mode": "tv"})
        first = {}
        t = threading.Thread(target=lambda: first.update(r=_post(server, "/api/audio",
                                                                 {"pcm16_b64": "AAAA", "rate": 16000},
                                                                 cookie)[:2]), daemon=True)
        t.start()
        assert inside.wait(5)
        assert _post(server, "/api/audio", {"pcm16_b64": "AAAA", "rate": 16000}, cookie)[:2] == (
            429, {"error": "busy"})
        go.set()
        t.join(5)
        assert first["r"] == (200, {"route": "note", "text": "hello"})
    finally:
        go.set()
        server.shutdown()
        engine.close()
        hub.close()
        server.server_close()
        thread.join(timeout=5)
        store.close()


def test_utterance_answer_end_to_end(desk):
    server, store, tokens = desk
    cookie = _tv(server, tokens)
    sse = SSE(server, cookie)
    try:
        frames = sse.frames(_has("queue"))
        q = next(f for f in frames if f["type"] == "question")
        qid, seq = q["question"]["id"], q["show_seq"]
        assert _post(server, "/api/seen", {"shown_id": qid, "show_seq": seq}, cookie)[:2] == (200, {"ok": True})
        assert _post(server, "/api/utterance", {"text": "ship it 1", "shown_id": qid, "show_seq": seq},
                     cookie)[:2] == (200, {"route": "answer"})
        frames = sse.frames(_has("say", text="Done."))
        assert any(f["type"] == "say" and f["text"] == "Done." for f in frames)
        assert store.get(qid).state == "needs-owner"                          # held for undo
    finally:
        sse.close()
    server.engine.close()                                                     # shutdown commits it
    assert store.get(qid).state == "done"


def test_utterance_endpoint_not_under_desk_lock(desk):
    server, _, tokens = desk
    cookie = _tv(server, tokens)
    done = {}

    def call():
        done["reply"] = _post(server, "/api/utterance", {"text": "help"}, cookie)[:2]

    with server.desk_lock:
        t = threading.Thread(target=call, daemon=True)
        t.start()
        t.join(timeout=2)
        assert not t.is_alive()
    assert done == {"reply": (200, {"route": "help"})}


# --- Task 9: voice.whisper_model "none" turns the audio route off ---------------------------------------------

@pytest.fixture
def desk_audio_off(tmp_path):
    from dataclasses import replace
    store = Store(tmp_path / "store")
    devices = DeviceRegistry(None)
    tokens = {"tv": devices.add("tv", "tv")}
    cfg = Config(store=store.root, port=0)
    cfg = replace(cfg, voice=replace(cfg.voice, whisper_model="none"))
    server = make_server(store, cfg, devices=devices)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield server, tokens
    finally:
        server.shutdown()
        server.engine.close()
        server.hub.close()
        server.server_close()
        thread.join(timeout=5)
        store.close()


def test_audio_route_off_when_none(desk_audio_off):
    server, tokens = desk_audio_off
    status, data, cookie = _post(server, "/api/hello", {"token": tokens["tv"], "device": "tv", "mode": "tv"})
    assert status == 200 and data["audio"] is False
    cookie = cookie.split(";", 1)[0]
    assert _raw_post(server, "/api/audio", json.dumps({"pcm16_b64": PCM_200K, "rate": 16000}).encode(),
                     cookie) == (404, {"error": "audio is off"})
    assert _post(server, "/api/utterance", {"text": "help"}, cookie)[:2] == (200, {"route": "help"})


def test_hello_says_audio_true_by_default(desk):
    server, _, tokens = desk
    status, data, _ = _post(server, "/api/hello", {"token": tokens["tv"], "device": "tv", "mode": "tv"})
    assert status == 200 and data["audio"] is True
