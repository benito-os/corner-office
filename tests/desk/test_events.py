"""EventHub unit tests: rings, replay, resync, stream caps and the bus bridge (no sockets)."""
from __future__ import annotations

import json
import time

import pytest

from dragonos.desk import events
from dragonos.desk.events import (CLOSED, MAX_STREAMS, RING, EventHub, HubFull, change_frame,
                                  format_sse)
from dragonos.desk.sessions import Session
from dragonos.store.events import Event
from dragonos.store.items import Item
from dragonos.store.store import Store


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _session(sid: str, mode: str = "desk") -> Session:
    return Session(id=sid, device=f"dev-{sid}", kind="desk", mode=mode, created=0.0,
                   seen_at=0.0)


def _drain(stream) -> list:
    out = []
    while True:
        got = stream.get(0)
        if got is None or got is CLOSED:
            return out
        out.append(got)


@pytest.fixture
def store(store_root):
    s = Store(store_root)
    yield s
    s.close()


def test_format_sse_and_change_frame():
    assert format_sse(7, {"type": "notice", "text": "héllo"}) == \
        'id: 7\ndata: {"type":"notice","text":"héllo"}\n\n'.encode("utf-8")
    e = Event(3, "ts", "item", "A-1", {"state": "done", "kind": "ask"})
    assert change_frame(e) == {"type": "change", "kind": "item", "key": "A-1", "state": "done"}
    assert change_frame(Event(0, "ts", "brief", "2026-10-29"))["state"] is None


def test_send_numbers_frames_and_rings():
    hub = EventHub()
    a, b = _session("a"), _session("b")
    sa = hub.attach(a, None)
    sb = hub.attach(b, None)
    ids = []
    for n in range(RING + 20):
        ids.append(hub.send("a" if n % 2 else "b", {"type": "notice", "text": str(n)}))
    assert ids == sorted(ids) and len(set(ids)) == len(ids)
    got_a = _drain(sa)
    assert [f["text"] for _, f in got_a] == [str(n) for n in range(RING + 20) if n % 2]
    assert [i for i, _ in got_a] == [i for n, i in enumerate(ids) if n % 2]
    assert len(_drain(sb)) == (RING + 20) // 2
    # The ring keeps the last RING frames of a session.
    for n in range(RING + 5):
        hub.send("a", {"type": "notice", "text": f"x{n}"})
    assert len(hub._rings["a"]) == RING
    hub.close()


def test_replay_after_last_event_id():
    hub = EventHub()
    calls = []
    hub.add_listener(on_attach=lambda s, resync: calls.append((s.id, resync)))
    s = _session("a")
    first = hub.attach(s, None)
    assert calls == [("a", True)]
    ids = [hub.send("a", {"type": "notice", "text": str(n)}) for n in range(8)]
    hub.detach(first)
    again = hub.attach(s, ids[3])
    assert calls[-1] == ("a", False)
    assert [i for i, _ in _drain(again)] == ids[4:]
    hub.close()


def test_gap_beyond_ring_resyncs():
    hub = EventHub()
    calls = []
    hub.add_listener(on_attach=lambda s, resync: calls.append(resync))
    s = _session("a")
    hub.detach(hub.attach(s, None))
    ids = [hub.send("a", {"type": "notice", "text": str(n)}) for n in range(RING + 10)]
    again = hub.attach(s, ids[2])   # fell out of the ring
    assert calls == [True, True]
    assert _drain(again) == []
    hub.close()


def test_old_say_not_replayed():
    clock = Clock()
    hub = EventHub(clock=clock)
    s = _session("a")
    hub.detach(hub.attach(s, None))
    mark = hub.send("a", {"type": "notice", "text": "mark"})
    hub.send("a", {"type": "say", "text": "old", "wav_b64": ""})
    hub.send("a", {"type": "notice", "text": "old notice"})
    clock.now += 11.0
    hub.send("a", {"type": "say", "text": "new", "wav_b64": ""})
    again = hub.attach(s, mark)
    assert [f["text"] for _, f in _drain(again)] == ["old notice", "new"]
    hub.close()


def test_second_attach_closes_first():
    # tv sessions only: the TV's engine state is per connection.
    hub = EventHub()
    detached = []
    hub.add_listener(on_detach=lambda s: detached.append(s.id))
    s = _session("a", mode="tv")
    first = hub.attach(s, None)
    second = hub.attach(s, None)
    assert first.get(0) is CLOSED
    hub.send("a", {"type": "notice", "text": "x"})
    assert second.get(0)[1]["text"] == "x"
    hub.detach(first)   # a stale detach must not drop the live stream
    assert detached == []
    hub.send("a", {"type": "notice", "text": "y"})
    assert second.get(0)[1]["text"] == "y"
    hub.detach(second)
    assert detached == ["a"]
    hub.close()


def test_max_streams():
    hub = EventHub()
    streams = [hub.attach(_session(str(n)), None) for n in range(MAX_STREAMS - 1)]
    with pytest.raises(HubFull):
        hub.attach(_session("eighth"), None)      # the last slot is a tv's
    hub.detach(streams[1])
    hub.attach(_session("eighth"), None)
    hub.close()
    # A tv re-attach replaces its stream, so it does not count twice.
    hub = EventHub()
    hub.attach(_session("tv", mode="tv"), None)
    for n in range(MAX_STREAMS - 1):
        hub.attach(_session(str(n)), None)
    hub.attach(_session("tv", mode="tv"), None)
    # A second desk tab sharing a session cookie is a stream of its own.
    with pytest.raises(HubFull):
        hub.attach(_session("0"), None)
    hub.close()


def test_one_stream_slot_is_kept_for_a_tv():
    """Final review M7: desk and phone streams stop at MAX_STREAMS - 1; a tv may take the last one."""
    hub = EventHub()
    for n in range(MAX_STREAMS - 1):
        hub.attach(_session(str(n), mode="phone" if n % 2 else "desk"), None)
    with pytest.raises(HubFull):
        hub.attach(_session("tab"), None)
    with pytest.raises(HubFull):
        hub.attach(_session("phone", mode="phone"), None)
    hub.attach(_session("tv", mode="tv"), None)
    with pytest.raises(HubFull):
        hub.attach(_session("tv-2", mode="tv"), None)   # the pool is full now, tv or not
    hub.close()


def test_frame_ids_start_from_the_wall_clock():
    """Final review M2: a new process's ids start past any id an old process handed out."""
    before = int(time.time() * 1000)
    first = EventHub().send("a", {"type": "notice", "text": "x"})
    assert first > before
    hub = EventHub(first_id=41)
    assert hub.send("a", {"type": "notice", "text": "x"}) == 42


def test_desk_session_holds_several_streams():
    # Two tabs in one browser share the cookie: both streams stay open and get every frame.
    hub = EventHub()
    detached = []
    hub.add_listener(on_detach=lambda s: detached.append(s.id))
    s = _session("a")
    first, second = hub.attach(s, None), hub.attach(s, None)
    hub.broadcast({"type": "change", "kind": "item", "key": "K", "state": "done"})
    hub.send("a", {"type": "notice", "text": "x"})
    for stream in (first, second):
        assert [f.get("key", f.get("text")) for _, f in _drain(stream)] == ["K", "x"]
    hub.detach(first)
    assert first.get(0) is CLOSED and detached == ["a"]
    hub.send("a", {"type": "notice", "text": "y"})
    assert second.get(0)[1]["text"] == "y"
    hub.forget("a")
    assert second.get(0) is CLOSED
    hub.close()


def test_broadcast_reaches_every_session_and_close_ends_streams():
    hub = EventHub()
    sa, sb = hub.attach(_session("a"), None), hub.attach(_session("b"), None)
    hub.broadcast({"type": "change", "kind": "item", "key": "K", "state": "done"})
    assert _drain(sa)[0][1]["key"] == "K" and _drain(sb)[0][1]["key"] == "K"
    hub.forget("a")
    assert sa.get(0) is CLOSED and "a" not in hub._rings
    hub.close()
    assert sb.get(0) is CLOSED


def test_bus_events_become_change_frames(store):
    hub = EventHub()
    seen = []
    hub.add_listener(on_store_event=seen.append)
    hub.bind_bus(store.bus)
    try:
        stream = hub.attach(_session("a"), None)
        store.save(Item(id="E-1", kind="ask", state="needs-owner", title="one"))
        store.transition("E-1", "done", by="owner")
        frames = []
        deadline = time.monotonic() + 5
        while len(frames) < 2 and time.monotonic() < deadline:
            got = stream.get(0.2)
            if got not in (None, CLOSED):
                frames.append(got[1])
        assert frames == [
            {"type": "change", "kind": "item", "key": "E-1", "state": "needs-owner"},
            {"type": "change", "kind": "item", "key": "E-1", "state": "done"},
        ]
        assert [e.key for e in seen] == ["E-1", "E-1"]
    finally:
        hub.close()
    assert not hub._bus_thread.is_alive()


def test_constants():
    assert (events.RING, events.KEEPALIVE_S, events.MAX_STREAMS, events.SAY_REPLAY_S) == \
        (100, 15.0, 8, 10.0)
    assert json.loads(format_sse(1, {"a": 1}).split(b"data: ")[1])["a"] == 1
