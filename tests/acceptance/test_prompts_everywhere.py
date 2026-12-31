"""Plan 4c Task 4 end to end: laptop prompts and lane prompts on the TV, the desk and the badge.

A real desk (``make_server`` on port 0, its default ``BridgeV1``), a caller-built ``VoiceEngine`` (fake clock
for the dwell, inline executor), the store bus bound to the hub as ``serve`` does, and a real bridge daemon
from Task 2 on port 0 posting the hook's question. One tv session and one desk session stream
``/api/events``; the TV is played by plain HTTP as in test_tv_mode.
"""
from __future__ import annotations

import json
import threading
import time
import urllib.request
from datetime import datetime

import pytest

from dragonos.bridge.daemon import BridgeConfig
from dragonos.bridge.daemon import make_server as make_daemon
from dragonos.config import Config, VoiceConfig
from dragonos.desk.devices import DeviceRegistry
from dragonos.desk.events import EventHub
from dragonos.desk.server import make_server
from dragonos.store.items import Item
from dragonos.store.store import Store
from dragonos.voice.engine import VoiceEngine
from dragonos.voice.say import SAY_DONE, SAY_LAPTOP_KEYBOARD
from dragonos.voice.speech import FakeSpeaker
from tests.acceptance.test_tv_mode import SSE, FakeClock, InlineExecutor, has, last, says
from tests.conftest import Login
from tests.voice.laptop_items import FakeRunner, permission_prompt

TIMEOUT = 10
SECRET = "daemon-secret-for-tests-0123456789abcdef"


class Desk:
    def __init__(self, tmp_path, runner=None):
        self.store = Store(tmp_path / "store")
        self.clock = FakeClock()
        self.hub = EventHub()
        self.hub.bind_bus(self.store.bus)
        lock = threading.Lock()
        self.runner = runner
        self.engine = VoiceEngine(self.store, self.hub, VoiceConfig(), desk_lock=lock, runner=runner,
                                  clock=self.clock, wallclock=lambda: datetime(2026, 10, 29, 12, 0),
                                  executor=InlineExecutor(), speaker=FakeSpeaker())
        devices = DeviceRegistry(None)
        self.tv_token = devices.add("tv", "tv")
        self.bridge_token = devices.add("laptop", "bridge")
        self._login = Login(install=False)   # desk sessions; explicit Cookie headers only
        self.server = make_server(self.store, Config(store=self.store.root, port=0), runner=runner,
                                  devices=devices, engine=self.engine)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05},
                                       daemon=True)
        self.thread.start()
        host, port = self.server.server_address[:2]
        self.base = f"http://{host}:{port}"
        self.daemon = self.daemon_thread = None
        self.streams: list[SSE] = []

    def conn(self):
        import http.client
        host, port = self.server.server_address[:2]
        return http.client.HTTPConnection(host, port, timeout=TIMEOUT)

    def start_daemon(self) -> None:
        self.daemon, _ = make_daemon(BridgeConfig(desk_url=self.base, token=self.bridge_token, port=0,
                                                  permission_wait=30, secret=SECRET))
        self.daemon_thread = threading.Thread(target=self.daemon.serve_forever, daemon=True)
        self.daemon_thread.start()

    def close(self) -> None:
        for s in self.streams:
            s.close()
        if self.daemon is not None:
            self.daemon.shutdown()
            self.daemon.server_close()
        self.server.bridge.close()
        self.server.shutdown()
        self.engine.close()
        self.hub.close()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.store.close()

    # -- HTTP --
    def request(self, method: str, path: str, body=None, cookie: str | None = None):
        conn = self.conn()
        headers = {"Content-Type": "application/json"} if body is not None else {}
        if cookie:
            headers["Cookie"] = cookie
        conn.request(method, path, json.dumps(body).encode("utf-8") if body is not None else None, headers)
        r = conn.getresponse()
        raw = r.read()
        set_cookie = r.getheader("Set-Cookie")
        conn.close()
        return r.status, (json.loads(raw) if raw else None), set_cookie

    def hello(self, mode: str) -> str:
        if mode != "tv":
            return self._login(self.server, "desk", mode)
        body = {"token": self.tv_token, "device": "tv", "mode": "tv"}
        status, data, cookie = self.request("POST", "/api/hello", body)
        assert status == 200, data
        return cookie.split(";", 1)[0]

    def stream(self, cookie: str) -> SSE:
        s = SSE(self, cookie)
        self.streams.append(s)
        return s

    def badge(self) -> dict:
        with urllib.request.urlopen(f"{self.base}/badge?token={self.tv_token}", timeout=TIMEOUT) as r:
            return json.loads(r.read())

    def hook(self, payload: dict, out: dict) -> threading.Thread:
        port = self.daemon.server_address[1]

        def run():
            req = urllib.request.Request(f"http://127.0.0.1:{port}/hook", data=json.dumps(payload).encode(),
                                         method="POST", headers={"Content-Type": "application/json",
                                                                 "X-DragonOS-Daemon": SECRET})
            with urllib.request.urlopen(req, timeout=60) as r:
                out["hook"] = (r.status, json.loads(r.read() or b"null"))
        t = threading.Thread(target=run)
        t.start()
        return t


@pytest.fixture
def make_desk(tmp_path):
    made: list[Desk] = []

    def build(**kw) -> Desk:
        d = Desk(tmp_path, **kw)
        made.append(d)
        return d

    yield build
    for d in made:
        d.close()


def _tv_and_desk(d: Desk):
    tv_cookie, desk_cookie = d.hello("tv"), d.hello("desk")
    tv = d.stream(tv_cookie)
    tv.until(has("config"))
    desk_stream = d.stream(desk_cookie)
    deadline = time.monotonic() + TIMEOUT
    while len(d.hub.live_sessions()) < 2:
        assert time.monotonic() < deadline, "streams never attached"
        time.sleep(0.01)
    return tv, tv_cookie, desk_stream, desk_cookie


def _permission(tmp_path, command: str) -> dict:
    return {"hook_event_name": "PermissionRequest", "session_id": "s-9", "cwd": str(tmp_path),
            "tool_name": "Bash", "tool_input": {"command": command}}


def _filed(d: Desk) -> Item:
    deadline = time.monotonic() + TIMEOUT
    while not d.store.list_items(state="needs-owner"):
        assert time.monotonic() < deadline, "question never filed"
        time.sleep(0.05)
    [item] = d.store.list_items(state="needs-owner")
    return item


def _say(d: Desk, cookie: str, text: str, frame: dict) -> str:
    status, data, _ = d.request("POST", "/api/utterance", {"text": text, "shown_id": frame["question"]["id"],
                                                           "show_seq": frame["show_seq"]}, cookie)
    assert status == 200, data
    return data["route"]


def _seen(d: Desk, cookie: str, frame: dict) -> None:
    status, data, _ = d.request("POST", "/api/seen", {"shown_id": frame["question"]["id"],
                                                      "show_seq": frame["show_seq"]}, cookie)
    assert status == 200, data


def _star(d: Desk, cookie: str, tv: SSE) -> dict:
    """Open the owner session (star): the card is re-sent and its dwell clock starts now."""
    status, data, _ = d.request("POST", "/api/control", {"action": "star"}, cookie)
    assert status == 200, data
    return last(tv.until(has("question")), "question")


def test_safe_bash_prompt_on_desk_tv_and_badge(make_desk, tmp_path):
    d = make_desk()
    d.start_daemon()
    tv, tv_cookie, _, _ = _tv_and_desk(d)
    out: dict = {}
    t = d.hook(_permission(tmp_path, "touch smoke.txt"), out)
    item = _filed(d)
    assert item.source == "laptop" and item.extra["voice_allowable"] is True
    status, listed, _ = d.request("GET", "/api/items", cookie=tv_cookie)   # R2: a tv session reads the bands
    assert status == 200 and [i["id"] for i in listed] == [item.id] and listed[0]["needs_you"]
    frame = last(tv.until(has("question")), "question")
    assert frame["question"]["id"] == item.id and frame["question"]["kind"] == "permission"
    assert [o["id"] for o in frame["question"]["options"]] == ["allow", "deny"]
    assert frame["question"]["artifact"] == {"kind": "code", "ref": "", "text": "touch smoke.txt"}
    assert d.badge()["count"] == 1
    frame = _star(d, tv_cookie, tv)
    _seen(d, tv_cookie, frame)
    d.clock.now += 2
    assert _say(d, tv_cookie, "ship it allow", frame) == "answer"
    t.join(40)
    status, body = out["hook"]
    assert status == 200 and body["hookSpecificOutput"]["decision"] == {"behavior": "allow"}
    tv.until(has("say", text=SAY_DONE))
    assert SAY_DONE in says(tv.seen)
    assert d.store.ledger_for(item.id)[-1].endswith("tv: allow")


def test_risky_tool_deny_only_on_tv_allow_by_tap(make_desk, tmp_path):
    d = make_desk()
    d.start_daemon()
    tv, tv_cookie, _, desk_cookie = _tv_and_desk(d)
    out: dict = {}
    t = d.hook(_permission(tmp_path, "whoami"), out)
    item = _filed(d)
    frame = last(tv.until(has("question")), "question")
    assert [o["id"] for o in frame["question"]["options"]] == ["deny"]
    frame = _star(d, tv_cookie, tv)
    d.clock.now += 2
    assert _say(d, tv_cookie, "ship it allow", frame) == "laptop_text"
    tv.until(has("say", text=SAY_LAPTOP_KEYBOARD))
    assert SAY_LAPTOP_KEYBOARD in says(tv.seen)
    # the TV's own cookie cannot allow it through the desk endpoint either
    status, data, _ = d.request("POST", f"/api/items/{item.id}/answer", {"option_id": "allow"}, tv_cookie)
    assert (status, data) == (403, {"error": "allow needs the keyboard"})
    status, data, _ = d.request("POST", f"/api/items/{item.id}/answer", {"option_id": "allow"}, desk_cookie)
    assert status == 200, data
    t.join(40)
    status, body = out["hook"]
    assert status == 200 and body["hookSpecificOutput"]["decision"] == {"behavior": "allow"}
    assert d.store.ledger_for(item.id)[-1].endswith("desk: allow")


def test_lane_prompt_on_tv_and_desk(make_desk, tmp_path):
    runner = FakeRunner()
    d = make_desk(runner=runner)
    d.store.save(Item(id="T-1", kind="task", state="in-progress", title="Write the smoke test"))
    runner.add("T-1", tmp_path.as_posix(), permission_prompt("p1", tool_input={"command": "touch smoke.txt"}))
    d.engine.refresh()
    tv, tv_cookie, _, _ = _tv_and_desk(d)
    status, view, _ = d.request("GET", "/api/items/T-1/lane", cookie=tv_cookie)
    assert status == 200 and view["lane"]["pending"]["id"] == "p1"
    status, listed, _ = d.request("GET", "/api/items", cookie=tv_cookie)
    assert [i["needs_you"] for i in listed if i["id"] == "T-1"] == [True]
    frames = tv.until(lambda fs: has("question")(fs) and has("queue")(fs))   # the strip follows the card
    frame = last(frames, "question")
    assert frame["question"]["id"] == "lane:T-1:p1" and "label" not in frame        # 5c B7: meta instead
    assert frame["question"]["meta"]["source_label"] == "lane"
    assert last(frames, "queue")["items"][0]["label"] == "LANE"
    frame = _star(d, tv_cookie, tv)
    _seen(d, tv_cookie, frame)
    d.clock.now += 2
    assert _say(d, tv_cookie, "ship it allow", frame) == "answer"
    assert runner.replies == [("T-1", "p1", {"answers": None, "decision": "allow", "text": ""})]
    assert d.store.ledger_for("T-1")[-1].endswith("tv: lane allow")
