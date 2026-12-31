"""Stream routes of the desk server, composed into ``DeskHandler`` as a mixin: the SSE event stream,
push subscriptions and the session threads' transport (watch, unwatch, a host's frame batches); the replay read
``GET /api/sessions/<sid>`` is ``session_routes``'.
"""
from __future__ import annotations

import logging
import select
import socket
import time

from dragonos.desk import events
from dragonos.desk.events import CLOSED, HubFull
from dragonos.desk.plumbing import _Reply
from dragonos.desk.sessions import Session
from dragonos.desk.threads import HOST_THREAD_KINDS
from dragonos.push_store import SubscriptionError, clean_subscription

log = logging.getLogger("dragonos.desk")

MAX_STREAM_FRAMES = 50   # POST /api/sessions/<sid>/stream: frames per batch (the body is at most MAX_BODY)
# H4 (S-4): a host card frame with either key is a forged confirm (dropped, logged); the rest lose these keys
CONFIRM_CARD_KEYS = ("digest", "confirm_text")
HOST_CARD_STRIPPED = ("ref", "item_id", "sid", "option", "payload")
SERVE_FLAG = "confirm"   # serve's confirm frames carry confirm: true; stripped from every host frame
# v0.14.4: the keepalive is a named event (a comment is invisible to the page): onmessage never sees it, the page's
# stream watchdog does
KEEPALIVE_EVENT = b"event: keepalive\ndata: {}\n\n"
SERVE_BY = "by"          # serve's own ``answer`` frame carries by: "serve"; stripped from every host frame


def host_frame_clean(sid: str, frame: dict) -> dict | None:
    """A host's frame without serve's keys: None for a ``card`` carrying a confirm (``digest``/``confirm_text``);
    any other ``card`` loses ``HOST_CARD_STRIPPED``; every frame loses ``confirm``."""
    if frame.get("type") == "card":
        if any(k in frame for k in CONFIRM_CARD_KEYS):
            log.warning("stream: %s: dropped a host card frame carrying a confirm", sid)
            return None
        return {k: v for k, v in frame.items() if k not in HOST_CARD_STRIPPED and k not in (SERVE_FLAG, SERVE_BY)}
    return {k: v for k, v in frame.items() if k not in (SERVE_FLAG, SERVE_BY)}


class StreamRoutesMixin:
    """SSE and push subscriptions."""

    # -- events -------------------------------------------------------
    def _events(self) -> None:
        """``GET /api/events``: this session's frames as server-sent events. Every wakeup (a frame
        or a keepalive) re-checks the session: once it is gone (revoked, dropped, idle) the stream
        ends and its ring goes, and the page hellos again and reopens."""
        self.principal = None
        try:
            self._guard(write=False)
            session = self._auth().session   # the binding table lets only session kinds stream
            try:
                stream = self.hub.attach(session, self._last_event_id())
            except HubFull:
                raise _Reply(503, {"error": "too many streams"}) from None
        except _Reply as e:
            self._json(e.status, e.body)
            return
        self.close_connection = True
        log.info("events: %s (%s) connected", session.device, session.mode)
        gone = False
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self._stream_write(session, b"retry: 3000\n\n")
            last_write = time.monotonic()
            while True:
                got = stream.get(min(events.CLOSE_CHECK_S, events.KEEPALIVE_S))
                if got is CLOSED:
                    break
                if self.sessions.get(session.id) is None:
                    gone = True   # the frame is not sent: the session ended
                    break
                if got is None:
                    if self._client_closed():
                        break   # the page went away: free its slot now, not at the next keepalive
                    if time.monotonic() - last_write < events.KEEPALIVE_S:
                        continue
                    data = KEEPALIVE_EVENT   # v0.14.4: an event the page can time
                else:
                    data = events.format_sse(*got)
                self._stream_write(session, data)
                last_write = time.monotonic()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        finally:
            self.hub.detach(stream)
            if gone:
                self.hub.forget(session.id)
            log.info("events: %s (%s) %s", session.device, session.mode,
                     "session ended" if gone else "disconnected")

    def _client_closed(self) -> bool:
        """True once the client has closed its end (EOF on the socket); a peek, nothing is consumed."""
        try:
            conn = self.connection
            if not select.select([conn], [], [], 0)[0]:
                return False
            return conn.recv(1, socket.MSG_PEEK) == b""
        except (OSError, ValueError):
            return True

    def _stream_write(self, session: Session, data: bytes) -> None:
        self.wfile.write(data)
        self.wfile.flush()
        self.sessions.touch(session.id)   # a session with a live stream never expires

    def _last_event_id(self) -> int | None:
        try:
            return int((self.headers.get("Last-Event-ID") or "").strip())
        except ValueError:
            return None

    # -- push (Plan 5b) -------------------------------------------------
    def _push_subscribe(self) -> None:
        """Store the browser's ``PushSubscription.toJSON()`` for this session's device."""
        body = self._read_json()
        if self.push_key is None or self.pushes is None:
            raise _Reply(409, {"error": "push is off"})
        try:
            sub = clean_subscription(body)
        except SubscriptionError as e:
            raise _Reply(400, {"error": str(e)}) from None   # the message never names the endpoint
        self.pushes.add(self._principal_session().device, sub)
        self._json(200, {"ok": True})

    def _push_unsubscribe(self) -> None:
        """Remove ``{"endpoint"}`` from this session's device only."""
        endpoint = self._read_json().get("endpoint")
        if not isinstance(endpoint, str) or not endpoint:
            raise _Reply(400, {"error": "endpoint must be a string"})
        removed = (self.pushes is not None
                   and self.pushes.remove(self._principal_session().device, endpoint))
        self._json(200, {"removed": removed})

    # -- session threads (v0.13.0 G4) ------------------------------------
    def _thread_session(self, sid: str):
        """The session record of ``sid``; 404 for an unknown or malformed sid."""
        try:
            rec = self.session_records.get(sid)
        except ValueError:
            rec = None
        if rec is None:
            raise _Reply(404, {"error": "not found"})
        return rec

    def _session_watch(self, sid: str, on: bool) -> None:
        """``POST /api/sessions/<sid>/watch`` (``unwatch``): this desk session's thread frames for ``sid``
        start (stop). The reply carries ``partial`` (the block in flight) so a page can draw it at once."""
        session = self._principal_session()
        if (self.headers.get("Content-Length") or "0").strip() not in ("", "0"):
            self._drain()   # no body is needed; an unread one makes Windows reset the socket
        if on:
            self._thread_session(sid)
            self.threads.watch(session.id, sid)
        else:
            self.threads.unwatch(session.id, sid)
        self._json(200, {"sid": sid, "watching": on, "partial": self.threads.partial(sid) if on else None})

    def _session_stream(self, sid: str) -> None:
        """``POST /api/sessions/<sid>/stream`` (a session host's bearer): ``{"run", "frames": [...]}``, at most
        MAX_STREAM_FRAMES frames in MAX_BODY bytes (413 past either), each a thread frame (``type`` one of
        ``threads.HOST_THREAD_KINDS``: serve-only ``pending`` is a 400). Only for a session whose host is the
        caller's role (403 otherwise). H4 (S-4): a ``card`` carrying a confirm is dropped, other host frames lose
        serve's keys (``host_frame_clean``), on every sid, Dragon's included. The frames go to the watchers;
        nothing is written to disk."""
        role = self._host_role()
        body = self._read_json()
        frames, run = body.get("frames"), body.get("run")
        if not isinstance(frames, list) or (run is not None and not isinstance(run, str)):
            raise _Reply(400, {"error": "body must be {run, frames: [...]}"})
        if len(frames) > MAX_STREAM_FRAMES:
            raise _Reply(413, {"error": "too many frames", "limit": MAX_STREAM_FRAMES})
        if not all(isinstance(f, dict) and f.get("type") in HOST_THREAD_KINDS for f in frames):
            raise _Reply(400, {"error": f"each frame needs a type in {', '.join(HOST_THREAD_KINDS)}"})
        rec = self._thread_session(sid)
        self._dragon_gate(rec, write=True)   # H3: Dragon's frames come from the Dragon host's lease only
        if rec.host != role:
            raise _Reply(403, {"error": f"session {sid} is not on {role}"})
        for frame in frames:
            frame = host_frame_clean(sid, frame)
            if frame is None:
                continue
            self.dragon_turns.on_frame(sid, frame)   # Task 10: an owner turn's done closes Dragon's window
            frame = self.threads.host_frame(sid, frame)   # Task 13 (B-36): the host's n in this numbering
            self.threads.on_frame(sid, {**frame, "run": frame.get("run", run)} if run else frame)
            if self.session_pusher is not None:
                self.session_pusher.on_frame(sid, frame)   # Task 17: a host's ask and done ring too
        self._json(200, {"ok": True, "frames": len(frames)})
