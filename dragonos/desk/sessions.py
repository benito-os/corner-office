"""Hello sessions: ``POST /api/hello {token, device, mode}`` becomes a cookie-keyed session.

A mode is a rendering profile; permission comes from the device token, which every hello
needs (loopback included). A device's kind limits its modes (``HELLO_MODES``); laptop and
bridge tokens never hello. Sessions live in memory: a restart, a revoke or a re-add of the
device ends them and the page hellos again.
"""
from __future__ import annotations

import secrets
import threading
import time
from dataclasses import dataclass
from typing import Callable

from dragonos.desk.devices import DeviceRegistry

MODES = ("tv", "phone", "desk")
HELLO_MODES = {"tv": ("tv",), "phone": ("phone", "desk"), "desk": ("desk", "phone")}
MAX_DEVICE = 64          # characters in a hello's device label
SESSION_BYTES = 32       # secrets.token_urlsafe(32) for the cookie value


def cookie_name(port: int) -> str:
    """One cookie per desk port, so two desks on one host never share a session."""
    return f"dragonos_session_{port}"


@dataclass
class Session:
    id: str
    device: str
    kind: str        # the device's kind: tv, phone or desk
    mode: str
    created: float
    seen_at: float
    added: str = ""  # the device's ``added`` stamp at hello; a re-added device has a new one


class HelloError(Exception):
    """A refused hello: the HTTP status and JSON body to answer with."""

    def __init__(self, status: int, body: dict):
        super().__init__(body)
        self.status = status
        self.body = body


class Sessions:
    """The desk's live sessions, keyed by cookie value."""

    def __init__(self, registry: DeviceRegistry, clock: Callable[[], float] = time.monotonic,
                 ttl_s: float = 600.0):
        self.registry = registry
        self.clock = clock
        self.ttl_s = ttl_s
        self._lock = threading.Lock()
        self._sessions: dict[str, Session] = {}

    def hello(self, body: dict) -> Session:
        device, mode = body.get("device"), body.get("mode")
        if not (isinstance(device, str) and 1 <= len(device) <= MAX_DEVICE
                and device.isprintable()):
            raise HelloError(400, {"error": "device is required"})
        if mode not in MODES:
            raise HelloError(400, {"error": "mode must be tv, phone or desk"})
        token = body.get("token")
        if token is None or token == "":
            raise HelloError(401, {"error": "token required"})
        found = self.registry.verify(token) if isinstance(token, str) else None
        if found is None:
            raise HelloError(401, {"error": "bad token"})
        if found.kind not in HELLO_MODES:
            raise HelloError(403, {"error": f"{found.kind} tokens may not hello"})
        if mode not in HELLO_MODES[found.kind]:
            raise HelloError(403, {"error": f"a {found.kind} token may not open mode {mode}"})
        now = self.clock()
        session = Session(id=secrets.token_urlsafe(SESSION_BYTES), device=found.name,
                          kind=found.kind, mode=mode, created=now, seen_at=now,
                          added=found.added)
        with self._lock:
            self._sessions[session.id] = session
        return session

    def _dead(self, session: Session, now: float) -> bool:
        if now - session.seen_at > self.ttl_s:
            return True
        return self.registry.added_of(session.device) != session.added

    def get(self, session_id: str | None) -> Session | None:
        """The live session for ``session_id`` (a request counts as activity), else None:
        unknown, idle past ``ttl_s``, or its device revoked or re-added."""
        if not session_id:
            return None
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                return None
            now = self.clock()
            if self._dead(session, now):
                del self._sessions[session_id]
                return None
            session.seen_at = now
            return session

    def touch(self, session_id: str) -> None:
        """Keep a session alive (an open event stream calls this)."""
        with self._lock:
            session = self._sessions.get(session_id)
            if session is not None:
                session.seen_at = self.clock()

    def drop(self, session_id: str) -> None:
        with self._lock:
            self._sessions.pop(session_id, None)

    def gc(self) -> list[str]:
        """Drop every idle, revoked or re-added session; the dropped ids."""
        with self._lock:
            now = self.clock()
            dead = [sid for sid, s in self._sessions.items() if self._dead(s, now)]
            for sid in dead:
                del self._sessions[sid]
            return dead
