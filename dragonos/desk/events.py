"""The desk's event hub: per-session frame rings and live streams behind ``GET /api/events``.

Every frame gets a global id (the SSE ``id:``). ``send`` appends a frame to one session's
ring (the last ``RING``) and puts it on that session's live stream; ``broadcast`` does the
same for every session the hub knows. A reconnect with ``Last-Event-ID`` replays the ring
after that id (``say`` frames only while fresh); when the id fell out of the ring the
``on_attach`` listeners resend the state (``resync=True``). ``bind_bus`` turns every store
event into a ``change`` frame, a hint that makes pages reload.

A tv-mode session holds one stream (its engine state is per connection: a second attach
closes the first). Desk and phone sessions may hold several, one per tab sharing the
browser's cookie; each counts toward MAX_STREAMS and each gets every frame. Desk and phone
streams stop at MAX_STREAMS - 1, so a TV always finds a slot.

Frame ids start from the wall clock in milliseconds, so a ``Last-Event-ID`` from an earlier
serve process never names a frame in this one's rings.

Thread frames (``type: "thread"``, v0.13.0 G4) go to the desk sessions watching a session (``send_to``);
only their ``card``, ``done`` and ``state`` kinds enter the ring, the rest (deltas, text, tool lines, answers)
reach live streams only. A reconnect whose ``Last-Event-ID`` names such an unringed frame of this process
still replays the ring after it, unless a ringed frame after it fell out of the ring (then: resync).
"""
from __future__ import annotations

import collections
import json
import logging
import queue
import threading
import time
from typing import Callable

from dragonos.desk.sessions import Session

RING = 100             # frames kept per session for a replay
KEEPALIVE_S = 15.0     # seconds between ": keepalive" comments on an idle stream
CLOSE_CHECK_S = 1.0    # an idle stream wakes this often to see whether its client closed (frees the slot)
MAX_STREAMS = 8        # live streams at once; one more is 503
TV_RESERVED = 1        # of those, kept for tv sessions: desk and phone stop at MAX_STREAMS - 1
SAY_REPLAY_S = 10.0    # a say frame older than this is not replayed
SINGLE_STREAM_MODES = ("tv",)   # modes whose second attach closes the first
RINGED_THREAD_KINDS = ("card", "done", "state")   # the thread frames a reconnect replays
log = logging.getLogger("dragonos.desk")


class _Closed:
    def __repr__(self) -> str:
        return "CLOSED"


CLOSED = _Closed()     # Stream.get's answer once the stream is closed


class HubFull(Exception):
    """MAX_STREAMS streams are live already."""


def format_sse(frame_id: int, frame: dict) -> bytes:
    data = json.dumps(frame, separators=(",", ":"), ensure_ascii=False, default=str)
    return f"id: {frame_id}\ndata: {data}\n\n".encode("utf-8")


def ringed(frame: dict) -> bool:
    """False for a thread frame other than ``card``, ``done`` and ``state``: it reaches live streams only."""
    return frame.get("type") != "thread" or frame.get("kind") in RINGED_THREAD_KINDS


def change_frame(event) -> dict:
    return {"type": "change", "kind": event.kind, "key": event.key,
            "state": event.payload.get("state")}


class Stream:
    """One live ``/api/events`` response's frames. A stream more than RING frames behind
    is closed; its page reconnects and replays (or resyncs)."""

    def __init__(self, session: Session):
        self.session = session
        self._cond = threading.Condition()
        self._frames: collections.deque = collections.deque()
        self._closed = False

    def put(self, frame_id: int, frame: dict) -> None:
        with self._cond:
            if self._closed:
                return
            if len(self._frames) >= RING:
                self._frames.clear()
                self._closed = True
            else:
                self._frames.append((frame_id, frame))
            self._cond.notify_all()

    def close(self) -> None:
        with self._cond:
            self._frames.clear()
            self._closed = True
            self._cond.notify_all()

    def get(self, timeout: float | None):
        """The next ``(id, frame)``, None after ``timeout`` seconds, or CLOSED."""
        with self._cond:
            if not self._frames and not self._closed and timeout:
                self._cond.wait(timeout)
            if self._frames:
                return self._frames.popleft()
            return CLOSED if self._closed else None


class EventHub:
    def __init__(self, clock: Callable[[], float] = time.monotonic, first_id: int | None = None):
        """``first_id`` (tests) is the id before the first frame's; by default the wall clock in ms."""
        self.clock = clock
        self._lock = threading.Lock()
        self._next_id = int(time.time() * 1000) if first_id is None else first_id
        self._rings: dict[str, collections.deque] = {}   # session id -> (id, at, frame)
        self._streams: dict[str, list[Stream]] = {}   # session id -> its live streams
        self._low: dict[str, int] = {}       # session id -> the first frame id its ring could hold
        self._evicted: dict[str, int] = {}   # session id -> the id of the last frame that fell out of its ring
        self._listeners: list[tuple] = []
        self._bus = None
        self._bus_queue: queue.Queue | None = None
        self._bus_thread: threading.Thread | None = None
        self._stop = threading.Event()

    # -- frames ---------------------------------------------------------
    def _ring(self, session_id: str) -> collections.deque:
        """This session's ring, made on first use; the caller holds ``_lock``."""
        ring = self._rings.get(session_id)
        if ring is None:
            ring = self._rings[session_id] = collections.deque(maxlen=RING)
            self._low[session_id] = self._next_id + 1
        return ring

    def _deliver(self, session_id: str, frame: dict) -> int:
        """Number, ring (unless ``ringed`` says no) and stream one frame; the caller holds ``_lock``."""
        self._next_id += 1
        frame_id = self._next_id
        ring = self._ring(session_id)
        if ringed(frame):
            if ring.maxlen is not None and len(ring) >= ring.maxlen:
                self._evicted[session_id] = ring[0][0]
            ring.append((frame_id, self.clock(), frame))
        for stream in self._streams.get(session_id, ()):
            stream.put(frame_id, frame)
        return frame_id

    def send(self, session_id: str, frame: dict) -> int:
        with self._lock:
            return self._deliver(session_id, frame)

    def send_to(self, session_ids, frame: dict) -> list[int]:
        """``send`` to each of ``session_ids`` (a thread's watchers); one frame id each."""
        with self._lock:
            return [self._deliver(session_id, frame) for session_id in session_ids]

    def broadcast(self, frame: dict) -> None:
        with self._lock:
            for session_id in list(self._rings.keys() | self._streams.keys()):
                self._deliver(session_id, frame)

    # -- streams --------------------------------------------------------
    def attach(self, session: Session, last_event_id: int | None) -> Stream:
        with self._lock:
            mine = self._streams.get(session.id, [])
            replaced = mine if session.mode in SINGLE_STREAM_MODES else []
            live = sum(map(len, self._streams.values())) - len(replaced)
            if session.mode not in SINGLE_STREAM_MODES:
                tv_live = sum(len(v) for v in self._streams.values()
                              if v and v[0].session.mode in SINGLE_STREAM_MODES)
                if live - tv_live >= MAX_STREAMS - TV_RESERVED:
                    raise HubFull()
            if live >= MAX_STREAMS:
                raise HubFull()
            for old in replaced:
                old.close()   # one stream per tv session: the newer page wins
            stream = Stream(session)
            self._streams[session.id] = [s for s in mine if s not in replaced] + [stream]
            ring = self._ring(session.id)
            replay = last_event_id is not None and (
                any(i == last_event_id for i, _, _ in ring)
                or (self._low[session.id] <= last_event_id <= self._next_id
                    and last_event_id >= self._evicted.get(session.id, 0)))
            if replay:
                now = self.clock()
                for frame_id, at, frame in ring:
                    if frame_id <= last_event_id:
                        continue
                    if frame.get("type") == "say" and now - at > SAY_REPLAY_S:
                        continue
                    stream.put(frame_id, frame)
        self._fire(0, session, resync=not replay)
        return stream

    def detach(self, stream: Stream) -> None:
        sid = stream.session.id
        with self._lock:
            mine = self._streams.get(sid, [])
            current = stream in mine
            if current:
                mine.remove(stream)
                if not mine:
                    del self._streams[sid]
        stream.close()
        if current:
            self._fire(1, stream.session)

    def live_sessions(self) -> list[str]:
        """The session ids holding at least one open stream."""
        with self._lock:
            return [sid for sid, streams in self._streams.items() if streams]

    def forget(self, session_id: str) -> None:
        """Drop a session's ring and close its stream (the session ended)."""
        with self._lock:
            self._rings.pop(session_id, None)
            self._low.pop(session_id, None)
            self._evicted.pop(session_id, None)
            streams = self._streams.pop(session_id, [])
        for stream in streams:
            stream.close()
        self._fire(3, session_id)

    def close(self) -> None:
        """Stop the bus thread and close every stream (serve is shutting down)."""
        self._stop.set()
        if self._bus_thread is not None:
            self._bus_thread.join(timeout=5)
        if self._bus is not None and self._bus_queue is not None:
            self._bus.unsubscribe(self._bus_queue)
        with self._lock:
            streams = [s for mine in self._streams.values() for s in mine]
            self._streams.clear()
        for stream in streams:
            stream.close()

    # -- listeners and the bus ------------------------------------------
    def add_listener(self, on_attach=None, on_detach=None, on_store_event=None, on_forget=None) -> None:
        """``on_attach(session, resync)``, ``on_detach(session)``, ``on_store_event(event)``,
        ``on_forget(session_id)`` (the session ended: ``forget``)."""
        with self._lock:
            self._listeners.append((on_attach, on_detach, on_store_event, on_forget))

    def _fire(self, slot: int, *args, **kwargs) -> None:
        with self._lock:
            calls = [entry[slot] for entry in self._listeners if entry[slot] is not None]
        for fn in calls:
            try:
                fn(*args, **kwargs)
            except Exception:  # noqa: BLE001 - one listener never breaks the hub
                log.exception("events: listener failed")

    def bind_bus(self, bus) -> None:
        """One daemon thread: every bus event becomes a ``change`` broadcast, then goes to
        each ``on_store_event`` listener."""
        if self._bus_thread is not None:
            return
        self._bus = bus
        self._bus_queue = bus.subscribe()
        self._bus_thread = threading.Thread(target=self._run_bus, name="dragonos-events",
                                            daemon=True)
        self._bus_thread.start()

    def _run_bus(self) -> None:
        while not self._stop.is_set():
            try:
                event = self._bus_queue.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                self.broadcast(change_frame(event))
            except Exception:  # noqa: BLE001 - the bus thread keeps running
                log.exception("events: broadcast failed")
            self._fire(2, event)
