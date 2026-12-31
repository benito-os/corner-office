"""Store change events: the ``events`` rows, the in-process bus and the cross-process watcher.

Every committed store write publishes its event rows to ``Store.bus`` after projecting
(storage design §4.3). ``DataVersionWatcher`` (run by ``serve``) notices commits made by
other processes through ``PRAGMA data_version`` and publishes their rows too. Lane, project
and brief events are in-memory only (``seq == 0``): those records stay files.
"""
from __future__ import annotations

import json
import logging
import queue
import sqlite3
import threading
from dataclasses import dataclass, field

log = logging.getLogger("dragonos.store")

QUEUE_SIZE = 1000   # events a subscriber may fall behind by; later ones are dropped for it
SEEN_MAX = 4096     # persisted seqs the bus remembers to drop duplicates
MAX_BACKOFF = 30.0  # seconds: the longest wait between watcher polls while they fail


@dataclass
class Event:
    seq: int           # events.seq; 0 for an in-memory event (lane, project, brief)
    ts: str
    kind: str          # item | project | ledger | lane | brief
    key: str
    payload: dict = field(default_factory=dict)


def events_since(conn: sqlite3.Connection, seq: int, limit: int = 500) -> list[Event]:
    rows = conn.execute(
        "SELECT seq, ts, kind, key, payload FROM events WHERE seq > ? "
        "ORDER BY seq LIMIT ?", (seq, limit)).fetchall()
    return [Event(r[0], r[1], r[2], r[3], json.loads(r[4])) for r in rows]


class Bus:
    """Fan-out of events to subscriber queues. ``publish`` never blocks and never raises
    for a slow subscriber (its queue is bounded; overflow is dropped for that subscriber,
    who can replay from ``Store.events_since``). A persisted event (``seq > 0``) is
    delivered once, whether the writer or the watcher publishes it first."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: list[queue.Queue] = []
        self._seen: set[int] = set()
        self._floor = 0   # seqs at or below this were published and then forgotten

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=QUEUE_SIZE)
        with self._lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    def publish(self, event: Event) -> None:
        with self._lock:
            if event.seq:
                if event.seq <= self._floor or event.seq in self._seen:
                    return
                self._seen.add(event.seq)
                if len(self._seen) > SEEN_MAX:
                    keep = sorted(self._seen)[SEEN_MAX // 2:]
                    self._floor = keep[0] - 1
                    self._seen = set(keep)
            subscribers = list(self._subscribers)
        for q in subscribers:
            try:
                q.put_nowait(event)
            except queue.Full:
                log.warning("bus: a subscriber is %d events behind; dropped seq %s",
                            QUEUE_SIZE, event.seq)


class DataVersionWatcher:
    """A thread with its own connection: when ``PRAGMA data_version`` changes (another
    connection committed), it publishes the ``events`` rows above its high-water mark,
    which starts at the max seq when the watcher starts (no replay of history)."""

    def __init__(self, store, interval: float = 1.0):
        self.store = store
        self.interval = interval
        self.high_water: int | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self._thread is not None:
            return
        ready = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(ready,),
                                        name="dragonos-watcher", daemon=True)
        self._thread.start()
        ready.wait(timeout=10)

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)

    def _run(self, ready: threading.Event) -> None:
        from dragonos.store.schema import open_db
        conn = None
        try:
            conn = open_db(self.store.db_path)
            version = conn.execute("PRAGMA data_version").fetchone()[0]
            self.high_water = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()[0]
            ready.set()
            delay = self.interval
            failing = False
            while not self._stop.wait(delay):
                try:
                    version = self._poll(conn, version)
                except Exception as e:  # noqa: BLE001 - the watcher must keep running
                    # Back off (doubling, up to MAX_BACKOFF) and log once per failure streak.
                    if not failing:
                        log.warning("watcher: %s (backing off up to %ss)", e, MAX_BACKOFF)
                    failing = True
                    delay = min(max(delay, self.interval) * 2, MAX_BACKOFF)
                else:
                    if failing:
                        log.info("watcher: polling again")
                    failing = False
                    delay = self.interval
        except Exception as e:  # noqa: BLE001 - could not open: serve goes on without it
            log.warning("watcher stopped: %s", e)
        finally:
            ready.set()
            if conn is not None:
                conn.close()

    def _poll(self, conn: sqlite3.Connection, version: int) -> int:
        """One poll: publish the new rows when another connection committed."""
        now = conn.execute("PRAGMA data_version").fetchone()[0]
        if now != version:
            self._publish_new(conn)
        return now

    def _publish_new(self, conn: sqlite3.Connection) -> None:
        while True:
            batch = events_since(conn, self.high_water or 0)
            for event in batch:
                try:
                    self.store.bus.publish(event)
                except Exception as e:  # noqa: BLE001 - never stop on a subscriber
                    log.warning("watcher: publish failed: %s", e)
                self.high_water = event.seq
            if len(batch) < 500:
                return
