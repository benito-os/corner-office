"""The ``/v1`` bridge API on the desk (Plan 4c): laptop Claude Code questions become store items.

The laptop bridge daemon (``dragonos.bridge``) posts each question with a ``bridge`` device token.
A question is filed as an ``ask`` item, ``source: laptop``, ``state: needs-owner``; the owner
answers it through ``answer_item`` (desk, phone or TV) and the daemon long-polls
``GET /v1/questions/<id>/answer`` for the result. Because the item lives in the store, an
answer survives a desk restart.

Laptop items are row-only: never projected to ``items/<id>.md``, never imported from one, never
in a queue file (``dragonos.store``). Only ``source: laptop`` items are visible to these routes.

Route semantics are Dragon's ``Bridge.handle`` (an earlier version);
the classifier and question validation are ``dragonos.bridge_api``. Lock order: the desk lock,
then the store's write lock; the long-polls hold neither.
"""
from __future__ import annotations

import collections
import datetime as _dt
import json
import logging
import math
import threading
import time
from typing import Any, Callable

from dragonos import bridge_api
from dragonos.bridge_api import (DEFAULT_EXPIRES_S, MAX_EXPIRES_S, MAX_INBOX, MAX_OPEN_QUESTIONS,
                                 MAX_SESSIONS, BadRequest, _clean_session, build_question)
from dragonos.desk.devices import DeviceRegistry
from dragonos.desk.sessions import Sessions
from dragonos.store.items import Item, Option
from dragonos.store.store import _ITEM_ID_RE, RESERVED_ITEM_IDS, Conflict, Store
from dragonos.voice.protocol import Question

LAPTOP_SOURCE = "laptop"
TEXT_OPTION = "_text"      # the free-text reply chip on continue and ask items
SWEEP_S = 5.0              # seconds between expiry sweeps
RECHECK_S = 1.0            # a long-poll re-reads the store at least this often
MAX_EVENTS = 200
EXACT_KINDS = ("permission", "relay")
PERMISSION_OPTIONS = (("allow", "Allow"), ("deny", "Deny"))
WITHDRAW_REASONS = {     # contract §2 ``DELETE ?reason=``: the ledger note says what happened on the laptop
    "keyboard": "keyboard: answered in the terminal",
    "timeout": "timeout: the laptop stopped waiting",
    "id_mismatch": "id_mismatch: refused by the laptop",
}
log = logging.getLogger("dragonos.bridge")

__all__ = ["LAPTOP_SOURCE", "TEXT_OPTION", "SWEEP_S", "BridgeV1", "answer_payload",
           "item_from_question", "laptop_expired"]


def _iso(epoch: float) -> str:
    """UTC ``YYYY-MM-DDTHH:MM:SSZ``, rounded up to the next whole second."""
    stamp = _dt.datetime.fromtimestamp(math.ceil(epoch), tz=_dt.timezone.utc)
    return stamp.strftime("%Y-%m-%dT%H:%M:%SZ")


def _epoch(stamp: Any) -> float | None:
    if not isinstance(stamp, str):
        return None
    try:
        when = _dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=_dt.timezone.utc)
    return when.timestamp()


def laptop_expired(item: Item, now: float) -> bool:
    """A laptop item's ``extra.expires`` is past at ``now`` (epoch seconds) or unparsable: the one
    expiry test, for the sweep, the long-poll and ``answer_item``."""
    when = _epoch(item.extra.get("expires") if isinstance(item.extra, dict) else None)
    return when is None or when <= now


def item_from_question(q: Question, raw: dict, session: dict, expires: str) -> Item:
    """The store item for a validated question. ``raw`` is the posted question object (for the
    tool name, cwd and tool input), ``session`` the cleaned session, ``expires`` UTC ISO."""
    if q.kind in EXACT_KINDS:
        # The desk is the keyboard: it can always allow. The TV may only when voice_allowable.
        options = [Option(i, label) for i, label in PERMISSION_OPTIONS]
        body = q.artifact.text
    elif q.kind == "continue":
        options = [Option("done", "That's all for now"), Option(TEXT_OPTION, "Reply")]
        body = q.body
    else:
        options = [Option(o.id, o.label) for o in q.options] + [Option(TEXT_OPTION, "Reply")]
        body = q.body
    tool_name = raw.get("tool_name")
    cwd = raw.get("cwd")
    if not (isinstance(cwd, str) and cwd):
        cwd = session.get("cwd") or None
    extra: dict = {"laptop_kind": q.kind, "expires": expires,
                   "tool_name": tool_name if isinstance(tool_name, str) and tool_name else None,
                   "cwd": cwd}
    if isinstance(raw.get("tool_input"), dict):
        extra["tool_input"] = raw["tool_input"]
    extra["voice_allowable"] = q.voice_approvable
    extra["session"] = {k: session.get(k) for k in ("session_id", "label", "host")}
    return Item(id=q.id, kind="ask", state="needs-owner", title=q.title, body=body,
                source=LAPTOP_SOURCE, options=options, extra=extra)


def answer_payload(item: Item) -> dict | None:
    """What ``GET /v1/questions/<id>/answer`` returns for an answered item, else None."""
    if item.state != "done" or not item.answer:
        return None
    option_id = item.answer.get("option_id")
    answered = _epoch(item.updated)
    return {"question_id": item.id,
            "option_id": None if option_id == TEXT_OPTION else option_id,
            "text": item.answer.get("text") or "",
            "answered_at": answered if answered is not None else time.time()}


class BridgeV1:
    """State and routes for ``/v1``. Laptop sessions, events and the inbox live in memory;
    questions live in the store. Thread-safe: every request runs on its own thread."""

    def __init__(self, store: Store, hub, devices: DeviceRegistry, sessions: Sessions, *,
                 desk_lock: threading.Lock, mcp_tools=(), clock: Callable[[], float] = time.time):
        self.store = store
        self.hub = hub
        self.devices = devices
        self.sessions = sessions          # the desk's sessions: who could answer
        self.desk_lock = desk_lock
        self.mcp_tools = frozenset(mcp_tools or ())
        self.clock = clock                # wall clock for ``expires``
        self.laptop_sessions: dict[str, dict] = {}
        self.events: collections.deque = collections.deque(maxlen=MAX_EVENTS)
        self.inbox: dict[str, collections.deque] = {}
        self._state = threading.Lock()    # laptop_sessions and inbox
        self._cond = threading.Condition()
        self._gen = 0
        self._closing = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        hub.add_listener(on_store_event=lambda event: self._notify())

    # -- waking long-polls ------------------------------------------------
    def _notify(self) -> None:
        with self._cond:
            self._gen += 1
            self._cond.notify_all()

    def _generation(self) -> int:
        with self._cond:
            return self._gen

    def _wait(self, gen: int, deadline: float) -> bool:
        """Wait for a change after ``gen`` (at most RECHECK_S); False once ``deadline``
        (monotonic) has passed or the bridge is closing."""
        with self._cond:
            left = deadline - time.monotonic()
            if left <= 0 or self._closing:
                return False
            if self._gen == gen:
                self._cond.wait(min(RECHECK_S, left))
            return not self._closing

    # -- lifecycle --------------------------------------------------------
    def start(self) -> None:
        """The expiry sweep thread: once now, then every SWEEP_S."""
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="dragonos-bridge-sweep",
                                        daemon=True)
        self._thread.start()

    def _run(self) -> None:
        try:
            while not self._stop.is_set():
                try:
                    self.sweep()
                except Exception:  # noqa: BLE001 - the sweep thread keeps running
                    log.exception("bridge: sweep failed")
                self._stop.wait(SWEEP_S)
        finally:
            self.store.close()

    def close(self) -> None:
        """Stop the sweep thread and wake every long-poll (they answer 204)."""
        self._stop.set()
        with self._cond:
            self._closing = True
            self._gen += 1
            self._cond.notify_all()
        if self._thread is not None:
            self._thread.join(timeout=5)

    # -- used by the desk -------------------------------------------------
    def answerer_live(self) -> bool:
        """Some desk, phone or TV page holds an open event stream for a live session."""
        return any(self.sessions.get(sid) is not None for sid in self.hub.live_sessions())

    def push_inbox(self, sid: str, text: str) -> dict:
        m = {"id": "m_" + format(time.time_ns(), "x")[-10:], "text": text, "at": time.time()}
        with self._state:
            self.inbox.setdefault(sid, collections.deque(maxlen=MAX_INBOX)).append(m)
        self._notify()
        return m

    def _laptop(self, qid: str) -> Item | None:
        try:
            item = self.store.get(qid)
        except KeyError:
            return None
        return item if item.source == LAPTOP_SOURCE else None

    def _expired(self, item: Item) -> bool:
        return laptop_expired(item, self.clock())

    def _drop(self, qid: str, note: str) -> bool:
        """needs-owner laptop item -> dropped (by dragonos); False when it was not open.
        The caller holds the desk lock."""
        item = self._laptop(qid)
        if item is None or item.state != "needs-owner":
            return False
        try:
            self.store.transition(qid, "dropped", by="dragonos", note=note,
                                  expect_state="needs-owner")
        except (Conflict, KeyError):
            return False
        return True

    def sweep(self) -> list[str]:
        """Drop every needs-owner laptop item whose ``expires`` is past or unparsable."""
        dropped = []
        with self.desk_lock:
            for item in self.store.list_items(state="needs-owner"):
                if item.source == LAPTOP_SOURCE and self._expired(item) \
                        and self._drop(item.id, "laptop question expired"):
                    log.info("laptop question %s expired", item.id)
                    dropped.append(item.id)
        if dropped:
            self._notify()
        return dropped

    # -- routes -----------------------------------------------------------
    def _authorized(self, authorization: Any) -> bool:
        if not isinstance(authorization, str):
            return False
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer":
            return False
        device = self.devices.verify(token.strip())
        return device is not None and device.kind == "bridge"

    def handle(self, method: str, path: str, query: dict[str, str], authorization: str | None,
               body: bytes, too_large: bool) -> tuple[int, dict | None]:
        """Route one ``/v1`` request: (status, JSON body or None for no body)."""
        if not self._authorized(authorization):
            log.warning("bridge: rejected %s %s (bad or missing token)", method, path)
            return 401, {"error": "unauthorized"}
        if too_large:
            return 413, {"error": "body_too_large"}
        parts = [p for p in path.split("/") if p]
        if parts[:1] != ["v1"] or len(parts) < 2 or any(not bridge_api._ID.fullmatch(p)
                                                         for p in parts):
            return 404, {"error": "not_found"}
        try:
            if parts[1] == "sessions" and len(parts) >= 3:
                return self._session_route(method, parts[2], parts[3:], query, body)
            if parts[1] == "questions":
                if len(parts) == 2 and method == "POST":
                    return self._post_question(body)
                if len(parts) == 4 and parts[3] == "answer" and method == "GET":
                    return self._get_answer(parts[2], bridge_api.wait_s(query.get("wait")))
                if len(parts) == 3 and method == "DELETE":
                    return self._withdraw(parts[2], query.get("reason", ""))
        except BadRequest as e:
            return 400, {"error": "bad_request", "detail": str(e)}
        return 404, {"error": "not_found"}

    @staticmethod
    def _json(body: bytes) -> Any:
        try:
            return json.loads(body.decode("utf-8")) if body else {}
        except (UnicodeDecodeError, ValueError, RecursionError):   # deep nesting too
            raise BadRequest("body is not valid UTF-8 JSON") from None

    def _session_route(self, method: str, sid: str, rest: list[str], query: dict[str, str],
                       body: bytes) -> tuple[int, dict | None]:
        if not rest and method == "PUT":
            s = self._json(body)
            if not isinstance(s, dict):
                raise BadRequest("session must be an object")
            with self._state:
                self.laptop_sessions.pop(sid, None)
                self.laptop_sessions[sid] = _clean_session(s)
                while len(self.laptop_sessions) > MAX_SESSIONS:
                    del self.laptop_sessions[next(iter(self.laptop_sessions))]
                label = self.laptop_sessions[sid].get("label", "")
            log.info("laptop session %s live (%s)", sid, label)
            return 200, {"ok": True}
        if not rest and method == "DELETE":
            with self._state:
                self.laptop_sessions.pop(sid, None)
                self.inbox.pop(sid, None)
            return 200, {"ok": True}
        if rest == ["events"] and method == "POST":
            ev = self._json(body)
            if not isinstance(ev, dict):
                raise BadRequest("event must be an object")
            self.events.append({"session_id": sid,
                                **{k: v for k, v in ev.items() if isinstance(k, str)}})
            return 202, {"ok": True}
        if rest == ["inbox"] and method == "GET":
            deadline = time.monotonic() + bridge_api.wait_s(query.get("wait"))
            while True:
                gen = self._generation()
                with self._state:
                    box = self.inbox.get(sid)
                    msgs = list(box) if box else []
                    if box:
                        box.clear()
                if msgs:
                    return 200, {"messages": msgs}
                if not self._wait(gen, deadline):
                    return 204, None
        return 404, {"error": "not_found"}

    def _open_count(self) -> int:
        return sum(1 for i in self.store.list_items(state="needs-owner")
                   if i.source == LAPTOP_SOURCE and not self._expired(i))

    def _post_question(self, body: bytes) -> tuple[int, dict | None]:
        if not self.answerer_live():
            return 409, {"error": "tv_not_live"}
        b = self._json(body)
        if not isinstance(b, dict):
            raise BadRequest("body must be an object")
        sess = b.get("session")
        with self._state:
            reg = (self.laptop_sessions.get(str(sess.get("session_id")))
                   if isinstance(sess, dict) else None)
        raw = b.get("question")
        q = build_question(raw, sess, (reg or {}).get("cwd"), self.mcp_tools)
        if not _ITEM_ID_RE.fullmatch(q.id) or q.id in RESERVED_ITEM_IDS:
            raise BadRequest("question.id is not a valid item id")
        if q.kind not in EXACT_KINDS and any(o.id == TEXT_OPTION for o in q.options):
            raise BadRequest(f"question.options: {TEXT_OPTION!r} is reserved")
        session = _clean_session(sess)
        with self.desk_lock, self.store.write():
            try:
                self.store.get(q.id)
            except KeyError:
                pass
            else:
                return 409, {"error": "id_conflict"}   # never re-filed, never shadows another item
            if self._open_count() >= MAX_OPEN_QUESTIONS:
                return 429, {"error": "too_many_questions"}
            exp = b.get("expires_in", DEFAULT_EXPIRES_S)
            if not isinstance(exp, (int, float)) or isinstance(exp, bool) \
                    or not math.isfinite(exp):
                raise BadRequest("expires_in must be a number")
            exp = max(1.0, min(float(MAX_EXPIRES_S), float(exp)))
            self.store.save(item_from_question(q, raw, session, _iso(self.clock() + exp)))
        log.info("laptop question %s (%s) filed: %s", q.id, q.kind, q.title)
        self._notify()
        return 202, {"id": q.id, "status": "pending"}

    def _get_answer(self, qid: str, wait: int) -> tuple[int, dict | None]:
        deadline = time.monotonic() + wait
        while True:
            gen = self._generation()
            item = self._laptop(qid)
            if item is None:
                return 404, {"error": "unknown_question"}
            payload = answer_payload(item)
            if payload is not None:
                return 200, payload
            if item.state != "needs-owner":
                return 410, {"error": "gone"}
            if self._expired(item):
                with self.desk_lock:
                    if self._drop(qid, "laptop question expired"):
                        log.info("laptop question %s expired", qid)
                self._notify()
                continue        # re-read: dropped (410), or answered just before (200)
            if not self._wait(gen, deadline):
                return 204, None

    def _withdraw(self, qid: str, reason: str) -> tuple[int, dict | None]:
        with self.desk_lock:
            dropped = self._drop(qid, f"laptop question withdrawn ({WITHDRAW_REASONS.get(reason, reason[:32])})")
        if dropped:
            log.info("laptop question %s withdrawn (%s)", qid, reason[:32])
            self._notify()
        return 200, {"ok": True}
