"""TV mode end to end over HTTP: Plan 4's Review Focus 1-5 re-expressed against the one page's endpoints.

Each test runs a real desk (``make_server`` on port 0, never 8780) with a tv device in an in-memory registry,
a caller-built ``VoiceEngine`` (fake clock, inline executor, so frames are sent in order and the 20 s undo
window is moved by hand) and the store bus bound to the hub, as ``serve`` does. The TV is played by plain
HTTP: ``POST /api/hello`` for the cookie, ``GET /api/events`` read line by line, the voice POSTs.

Plan 4 Review Focus, then and now:
1. desk down at poll time -> the stream drops and the item is answered on the desk meanwhile; the reconnect
   (no Last-Event-ID) gets a fresh queue without it.
2. answered on the desk while on screen -> withdrawn (next question, or wipe + black); words said for the
   old card change nothing; one ledger answer.
3. reopened on the desk (new ``updated``) -> shows again although the TV answered it this run.
4. card-only approval -> said so, noted, set aside; never committed, not even after the undo window.
5. queue_paths + dragonos_url both configured -> gone (one store); what is left of it: the writer and the
   watcher publish the same seq and no queue frame lists an id twice.
"""
from __future__ import annotations

import http.client
import json
import socket
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

import dragonos.store.store as store_mod
from dragonos.config import Config, VoiceConfig
from dragonos.desk.devices import DeviceRegistry
from dragonos.desk.events import EventHub
from dragonos.desk.server import make_server
from dragonos.store.events import DataVersionWatcher
from dragonos.store.items import Item, Option
from dragonos.store.store import Store
from dragonos.voice.engine import VoiceEngine
from dragonos.voice.say import SAY_ALREADY_ANSWERED, SAY_CARD_KEPT, SAY_CHANGED, UNDO_S
from dragonos.voice.speech import FakeSpeaker
from tests.conftest import Login

TIMEOUT = 5


# --- harness ---------------------------------------------------------------------------------------------

class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class InlineExecutor:
    """Synthesis runs in the caller: the engine sends in order, at once (sync mode)."""

    def submit(self, fn, *args, **kwargs):
        from concurrent.futures import Future
        f: Future = Future()
        try:
            f.set_result(fn(*args, **kwargs))
        except Exception as e:  # noqa: BLE001
            f.set_exception(e)
        return f

    def shutdown(self, wait=True, cancel_futures=False):
        pass


class Desk:
    """A running desk with a tv device; ``store`` is written as the desk (or an import) would."""

    def __init__(self, tmp_path, seed: list[Item], watcher: bool = False):
        self.store = Store(tmp_path / "store")
        for item in seed:
            self.store.save(item)
        self.clock = FakeClock()
        self.hub = EventHub()
        self.hub.bind_bus(self.store.bus)
        lock = threading.Lock()
        cfg = Config(store=self.store.root, port=0)
        self.engine = VoiceEngine(self.store, self.hub, VoiceConfig(), desk_lock=lock, clock=self.clock,
                                  wallclock=lambda: datetime(2026, 10, 29, 12, 0), executor=InlineExecutor(),
                                  speaker=FakeSpeaker())
        devices = DeviceRegistry(None)
        self.token = devices.add("tv", "tv")
        self._login = Login(install=False)   # desk sessions; explicit Cookie headers only
        self.server = make_server(self.store, cfg, devices=devices, engine=self.engine)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05},
                                       daemon=True)
        self.thread.start()
        self.watcher = None
        if watcher:
            self.watcher = DataVersionWatcher(self.store, interval=0.02)
            self.watcher.start()

    def close(self) -> None:
        if self.watcher is not None:
            self.watcher.stop()
        self.server.shutdown()
        self.engine.close()
        self.hub.close()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.store.close()

    # -- HTTP --
    def conn(self) -> http.client.HTTPConnection:
        host, port = self.server.server_address[:2]
        return http.client.HTTPConnection(host, port, timeout=TIMEOUT)

    def post(self, path: str, body: dict, cookie: str | None = None):
        conn = self.conn()
        headers = {"Content-Type": "application/json"}
        if cookie:
            headers["Cookie"] = cookie
        conn.request("POST", path, json.dumps(body).encode("utf-8"), headers)
        r = conn.getresponse()
        data = json.loads(r.read().decode("utf-8"))
        cookie_out = r.getheader("Set-Cookie")
        conn.close()
        return r.status, data, cookie_out

    def get(self, path: str, cookie: str | None = None):
        conn = self.conn()
        conn.request("GET", path, headers={"Cookie": cookie} if cookie else {})
        r = conn.getresponse()
        data = json.loads(r.read().decode("utf-8"))
        conn.close()
        return r.status, data

    def hello_tv(self) -> str:
        status, data, cookie = self.post("/api/hello", {"token": self.token, "device": "tv", "mode": "tv"})
        assert status == 200, data
        return cookie.split(";", 1)[0]

    def hello_desk(self) -> str:
        return self._login(self.server, "desk")

    def answer_on_desk(self, item_id: str, option_id: str = "approve") -> None:
        status, data, _ = self.post(f"/api/items/{item_id}/answer", {"option_id": option_id},
                                    self.hello_desk())
        assert status == 200, data

    def wait_gone(self, item_id: str) -> None:
        """Until the engine's queue has dropped ``item_id`` (store events arrive on the hub's bus thread)."""
        deadline = time.monotonic() + TIMEOUT
        while any(q.id == item_id for q in self.engine.visible("tv")):
            assert time.monotonic() < deadline, f"{item_id} still queued"
            time.sleep(0.01)

    def after_undo_window(self) -> None:
        """The fake clock past the 20 s hold, then the engine's tick (serve runs it every second)."""
        self.clock.now += UNDO_S + 1
        self.engine.tick()


class SSE:
    """An open ``GET /api/events``: frames read line by line, ``id:`` kept on each as ``_id``."""

    def __init__(self, desk: Desk, cookie: str, last_event_id: int | None = None):
        self.conn = desk.conn()
        headers = {"Cookie": cookie}
        if last_event_id is not None:
            headers["Last-Event-ID"] = str(last_event_id)
        self.conn.request("GET", "/api/events", headers=headers)
        self.sock = self.conn.sock          # the response keeps reading it; the connection lets go of it
        self.r = self.conn.getresponse()
        assert self.r.status == 200
        self.seen: list[dict] = []
        self._id: int | None = None

    def until(self, pred, limit: float = TIMEOUT) -> list[dict]:
        """Frames read until ``pred(frames read by this call)`` holds (or the time is up)."""
        out: list[dict] = []
        deadline = time.monotonic() + limit
        while not pred(out) and time.monotonic() < deadline:
            try:
                line = self.r.fp.readline()
            except (socket.timeout, TimeoutError):
                break
            if not line:
                break
            line = line.decode("utf-8").rstrip("\n")
            if line.startswith("id: "):
                self._id = int(line[4:])
            elif line.startswith("data: "):
                frame = json.loads(line[6:])
                frame["_id"] = self._id
                out.append(frame)
        self.seen.extend(out)
        return out

    def drain(self, seconds: float) -> None:
        """Read whatever arrives in the next ``seconds`` (the stream is not read again after this)."""
        self.sock.settimeout(seconds)
        self.until(lambda fs: False, limit=seconds)

    def close(self) -> None:
        self.conn.close()


def has(kind: str, **fields):
    return lambda frames: any(f.get("type") == kind and all(f.get(k) == v for k, v in fields.items())
                              for f in frames)


def last(frames: list[dict], kind: str) -> dict:
    return [f for f in frames if f.get("type") == kind][-1]


def queue_ids(frame: dict) -> list[str]:
    return [i["id"] for i in frame["items"]]


def says(frames: list[dict]) -> list[str]:
    return [f["text"] for f in frames if f.get("type") == "say"]


def task(iid: str, title: str) -> Item:
    return Item(id=iid, kind="task", state="needs-owner", title=title,
                options=[Option("approve", "Approve", True), Option("skip", "Skip")])


def answers(store: Store, iid: str) -> list[str]:
    """Ledger lines that record an answer (``desk: <option>`` or ``tv: <option>``)."""
    return [ln for ln in store.ledger_for(iid)
            if ln.rstrip().endswith((": approve", ": skip")) and ("desk: " in ln or "tv: " in ln)]


@pytest.fixture
def stamps(monkeypatch):
    """One second per store write, so every save and transition gets its own ``updated``."""
    stamp = {"t": datetime(2026, 10, 29, 12, 0, 0, tzinfo=timezone.utc)}

    def tick_now() -> str:
        stamp["t"] += timedelta(seconds=1)
        return stamp["t"].strftime("%Y-%m-%dT%H:%M:%SZ")

    monkeypatch.setattr(store_mod, "_now", tick_now)


@pytest.fixture
def make_desk(tmp_path, stamps):
    made: list[Desk] = []

    def build(seed: list[Item], **kw) -> Desk:
        d = Desk(tmp_path, seed, **kw)
        made.append(d)
        return d

    yield build
    for d in made:
        d.close()


def shown(frames: list[dict]) -> tuple[str, int]:
    q = last(frames, "question")
    return q["question"]["id"], q["show_seq"]


def read_to_end(desk: Desk, cookie: str, qid: str, seq: int) -> None:
    assert desk.post("/api/seen", {"shown_id": qid, "show_seq": seq}, cookie)[:2] == (200, {"ok": True})


# --- Review Focus 1 --------------------------------------------------------------------------------------

def test_stream_closed_then_resync(make_desk):
    """The TV's stream drops (desk restart, Wi-Fi); meanwhile the shown item is answered on the desk. The
    reconnect has no Last-Event-ID (a new page): it gets config, the next question and a queue without it."""
    desk = make_desk([task("T-1", "First thing"), task("T-2", "Second thing")])
    cookie = desk.hello_tv()
    sse = SSE(desk, cookie)
    frames = sse.until(has("queue"))
    first, _ = shown(frames)
    assert sorted(queue_ids(last(frames, "queue"))) == ["T-1", "T-2"]
    sse.close()

    desk.answer_on_desk(first)
    assert desk.store.get(first).state == "done"
    desk.wait_gone(first)                     # the store event reached the engine (bus thread) first

    sse = SSE(desk, cookie)
    try:
        frames = sse.until(has("queue"))
        kinds = [f["type"] for f in frames]
        assert "config" in kinds and kinds.index("config") < kinds.index("question")   # a fresh start
        other = "T-2" if first == "T-1" else "T-1"
        assert shown(frames)[0] == other
        assert queue_ids(last(frames, "queue")) == [other]
        assert all(first not in queue_ids(f) for f in frames if f["type"] == "queue")
    finally:
        sse.close()


# --- Review Focus 2 --------------------------------------------------------------------------------------

def test_withdraw_while_shown(make_desk):
    """The desk answers the item on the TV screen: the TV moves to the next question; when the last one goes
    the screen is wiped and goes black. Words said for a card that left get "screen changed" or "already
    answered", and each item has exactly one answer in the ledger (the desk's)."""
    desk = make_desk([task("T-1", "First thing"), task("T-2", "Second thing")])
    cookie = desk.hello_tv()
    sse = SSE(desk, cookie)
    try:
        first, seq1 = shown(sse.until(has("queue")))
        read_to_end(desk, cookie, first, seq1)
        second = "T-2" if first == "T-1" else "T-1"

        desk.answer_on_desk(first)
        frames = sse.until(has("question"))
        assert shown(frames)[0] == second
        route = desk.post("/api/utterance", {"text": "ship it 1", "shown_id": first, "show_seq": seq1},
                          cookie)[1]["route"]
        frames = sse.until(has("say"))
        assert route in ("changed", "gone")
        assert says(frames)[-1] in (SAY_CHANGED, SAY_ALREADY_ANSWERED)

        _, seq2 = shown(sse.seen)
        read_to_end(desk, cookie, second, seq2)
        desk.answer_on_desk(second)
        frames = sse.until(lambda fs: has("screen", state="black")(fs)
                           and any(f["type"] == "queue" and not f["items"] for f in fs))
        kinds = [f["type"] for f in frames]
        assert "wipe" in kinds and kinds.index("wipe") < kinds.index("screen")
        assert queue_ids(last(frames, "queue")) == []
        desk.post("/api/utterance", {"text": "ship it 1", "shown_id": second, "show_seq": seq2}, cookie)
        frames = sse.until(has("say"))
        assert says(frames)[-1] in (SAY_CHANGED, SAY_ALREADY_ANSWERED)
    finally:
        sse.close()
    desk.after_undo_window()
    for iid in (first, second):
        assert desk.store.get(iid).state == "done"
        assert [ln.rstrip().rsplit(" ", 2)[-2:] for ln in answers(desk.store, iid)] == [["desk:", "approve"]]


# --- Review Focus 3 --------------------------------------------------------------------------------------

def test_reopened_item_shows_again(make_desk):
    """The TV answers T-1 ("ship it 1", committed after the undo window); the desk reopens it (a new
    ``updated``): it is in the queue frame again, and the TV shows it."""
    desk = make_desk([task("T-1", "Only thing")])
    cookie = desk.hello_tv()
    sse = SSE(desk, cookie)
    try:
        qid, seq = shown(sse.until(has("queue")))
        assert qid == "T-1"
        read_to_end(desk, cookie, qid, seq)
        assert desk.post("/api/utterance", {"text": "ship it 1", "shown_id": qid, "show_seq": seq},
                         cookie)[:2] == (200, {"route": "answer"})
        frames = sse.until(has("queue"))
        assert says(frames)[0] == "Done." and queue_ids(last(frames, "queue")) == []
        desk.after_undo_window()
        done = desk.store.get("T-1")
        assert done.state == "done" and len(answers(desk.store, "T-1")) == 1
        sse.until(has("change", key="T-1", state="done"))

        desk.store.transition("T-1", "needs-owner", by="owner", note="reopened")
        assert desk.store.get("T-1").updated != done.updated
        frames = sse.until(lambda fs: any(f["type"] == "queue" and "T-1" in queue_ids(f) for f in fs))
        assert "T-1" in queue_ids(last(frames, "queue"))
        q = last(frames, "question")
        assert q["question"]["id"] == "T-1" and q["show_seq"] > seq
    finally:
        sse.close()


# --- Review Focus 4 --------------------------------------------------------------------------------------

def test_card_only_never_commits_over_http(make_desk):
    """A money approval: "ship it 1" is answered with the card-only line, noted on the item, set aside on
    this device (off the strip and the badge), and still needs the owner after the undo window."""
    money = Item(id="M-1", kind="approval", state="needs-owner", title="Raise the price", klass="money",
                 options=[Option("approve", "Approve", True), Option("skip", "Skip")])
    desk = make_desk([money])
    cookie = desk.hello_tv()
    sse = SSE(desk, cookie)
    try:
        qid, seq = shown(sse.until(has("queue")))
        assert qid == "M-1"
        read_to_end(desk, cookie, qid, seq)
        assert desk.post("/api/utterance", {"text": "ship it 1", "shown_id": qid, "show_seq": seq},
                         cookie)[:2] == (200, {"route": "card"})
        frames = sse.until(has("queue"))
        assert says(frames)[0] == SAY_CARD_KEPT.format(option="approve")
        assert queue_ids(last(frames, "queue")) == []
        assert desk.get(f"/badge?token={desk.token}")[1]["count"] == 0
    finally:
        sse.close()
    desk.after_undo_window()
    assert desk.store.get("M-1").state == "needs-owner"
    assert answers(desk.store, "M-1") == []
    assert any("tv: owner would choose Approve (needs card) · payload: Approve: " in ln for ln in desk.store.ledger_for("M-1"))
    status, items = desk.get("/api/items?state=needs-owner", desk.hello_desk())
    assert status == 200 and "M-1" in [i["id"] for i in (items["items"] if isinstance(items, dict) else items)]


# --- Review Focus 5 --------------------------------------------------------------------------------------

def test_no_double_listing(make_desk):
    """One store, two publishers: the writer publishes each commit and the DataVersionWatcher (as in serve)
    sees the same seq on its own connection. Every queue frame lists each id once, and the last one lists
    exactly what still needs the owner."""
    desk = make_desk([task("T-1", "First thing")], watcher=True)
    cookie = desk.hello_tv()
    sse = SSE(desk, cookie)
    try:
        sse.until(has("queue"))
        for iid, title in (("T-2", "Second thing"), ("T-3", "Third thing")):
            desk.store.save(task(iid, title))
        desk.store.save(task("T-2", "Second thing, edited"))
        desk.answer_on_desk("T-1")
        for event in desk.store.events_since(0):     # a late republish of every seq: delivered once at most
            desk.store.bus.publish(event)
        want = ["T-2", "T-3"]
        sse.until(lambda fs: any(f["type"] == "queue" and sorted(queue_ids(f)) == want for f in fs))
        sse.drain(0.5)                                # let the watcher's polls land too
        queues = [f for f in sse.seen if f["type"] == "queue"]
        assert len(queues) >= 3
        for f in queues:
            ids = queue_ids(f)
            assert len(ids) == len(set(ids)), ids
        assert sorted(queue_ids(queues[-1])) == want
        changes = [(f["key"], f["state"]) for f in sse.seen if f["type"] == "change"]
        assert changes.count(("T-1", "done")) == 1
    finally:
        sse.close()


# --- Plan 5c §10.3: the readable card over HTTP ------------------------------------------------------------

def ops1(tmp_path) -> Item:
    """The OPS-1 line of the garden-ops fixture, as the decision-queue adapter files it. The adapter reads a
    copy in ``tmp_path``: committing the answer projects into ``source_path``, never the committed fixture."""
    import shutil
    from pathlib import Path

    from dragonos.adapters.decision_queue import parse
    fixture = Path(__file__).parent.parent / "adapters" / "fixtures" / "garden-ops-decision-queue.md"
    path = tmp_path / fixture.name
    shutil.copyfile(fixture, path)
    return next(i for i in parse(path.read_text(encoding="utf-8"), source_path=str(path))
                if i.extra.get("queue_id") == "OPS-1" and i.state == "needs-owner")


def test_readable_card_details_and_numbered_answer(make_desk, tmp_path):
    """§10.3: the question frame carries why, meta and hint and no frame label, never the details; "details"
    (spoken and the chip's control) sends the raw body; "ship it 2" commits option 2 after the hold."""
    item = ops1(tmp_path)
    desk = make_desk([item])
    cookie = desk.hello_tv()
    sse = SSE(desk, cookie)
    try:
        frames = sse.until(has("queue"))
        frame = last(frames, "question")
        q = frame["question"]
        assert "label" not in frame and "details" not in q
        assert q["id"] == item.id and isinstance(q["why"], str)
        assert set(q["meta"]) >= {"project", "kind", "source_label", "age"}
        assert q["meta"]["source_label"] == "decision queue"
        assert q["hint"] == 'say "ship it" and the number · "later" puts it away · "help"'
        assert "4KPZ" not in json.dumps(frame)                   # the nonce is history, not the face
        qid, seq = q["id"], frame["show_seq"]

        assert desk.post("/api/utterance", {"text": "details", "shown_id": qid, "show_seq": seq},
                         cookie)[:2] == (200, {"route": "nav"})
        spoken = last(sse.until(has("details")), "details")
        assert "nonce: 4KPZ" in spoken["text"]
        assert desk.post("/api/control", {"action": "details"}, cookie)[:2] == (200, {"ok": True})
        assert last(sse.until(has("details")), "details")["text"] == spoken["text"]
        assert not any("details" in ln for ln in desk.store.ledger_for(qid))

        read_to_end(desk, cookie, qid, seq)
        assert desk.post("/api/utterance", {"text": "ship it 2", "shown_id": qid, "show_seq": seq},
                         cookie)[:2] == (200, {"route": "answer"})
        sse.until(has("queue"))
        assert desk.store.get(qid).state == "needs-owner"         # held for the undo window
    finally:
        sse.close()
    desk.after_undo_window()
    done = desk.store.get(item.id)
    assert done.state == "done" and done.answer["option_id"] == item.options[1].id


def test_laptop_permission_card_keeps_the_exact_command(make_desk):
    """§10.3: a laptop permission card still carries the exact tool input as the code artifact."""
    from tests.voice.laptop_items import laptop_item
    command = "git push origin plan/5c-readable --force-with-lease && echo 'done; really'"
    item = laptop_item("lq_1", "permission", command=command)
    desk = make_desk([item])
    cookie = desk.hello_tv()
    sse = SSE(desk, cookie)
    try:
        frame = last(sse.until(has("queue")), "question")
    finally:
        sse.close()
    q = frame["question"]
    assert q["id"] == "lq_1" and "label" not in frame and "details" not in q
    assert q["artifact"]["kind"] == "code" and q["artifact"]["text"] == desk.store.get("lq_1").body
    assert command in q["artifact"]["text"]
    assert q["meta"]["source_label"] and "hint" in q
