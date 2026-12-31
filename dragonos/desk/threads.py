"""Thread frames of owner sessions on the one event stream (spec G4).

The runner (``Runner.on_thread``) or a remote session host (``POST /api/sessions/<sid>/stream``) hands every
session frame to ``ThreadHub.on_frame``. A desk or phone session says which thread it watches
(``watch``/``unwatch``); thread frames go only to the desk sessions watching that sid. ``card``, ``done`` and
``state`` frames are ringed (a reconnect replays them); ``delta``, ``text``, ``tool`` and ``answer`` frames go
to the live streams only (events.py keeps them out of the ring). Every ``state`` frame also broadcasts a
``change`` frame ``{"kind": "session", "sid"}`` to everyone, so lists reload.

Deltas are coalesced to at most ``delta_hz`` frames a second per sid; the text of the block in flight is kept
in ``partial[sid]`` (cleared by the block's ``text`` frame, or by ``done``) for ``GET /api/sessions/<sid>``.
A client that missed frames reads the transcript after its last ``n`` and the partial, then goes on live.

Cursor (ruling B-8): every frame carries ``sid``, ``run``, ``seq`` (the per-run seq) and ``n`` (the
session-wide counter, the client's cursor and ``?after=``). A frame of a stored entry carries that entry's;
a ``delta`` carries the ``n`` (and seq) its block will become; ``card`` and ``state`` carry the last one.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Callable

from dragonos.desk.events import EventHub

log = logging.getLogger("dragonos.desk")

THREAD_KINDS = ("delta", "text", "tool", "card", "answer", "done", "state", "pending")
# H4 (S-4): serve's own frames; a host's stream batch may not carry them (``HOST_THREAD_KINDS``). ``pending``:
# ``{"type": "pending", "stage": "queued" | "delivered"}``, an owner send or reply queued for a remote host, and acked.
SERVE_ONLY_KINDS = ("pending",)
HOST_THREAD_KINDS = tuple(k for k in THREAD_KINDS if k not in SERVE_ONLY_KINDS)
RINGED_KINDS = ("card", "done", "state")   # the rest never enter the ring (events.RINGED_THREAD_KINDS)
CURSOR_KEYS = ("run", "seq", "n")


def _timer(delay: float, fn: Callable[[], None]) -> None:
    t = threading.Timer(delay, fn)
    t.daemon = True
    t.start()


class ThreadHub:
    """``records`` (a ``SessionStore``, optional) gives the cursor of a sid the hub has not seen a frame of
    yet, and the ``n`` a delta's block will become. ``schedule(delay, fn)`` runs the flush of held delta
    text (a daemon ``threading.Timer`` by default; tests pass their own)."""

    def __init__(self, hub: EventHub, clock: Callable[[], float] = time.monotonic, delta_hz: int = 4, *,
                 records=None, schedule: Callable[[float, Callable[[], None]], None] | None = None):
        self.hub = hub
        self.clock = clock
        self.interval = 1.0 / max(1, int(delta_hz))
        self.records = records
        self._schedule = schedule or _timer
        self._lock = threading.Lock()
        self._watchers: dict[str, set[str]] = {}   # sid -> desk session ids watching it
        self._seen: dict[str, float] = {}           # sid -> clock() when it last had a watcher
        self._cursor: dict[str, dict] = {}          # sid -> last {"run", "seq", "n"} seen
        self._partial: dict[str, dict] = {}         # sid -> {"run", "seq", "n", "text"} of the block in flight
        self._held: dict[str, str] = {}             # sid -> delta text not sent yet
        self._last_sent: dict[str, float] = {}      # sid -> clock() of its last delta frame
        self._flush_due: set[str] = set()           # sids with a flush scheduled
        self._host_n: dict[str, int] = {}           # sid -> a remote host's own n of its last entry stored here
        hub.add_listener(on_detach=self._detached, on_forget=self.forget)

    # -- a remote host's cursor (Task 13, B-36) ----------------------------
    def host_entry(self, sid: str, host_n: int) -> None:
        """A remote host's entry (its own ``n``) is now stored here (the record mirror)."""
        with self._lock:
            self._host_n[sid] = host_n

    def host_frame(self, sid: str, frame: dict) -> dict:
        """A remote host's frame with its ``n`` in this server's numbering: this transcript's last ``n`` plus how
        far the frame is past the host's last stored entry. Without a stored entry of that host yet, the frame
        loses its ``n`` (the records' cursor stands in)."""
        n = frame.get("n")
        if not isinstance(n, int) or isinstance(n, bool):
            return frame
        out = {k: v for k, v in frame.items() if k != "n"}
        with self._lock:
            last = self._host_n.get(sid)
        if last is None or self.records is None:
            return out
        try:
            out["n"] = int(self.records.last_n(sid)) + max(0, n - last)
        except Exception as e:  # noqa: BLE001 - the frame still goes out, without its n
            log.warning("threads: %s: no cursor for a host frame: %s", sid, e)
        return out

    # -- watchers -------------------------------------------------------
    def watch(self, desk_session_id: str, sid: str) -> None:
        with self._lock:
            self._watchers.setdefault(sid, set()).add(desk_session_id)
            self._seen[sid] = self.clock()

    def unwatch(self, desk_session_id: str, sid: str) -> None:
        with self._lock:
            self._drop(desk_session_id, sid)

    def forget(self, desk_session_id: str) -> None:
        """The desk session ended (``EventHub.forget``): it watches nothing any more."""
        with self._lock:
            for sid in [s for s, ids in self._watchers.items() if desk_session_id in ids]:
                self._drop(desk_session_id, sid)

    def _drop(self, desk_session_id: str, sid: str) -> None:
        ids = self._watchers.get(sid)
        if ids is None or desk_session_id not in ids:
            return
        ids.discard(desk_session_id)
        self._seen[sid] = self.clock()
        if not ids:
            del self._watchers[sid]

    def _detached(self, session) -> None:
        """A stream closed: when it was the session's last, its watched sids were last seen now. The
        registration stays, so a reconnect goes on without a new watch."""
        if session.id in self.hub.live_sessions():
            return
        with self._lock:
            now = self.clock()
            for sid, ids in self._watchers.items():
                if session.id in ids:
                    self._seen[sid] = now

    def _live_watchers(self, sid: str) -> bool:
        """True when a watcher of ``sid`` holds a live stream (lock held; the hub's lock nests inside)."""
        ids = self._watchers.get(sid)
        return bool(ids) and not ids.isdisjoint(self.hub.live_sessions())

    def watchers(self, sid: str) -> list[str]:
        with self._lock:
            return sorted(self._watchers.get(sid, ()))

    def watched_recently(self, sid: str, within_s: float) -> bool:
        """True while a page with a live stream watches ``sid``, or did within the last ``within_s`` seconds.
        A registered watcher without a stream (a closed or sleeping page) does not count."""
        with self._lock:
            if self._live_watchers(sid):
                return True
            seen = self._seen.get(sid)
            return seen is not None and self.clock() - seen <= within_s

    def partial(self, sid: str) -> dict | None:
        """``{"run", "seq", "n", "text"}`` of the assistant block in flight, None between blocks."""
        with self._lock:
            p = self._partial.get(sid)
            return dict(p) if p is not None and p.get("text") else None

    # -- frames ---------------------------------------------------------
    def on_frame(self, sid: str, frame: dict) -> None:
        """One session frame (the runner's ``on_thread``, or a remote host's batch). Never raises into the
        caller for a bad frame: it is logged and dropped."""
        kind = frame.get("type") if isinstance(frame, dict) else None
        if kind not in THREAD_KINDS:
            log.warning("threads: %s: dropped a frame of type %r", sid, kind)
            return
        if kind == "delta":
            self._delta(sid, frame)
            return
        body = {k: v for k, v in frame.items() if k != "type"}
        with self._lock:
            cur = self._cursor_for(sid, body)
            if kind in ("text", "done"):
                self._partial.pop(sid, None)   # the block is stored (text) or the turn is over (done)
                self._held.pop(sid, None)
            out = {**body, "type": "thread", "kind": kind, "sid": sid, **cur}
            # Sent under this lock: a held delta's timer can never slip in after the block's text frame.
            self.hub.send_to(self._targets(sid, self.clock()), out)
            if kind == "state":
                self.hub.broadcast({"type": "change", "kind": "session", "key": sid, "sid": sid,
                                    "state": frame.get("state")})

    def _targets(self, sid: str, now: float) -> list[str]:
        """The watchers of ``sid`` (lock held); a delivery to a live one counts as watched now."""
        if self._live_watchers(sid):
            self._seen[sid] = now
        return sorted(self._watchers.get(sid, ()))

    def _cursor_for(self, sid: str, body: dict) -> dict:
        """The frame's cursor (lock held): its own keys when it has them (and they become the last seen),
        else the last seen, else the records'."""
        known = self._cursor.get(sid)
        if known is None:
            known = self._lookup(sid)
        own = {k: body[k] for k in CURSOR_KEYS if body.get(k) is not None}
        cur = {**known, **own}
        if own.get("n") is not None:
            self._cursor[sid] = cur
        elif sid not in self._cursor:
            self._cursor[sid] = known
        return cur

    def _lookup(self, sid: str) -> dict:
        cur = {"run": "", "seq": 0, "n": 0}
        if self.records is None:
            return cur
        try:
            rec = self.records.get(sid)
            run = rec.run if rec is not None else ""
            cur = {"run": run, "seq": int(self.records.last_seq(sid).get(run, 0)),
                   "n": int(self.records.last_n(sid))}
        except Exception as e:  # noqa: BLE001 - a frame still goes out, with a zero cursor
            log.warning("threads: %s: no cursor: %s", sid, e)
        return cur

    def _delta(self, sid: str, frame: dict) -> None:
        text = frame.get("text")
        if not isinstance(text, str) or not text:
            return
        with self._lock:
            p = self._partial.get(sid)
            if p is None:
                # A new block: the stored entries before it are in, so the records' cursor is current.
                last = self._lookup(sid) if self.records is not None else (self._cursor.get(sid)
                                                                              or self._lookup(sid))
                if frame.get("run") is not None:
                    last = {**last, "run": frame["run"]}
                self._cursor[sid] = last
                p = {"run": last["run"], "seq": int(last["seq"]) + 1, "n": int(last["n"]) + 1, "text": ""}
                if frame.get("n") is not None:   # a remote host knows its own cursor
                    p["n"] = frame["n"]
                if frame.get("seq") is not None:
                    p["seq"] = frame["seq"]
                self._partial[sid] = p
            p["text"] += text
            self._held[sid] = self._held.get(sid, "") + text
            now = self.clock()
            last_sent = self._last_sent.get(sid)
            if last_sent is not None and now - last_sent < self.interval:
                if sid not in self._flush_due:
                    self._flush_due.add(sid)
                    delay = self.interval - (now - last_sent)
                else:
                    delay = None
            else:
                self._send_held(sid, now)
                delay = None
        if delay is not None:
            self._schedule(delay, lambda: self._due(sid))

    def _send_held(self, sid: str, now: float) -> None:
        """Send the held delta text (lock held); nothing when none is held or the block is already stored."""
        text = self._held.pop(sid, "")
        p = self._partial.get(sid)
        if not text or p is None:
            return
        self._last_sent[sid] = now
        self.hub.send_to(self._targets(sid, now), {
            "type": "thread", "kind": "delta", "sid": sid, "run": p["run"], "seq": p["seq"], "n": p["n"],
            "text": text})

    def _due(self, sid: str) -> None:
        """The scheduled flush: the held text goes out once the interval since the last frame has passed
        (a frame sent meanwhile pushes it back)."""
        with self._lock:
            self._flush_due.discard(sid)
            now = self.clock()
            last_sent = self._last_sent.get(sid)
            wait = 0.0 if last_sent is None else self.interval - (now - last_sent)
            if self._held.get(sid) and wait > 0:
                self._flush_due.add(sid)
            else:
                self._send_held(sid, now)
                wait = 0.0
        if wait > 0:
            self._schedule(wait, lambda: self._due(sid))

    def flush(self, sid: str | None = None) -> None:
        """Send the held delta text of ``sid`` (every sid when None) now, whatever the rate."""
        with self._lock:
            for s in ([sid] if sid is not None else list(self._held)):
                self._send_held(s, self.clock())
