"""Voice routes of the desk server, composed into ``DeskHandler`` as a mixin: hello, cookie sessions,
the TV's keys, utterances and audio, and the badge.
"""
from __future__ import annotations

import base64
import binascii
import logging
from http.cookies import CookieError, SimpleCookie
from urllib.parse import parse_qs, urlsplit

from dragonos.desk import access
from dragonos.desk.plumbing import _Reply
from dragonos.desk.sessions import HelloError, Session, cookie_name
from dragonos.voice.engine import EngineError
from dragonos.voice.protocol import ALLOWED
from dragonos.voice.speech import audio_enabled

log = logging.getLogger("dragonos.desk")

CONTROL_ACTIONS = ALLOWED[("control", "action")]
# POST /api/<name>: tv sessions, outside the desk lock
VOICE_POSTS = ("control", "seen", "choose", "utterance", "audio")
MAX_AUDIO_BODY = 3 * 1024 * 1024   # POST /api/audio only: base64 PCM is far bigger than any other body
MAX_AUDIO_BYTES = 2 * 1024 * 1024  # decoded PCM (about 65 s of 16 kHz 16-bit mono)


class VoiceRoutesMixin:
    """Hello, cookie sessions, TV keys, badge."""

    # -- sessions -------------------------------------------------------
    def _cookie_name(self) -> str:
        return cookie_name(self.server.server_address[1])

    def _hello(self) -> None:
        """Exchange {token, device, mode} for a session cookie scoped to this port."""
        body = self._read_json()
        try:
            session = self.sessions.hello(body)
        except HelloError as e:
            raise _Reply(e.status, e.body) from None
        for dead in self.sessions.gc():   # idle and revoked sessions go with their rings
            self.hub.forget(dead)
        cookie = f"{self._cookie_name()}={session.id}; HttpOnly; SameSite=Strict; Path=/"
        if self._secure():
            cookie += "; Secure"
        self._json(200, {"device": session.device, "kind": session.kind, "mode": session.mode,
                         "audio": audio_enabled(self.engine.vcfg)},
                   headers={"Set-Cookie": cookie})

    def _session(self) -> Session | None:
        """The live session named by this port's cookie, or None."""
        raw = self.headers.get("Cookie")
        if not raw:
            return None
        jar = SimpleCookie()
        try:
            jar.load(raw)
        except CookieError:
            return None
        morsel = jar.get(self._cookie_name())
        return self.sessions.get(morsel.value) if morsel is not None else None

    # -- voice ----------------------------------------------------------
    def _principal_session(self) -> Session:
        """The session ``_auth`` found (the binding table lets only session kinds reach the callers)."""
        if self.principal is None or self.principal.session is None:
            raise _Reply(401, {"error": "hello first"})
        return self.principal.session

    def _tv_session(self) -> Session:
        """The request's tv session; a refusal drains the body first (Windows resets otherwise)."""
        try:
            session = self._principal_session()
            if session.mode != "tv":
                raise _Reply(403, {"error": "needs mode tv"})
            return session
        except _Reply:
            self._drain()
            raise

    def _voice_control(self) -> None:
        """``POST /api/control {action, index?}``: a remote key."""
        session = self._tv_session()
        body = self._read_json()
        action, index = body.get("action"), body.get("index")
        if not isinstance(action, str) or action not in CONTROL_ACTIONS:
            raise _Reply(400, {"error": "unknown action"})
        if action == "goto" and (not isinstance(index, int) or isinstance(index, bool)):
            raise _Reply(400, {"error": "index must be an integer for goto"})
        self.engine.control(session, action, index if action == "goto" else None)
        self._json(200, {"ok": True})

    def _voice_seen(self) -> None:
        """``POST /api/seen {shown_id, show_seq}``: the bottom of that card was on screen."""
        session = self._tv_session()
        body = self._read_json()
        shown_id, show_seq = body.get("shown_id"), body.get("show_seq")
        if not isinstance(shown_id, str) or not isinstance(show_seq, int) or isinstance(show_seq, bool):
            raise _Reply(400, {"error": "shown_id must be a string and show_seq an integer"})
        self.engine.seen(session, shown_id, show_seq)
        self._json(200, {"ok": True})

    def _voice_choose(self) -> None:
        """``POST /api/choose {item_id, option_id}``: OK on a chip; the engine says the words to say."""
        session = self._tv_session()
        body = self._read_json()
        item_id, option_id = body.get("item_id"), body.get("option_id")
        if not isinstance(item_id, str) or not isinstance(option_id, str):
            raise _Reply(400, {"error": "item_id and option_id must be strings"})
        try:
            self.engine.choose(session, item_id, option_id)
        except EngineError as e:
            raise _Reply(e.status, e.body) from None
        self._json(200, {"ok": True})

    @staticmethod
    def _screen_ref(body: dict) -> tuple[str | None, int | None]:
        """The ``shown_id`` / ``show_seq`` an utterance or audio frame was said over (each may be null)."""
        shown_id, show_seq = body.get("shown_id"), body.get("show_seq")
        if shown_id is not None and not isinstance(shown_id, str):
            raise _Reply(400, {"error": "shown_id must be a string or null"})
        if show_seq is not None and (not isinstance(show_seq, int) or isinstance(show_seq, bool)):
            raise _Reply(400, {"error": "show_seq must be an integer or null"})
        return shown_id, show_seq

    def _voice_utterance(self) -> None:
        """``POST /api/utterance {text, shown_id, show_seq}``: words said on the TV; 200 ``{route}``."""
        session = self._tv_session()
        body = self._read_json()
        text = body.get("text")
        if not isinstance(text, str):
            raise _Reply(400, {"error": "text must be a string"})
        shown_id, show_seq = self._screen_ref(body)
        self._json(200, {"route": self.engine.utterance(session, text, shown_id, show_seq)})

    def _voice_audio(self) -> None:
        """``POST /api/audio {pcm16_b64, rate, shown_id, show_seq}``: speech to transcribe; 200 ``{route,
        text}``. The only path with a body over MAX_BODY (MAX_AUDIO_BODY)."""
        session = self._tv_session()
        if not audio_enabled(self.engine.vcfg):
            self._drain(MAX_AUDIO_BODY)
            raise _Reply(404, {"error": "audio is off"})
        body = self._read_json(MAX_AUDIO_BODY)
        pcm_b64, rate = body.get("pcm16_b64"), body.get("rate")
        if not isinstance(pcm_b64, str):
            raise _Reply(400, {"error": "pcm16_b64 must be a string"})
        if not isinstance(rate, int) or isinstance(rate, bool) or rate <= 0:
            raise _Reply(400, {"error": "rate must be a positive integer"})
        shown_id, show_seq = self._screen_ref(body)
        try:
            pcm = base64.b64decode(pcm_b64, validate=True)
        except (binascii.Error, ValueError):
            raise _Reply(400, {"error": "audio is not base64"}) from None
        if len(pcm) > MAX_AUDIO_BYTES:
            raise _Reply(413, {"error": "audio too long"})
        try:
            route, text = self.engine.audio(session, pcm, rate, shown_id, show_seq)
        except EngineError as e:
            raise _Reply(e.status, e.body) from None
        self._json(200, {"route": route, "text": text})

    def _badge(self) -> None:
        """``GET /badge?token=<t>``: the TV overlay's queue summary; a tv, phone or desk token."""
        token = parse_qs(urlsplit(self.path).query).get("token", [None])[-1]
        device = self.sessions.registry.verify(token) if isinstance(token, str) else None
        if device is None or device.kind not in access.BADGE_KINDS:
            raise _Reply(401, {"error": "unauthorized"})
        self._json(200, self.engine.badge(device.name))
