"""Desk HTTP server: a small JSON API over the store, plus the static page.

Stdlib only. Every state change goes through ``Store.transition`` so the ledger
records it (``by: owner``).

``DeskHandler`` is composed of route mixins by concern, one module each: ``plumbing``
(PlumbingMixin: replies, guard, auth, body reads, dispatch), ``item_routes`` (ItemRoutesMixin:
items, answers, needs, projects, status, undo/later/bulk), ``lane_routes`` (LaneRoutesMixin: lane
actions, handoff, orchestrator tick), ``host_routes`` (HostRoutesMixin: lane hosts and the /v1
laptop bridge), ``voice_routes`` (VoiceRoutesMixin: hello, cookie sessions, TV keys, badge) and
``stream_routes`` (StreamRoutesMixin: SSE, push subscriptions, thread watch and host frames) and
``session_routes`` (SessionRoutesMixin: the sessions API, v0.13.0) and ``dragon_routes``
(DragonRoutesMixin: the pinned Dragon's store routes, v0.13.0) and ``planner_routes`` (PlannerRoutesMixin: the
planner and the pause toggle, v0.18.0). This module keeps the routing
table (``do_GET``/``_get``, ``do_POST``/``_post``, ``do_PUT``/``_put``, ``do_DELETE``), placement
(it reads ``place`` here) and ``make_server``.
"""
from __future__ import annotations

import logging
import os
import socket
import threading
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Mapping
from urllib.parse import parse_qs, unquote, urlsplit

from dragonos.brief import latest_brief
from dragonos.config import Config, config_dir
from dragonos.desk import access
from dragonos.desk.bridge_v1 import BridgeV1
from dragonos.desk.devices import DeviceRegistry
from dragonos.desk.events import EventHub
from dragonos.desk.host_routes import HostRoutesMixin
from dragonos.desk.hub_routes import CallWindow, HubRoutesMixin
from dragonos.desk.image_routes import ImageRoutesMixin
from dragonos.desk.item_routes import ItemRoutesMixin
from dragonos.desk import live_sessions as live_mod
from dragonos.desk.lane_routes import NO_LANE_VIEW, NO_ORCHESTRATOR, LaneRoutesMixin
from dragonos.desk.planner_routes import PlannerRoutesMixin
from dragonos.desk.plumbing import PlumbingMixin, _public_netloc
from dragonos.desk.dragon_routes import DRAGON_TOOLS, DragonRoutesMixin
from dragonos.desk.session_routes import (OWNER_COMMAND_PATH, SESSION_ACTIONS, SESSION_PROPOSALS,
                                          SessionRoutesMixin)
from dragonos.desk.sessions import Sessions
from dragonos.desk.stream_routes import StreamRoutesMixin
from dragonos.desk.threads import ThreadHub
from dragonos.desk.voice_routes import VOICE_POSTS, VoiceRoutesMixin
from dragonos.placement import Placement, ordered, role_word
from dragonos.lanes.dragon import LEASE_FILE, DragonLease, DragonTurns
from dragonos.lanes.records import SessionStore
from dragonos.lanes.runner import Runner
from dragonos.lanes.sessions import CONNECT_CALL_TIMEOUT
from dragonos.push import PushSender, SessionPusher
from dragonos.push_store import PushStore
from dragonos.store.items import Item
from dragonos.store.store import Store
from dragonos.voice.engine import VoiceEngine
from dragonos.voice.speech import NoTranscriber, SilentSpeaker

# re-exported: importers and tests use dragonos.desk.server.<name>
from dragonos.desk.answers import item_json
from dragonos.desk.plumbing import MAX_BODY, STATIC, Principal, _Reply
from dragonos.placement import place   # read by _placed; tests patch dragonos.desk.server.place

LOCAL_HOSTS = ("127.0.0.1", "localhost")
SESSION_TRANSPORT = ("watch", "unwatch", "stream")   # POST /api/sessions/<sid>/<one of these> (G4)
SESSION_MIRROR = "transcript"   # POST /api/sessions/<sid>/transcript: a session host's entries (Task 13)
log = logging.getLogger("dragonos.desk")
__all__ = ["DeskHandler", "item_json", "make_server", "STATIC"]   # item_json lives in answers


class DeskHandler(PlumbingMixin, ItemRoutesMixin, LaneRoutesMixin, HostRoutesMixin, VoiceRoutesMixin,
                  StreamRoutesMixin, SessionRoutesMixin, DragonRoutesMixin, ImageRoutesMixin,
                  PlannerRoutesMixin, HubRoutesMixin, BaseHTTPRequestHandler):
    server_version = "DragonOSDesk/0.1"
    store: Store
    lock: threading.Lock
    bind_host: str
    allowed_hosts: frozenset[str] = frozenset()   # Host values the desk answers to (make_server sets it)
    allowed_origins: frozenset[str] = frozenset()   # Origin values a write may carry (make_server sets it)
    runner: Runner | None = None
    cfg: Config | None = None   # make_server's config (placement without a runner)
    sessions: Sessions
    hub: EventHub
    threads: ThreadHub   # v0.13.0 G4: session thread frames, watchers and partials
    dragon_turns: DragonTurns   # v0.13.0 Task 10: Dragon's open owner turns (memory only)
    dragon_lease: DragonLease   # harden H3: which Dragon host process gets Dragon's work (persisted, H-R5)
    session_records: SessionStore   # the runner's, else one on the store (sessions run elsewhere)
    engine: VoiceEngine
    bridge: BridgeV1
    answer_hooks: Mapping[str, Callable[[Store, Item], None]] | None = None
    sync_errors: Callable[[], list[list[str]]] | None = None   # serve's SyncCycle.errors
    brief_status: Callable[[], str | None] | None = None   # serve's SyncCycle.brief_status
    principal: Principal | None = None   # this request's, set by _auth before its route runs
    pushes: PushStore | None = None   # push.yml (Plan 5b); None with push_key None: push is off
    push_key: str | None = None   # the VAPID public key the page subscribes with
    session_pusher: SessionPusher | None = None   # v0.13.0 Task 17: rings the phone on a session ask/done
    live: live_mod.LiveSessions | None = None   # v0.14.0: the live-session strip; None = off

    # -- plumbing -------------------------------------------------------
    def log_message(self, format, *args):  # noqa: A002 - keep the console quiet
        pass

    def finish(self) -> None:
        # One thread per request: close its store connection with it.
        try:
            super().finish()
        finally:
            self.store.close()

    def do_PUT(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        if not self._is_v1() and access.known("PUT", path):
            # Task 13: a session host's record goes under the remote-session lock, never the desk lock.
            self._dispatch(self._put, write=True, locked=not path.startswith("/api/sessions/"))
            return
        self._v1_or_405()

    def _put(self) -> None:
        """``PUT /api/lanes/<id>`` (a lane host's bearer): the host's lane record, mirrored into the box
        store. 200 ``{"lane"}``; 404 unknown item; 409 ``lane host mismatch``; 400 a bad record.
        ``PUT /api/sessions/<sid>``: a session host's record (``_host_session_put``, Task 13)."""
        parts = urlsplit(self.path).path.split("/")
        if len(parts) == 4 and parts[:3] == ["", "api", "sessions"]:
            self._host_session_put(parts[3])
            return
        if len(parts) != 4 or parts[:3] != ["", "api", "lanes"]:
            self._drain()
            raise _Reply(404, {"error": "not found"})
        body = self._read_json()
        item_id = unquote(parts[3])
        if body.get("item_id", item_id) != item_id:
            raise _Reply(400, {"error": "item_id does not match the path"})
        runner, role = self._host_runner(), self._host_role()
        lane = self._host_call(lambda: runner.mirror_lane(role, {**body, "item_id": item_id}))
        self._json(200, {"lane": asdict(lane)})

    def do_DELETE(self) -> None:  # noqa: N802
        self._v1_or_405()

    # -- GET ------------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        if self._is_v1():
            self._v1()
            return
        path = urlsplit(self.path).path
        if path == "/api/events":
            self._events()   # a long-lived stream: never under the desk lock
            return
        if path == "/badge":
            self._dispatch(self._badge, locked=False)
            return
        if path == "/api/host/work":
            self._dispatch(self._host_work, locked=False)   # a long-poll: never under the desk lock
            return
        if path == "/api/backups/latest":
            self._dispatch(self._backup_latest, locked=False)   # a big file: stream it unlocked
            return
        if path == "/api/live-sessions":
            self._dispatch(self._live_get, locked=False)   # v0.14.0: the registry has its own lock
            return
        if path == "/" or path.startswith("/static/"):
            self._dispatch(self._page, locked=False)   # v0.14.4: the page's files never wait on the store
            return
        if path.startswith("/api/images/"):
            self._dispatch(self._image_get, locked=False)   # v0.16.0: a file read by name, never the store's rows
            return
        if path == "/api/hub/cards":
            self._dispatch(self._hub_route)   # Hubs Phase 9: a hub device's own cards (hub_routes)
            return
        self._dispatch(self._get)

    def _page(self) -> None:
        """``/`` and ``/static/<name>`` (the allowlist): revalidated with an ETag (``no-cache``: never a stale tv.js
        after an upgrade, a 304 when nothing changed), gzipped text when asked (v0.14.4)."""
        path = urlsplit(self.path).path
        if path == "/":
            self._static("index.html", "text/html; charset=utf-8")
            return
        name = unquote(path[len("/static/"):])
        if name not in STATIC:  # allowlist: no "/", no "..", nothing else
            raise _Reply(404, {"error": "not found"})
        # the worker lives under /static/ but controls the whole origin (registered with scope "/")
        extra = {"Service-Worker-Allowed": "/"} if name == "sw.js" else None
        self._static(name, STATIC[name], headers=extra)

    def _get(self) -> None:
        url = urlsplit(self.path)
        path = url.path
        if path == "/api/projects":
            self._json(200, self._projects())
        elif path == "/api/items":
            q = {k: v[-1] for k, v in parse_qs(url.query).items() if v and v[-1]}
            items = self.store.list_items(state=q.get("state"), kind=q.get("kind"),
                                          project=q.get("project"))
            names, held, later = self._project_names(), self._held(), self._later_ids()
            self._json(200, [self._item_json(i, names, held, later) for i in items if not self._mail_hidden(i)])
        elif path.startswith("/api/items/") and path.count("/") == 3:
            item = self._item(path.rsplit("/", 1)[1])
            self._json(200, self._item_json(item, self._project_names(), self._held(), self._later_ids()))
        elif path.startswith("/api/items/") and path.count("/") == 4 and path.endswith("/lane"):
            item = self._item(path.split("/")[3])
            self._json(200, self.runner.view(item.id) if self.runner else dict(NO_LANE_VIEW))
        elif path.startswith("/api/items/") and path.count("/") == 4 and path.endswith("/ledger"):
            self._item_ledger(path.split("/")[3])
        elif path.startswith("/api/projects/") and path.count("/") == 4 and path.endswith("/ledger"):
            self._project_ledger(path.split("/")[3])
        elif path == "/api/status":
            self._json(200, self._status())
        elif path == "/api/planner":
            self._planner_get()   # v0.18.0 (planner_routes)
        elif path == "/api/orchestrator":
            self._json(200, self.runner.orchestrator_view() if self.runner
                       else dict(NO_ORCHESTRATOR))
        elif path == "/api/push/key":
            # Hearth G3 (R8): the quiet-hours window, read-only, for the phone's quiet line ("" when unset)
            quiet = getattr(self.cfg, "quiet_hours", "")
            self._json(200, {"key": self.push_key, "quiet_hours": quiet if isinstance(quiet, str) else ""})
        elif path == "/api/sessions":
            self._sessions_list()
        elif path == "/api/claude-home/accepted":
            self._claude_home_accepted()   # hook v3 I-1 (laptop and host tokens)
        elif path.startswith("/api/sessions/") and path.count("/") == 3:
            self._thread_get(unquote(path.split("/")[3]))
        elif path == "/api/brief":
            brief = latest_brief(self.store)
            self._json(200, {"date": brief[0], "text": brief[1]} if brief
                       else {"date": None, "text": ""})
        else:
            raise _Reply(404, {"error": "not found"})

    # -- the live-session strip (v0.14.0, read-only) ---------------------
    def _live_get(self) -> None:
        """``GET /api/live-sessions`` (tv, phone, desk): {"enabled", "sessions"}; off = enabled false, no rows."""
        if self.live is None:
            self._json(200, {"enabled": False, "sessions": []})
            return
        self._json(200, {"enabled": True, "sessions": self.live.view()})

    def _live_post(self) -> None:
        """``POST /api/live-sessions`` (a hook token): one session event (``start``, ``prompt``, ``notify``,
        ``answered``, ``stop`` or ``end``; ``live_sessions.EVENTS``). 404 while the strip is off; 400 a bad body;
        413 past ``live_sessions.MAX_BODY``."""
        if self.live is None:
            self._drain()
            raise _Reply(404, {"error": "not found"})
        body = self._read_json(limit=live_mod.MAX_BODY)
        try:
            result = self.live.record(body, self.principal.name if self.principal else "")
        except live_mod.LiveError as e:
            raise _Reply(400, {"error": str(e)}) from None
        self._json(200, result)

    def _placed(self, item: Item, roles: list[str]) -> Placement | None:
        """``Runner.placement``; without a runner (lanes off), ``place()`` with this host's capabilities
        and no remote ones (R12)."""
        if self.runner is not None:
            return self.runner.placement(item.id)
        try:
            project = self.store.get_project(item.project)
        except KeyError:
            return None
        return place(project, item, {self.cfg.host_role: list(self.cfg.capabilities)}, roles,
                     surface=self.cfg.surface)

    def _placement(self, item: Item) -> dict | None:
        """Where the item's lane runs and why (Plan 5e, R12), for items with a project; None otherwise.
        ``move_to`` is the first other lane role (placement order) from the lane record's host, else the
        placed role, offered only when the item has a lane record or a handoff note."""
        if not isinstance(item.project, str) or not item.project or self.cfg is None:
            return None
        try:
            return self._placement_json(item)
        except Exception as e:  # noqa: BLE001 - one odd item never makes /api/items 500
            log.warning("desk: no placement for %s: %s", item.id, e)
            return None

    def _placement_json(self, item: Item) -> dict | None:
        roles = list(dict.fromkeys(self.cfg.lane_hosts + self.cfg.remote_lane_hosts))
        placed = self._placed(item, roles)
        if placed is None:
            return None
        extra = item.extra if isinstance(item.extra, dict) else {}
        lane = None
        if self.runner is not None:
            try:
                lane = self.runner.lanes.get(item.id)
            except Exception:  # noqa: BLE001 - _needs_you already logged it
                lane = None
        move_to = None
        if lane is not None or extra.get("handoff"):
            here = lane.host if lane is not None else placed.role
            move_to = next((r for r in ordered(roles) if r != here), None)
        unpushed = extra.get("unpushed")
        reason = unpushed.get("reason") if isinstance(unpushed, dict) else None
        return {"role": placed.role, "where": role_word(placed.role), "reason": placed.reason,
                "needs": list(placed.needs), "pinned": placed.pinned, "fits": placed.fits,
                "move_to": move_to, "unpushed": reason if isinstance(reason, str) and reason else None}

    # -- POST -----------------------------------------------------------
    def do_POST(self) -> None:  # noqa: N802
        if self._is_v1():
            self._v1()
            return
        parts = urlsplit(self.path).path.split("/")
        if len(parts) == 3 and parts[:2] == ["", "api"] and parts[2] in VOICE_POSTS:
            # the TV's keys: the engine has its own lock (desk lock, then engine lock, never the reverse)
            self._dispatch(getattr(self, f"_voice_{parts[2]}"), write=True, locked=False)
            return
        if len(parts) == 5 and parts[:3] == ["", "api", "sessions"] and parts[4] in (*SESSION_TRANSPORT,
                                                                                   SESSION_MIRROR):
            # v0.13.0 G4: a thread's watch and a host's frame batches (Task 13: and its transcript entries,
            # under the remote-session lock) never wait on the desk lock (the
            # ThreadHub and the hub have their own locks; session records are files).
            self._dispatch(self._post, write=True, locked=False)
            return
        if parts in (["", "api", "sessions"], ["", "api", "sessions", OWNER_COMMAND_PATH]) or (
                len(parts) == 5 and parts[:3] == ["", "api", "sessions"]
                and (parts[4] in SESSION_ACTIONS or parts[4] == SESSION_PROPOSALS)):
            # v0.13.0 G6: a session start, send or reply may wait on the runner's loop (a client connect);
            # session records are files and the runner has its own loop: never under the desk lock.
            self._dispatch(self._post, write=True, locked=False)
            return
        if len(parts) == 4 and parts[:3] == ["", "api", "dragon"] and parts[3] in DRAGON_TOOLS:
            # v0.13.0 Task 10: Dragon's store tools may start a session (the runner's loop) or answer an item
            # (the desk lock, taken inside): never under the desk lock here.
            self._dispatch(self._post, write=True, locked=False)
            return
        if parts == ["", "api", "live-sessions"]:
            self._dispatch(self._live_post, write=True, locked=False)   # v0.14.0: hook token only (access)
            return
        if parts[:4] == ["", "api", "hub", "cards"]:
            # Hubs Phase 9: a hub device's own cards (hub_routes); the body is read before the route takes the desk lock
            self._dispatch(self._hub_route, write=True, locked=False)
            return
        if len(parts) == 5 and parts[:3] == ["", "api", "items"] and parts[4] == "images":
            # v0.16.0: an image attach reads up to 3 MiB before it takes the desk lock (the route takes it itself)
            self._dispatch(self._image_attach, write=True, locked=False)
            return
        if parts == ["", "api", "hello"]:
            # scrypt never runs under the desk lock; sessions and the hub have their own locks
            self._dispatch(self._hello, write=True, locked=False)
            return
        if len(parts) == 6 and parts[:3] == ["", "api", "items"] and parts[4:] == ["lane", "stop"]:
            # A stop waits out the lane's wrap-up turn and git (up to STOP_CALL_TIMEOUT): never under
            # the desk lock. The Runner has its own loop and the Store its own locks.
            self._dispatch(self._post, write=True, locked=False)
            return
        if ((len(parts) == 5 and parts[:3] == ["", "api", "items"] and parts[4] in ("answer", "undo", "later"))
                or parts == ["", "api", "bulk"]):
            # v0.12.2 G1/G2: a held answer, a Later and the bulk route go through the engine, which takes the
            # desk lock and then its own (lock order); ``_answer`` takes the desk lock itself for an immediate
            # answer.
            self._dispatch(self._post, write=True, locked=False)
            return
        self._dispatch(self._post, write=True)

    def _post(self) -> None:
        parts = urlsplit(self.path).path.split("/")
        if parts == ["", "api", "orchestrator", "tick"]:
            self._tick_now()
            return
        if parts == ["", "api", "bulk"]:
            self._bulk()
            return
        if parts == ["", "api", "push", "subscribe"]:
            self._push_subscribe()
            return
        if parts == ["", "api", "push", "unsubscribe"]:
            self._push_unsubscribe()
            return
        if len(parts) == 5 and parts[:3] == ["", "api", "sessions"] and parts[4] == SESSION_MIRROR:
            self._host_session_transcript(parts[3])
            return
        if len(parts) == 5 and parts[:3] == ["", "api", "sessions"] and parts[4] in SESSION_TRANSPORT:
            sid = unquote(parts[3])
            if parts[4] == "stream":
                self._session_stream(sid)
            else:
                self._session_watch(sid, parts[4] == "watch")
            return
        if parts == ["", "api", "sessions"]:
            self._session_new()
            return
        if parts == ["", "api", "sessions", OWNER_COMMAND_PATH]:
            self._owner_command()   # hook v3 H-R1: a phone or desk cookie only (access.SESSION_ROUTES)
            return
        if len(parts) == 4 and parts[:3] == ["", "api", "dragon"] and parts[3] in DRAGON_TOOLS:
            self._dragon_call(parts[3])
            return
        if len(parts) == 5 and parts[:3] == ["", "api", "sessions"] and parts[4] == SESSION_PROPOSALS:
            self._session_proposals(unquote(parts[3]))
            return
        if len(parts) == 5 and parts[:3] == ["", "api", "sessions"] and parts[4] in SESSION_ACTIONS:
            self._session_action(unquote(parts[3]), parts[4])
            return
        # ["", "api", "items", "<id>", "answer"] or [..., "<id>", "lane", "<action>"]
        if len(parts) == 5 and parts[:3] == ["", "api", "lanes"] and parts[4] == "transcript":
            self._host_transcript(parts[3])
        elif len(parts) == 5 and parts[:3] == ["", "api", "items"] and parts[4] == "answer":
            self._answer(parts[3])
        elif len(parts) == 5 and parts[:3] == ["", "api", "items"] and parts[4] == "undo":
            self._undo(parts[3])
        elif len(parts) == 5 and parts[:3] == ["", "api", "items"] and parts[4] == "later":
            self._later(parts[3])
        elif len(parts) == 5 and parts[:3] == ["", "api", "items"] and parts[4] == "handoff":
            self._handoff(parts[3])
        elif len(parts) == 5 and parts[:3] == ["", "api", "items"] and parts[4] == "needs":
            self._set_needs(parts[3])
        elif len(parts) == 5 and parts[:3] == ["", "api", "projects"] and parts[4] == "pause":
            self._project_pause(parts[3])   # v0.18.0 (planner_routes): phone and desk only (access)
        elif len(parts) == 5 and parts[:3] == ["", "api", "items"] and parts[4] == "mode":
            self._lane_mode(parts[3])
        elif len(parts) == 5 and parts[:3] == ["", "api", "items"] and parts[4] == "session":
            self._item_session(parts[3])   # v0.13.0 G9: Open a session on this (``/api/sessions/<sid>/task``
            #                                 is a SESSION_ACTIONS route above: Make it a task)
        elif (len(parts) == 6 and parts[:3] == ["", "api", "items"] and parts[4] == "lane"
              and parts[5] in self.LANE_ACTIONS):
            self._lane(parts[3], parts[5])
        else:
            self._drain()   # an unread body makes Windows reset the socket before the reply
            raise _Reply(404, {"error": "not found"})


def _host_forms(port: int, cfg: Config) -> tuple[set[str], set[str]]:
    """(ported, portless) Host values. Ported: the bind address, 127.0.0.1, localhost and every
    ``cfg.allowed_hosts`` name, each with the bound port (lower-cased, IPv6 literals bracketed).
    Portless (R4, the https proxy's form): each ``cfg.allowed_hosts`` name and ``public_url``'s host
    (``public_url``'s ``host:port`` goes in the ported set when the URL names a port)."""
    ported, portless = set(), set()
    for h in (*LOCAL_HOSTS, cfg.host, *cfg.allowed_hosts):
        h = h.strip().lower()
        if h.startswith("[") and h.endswith("]"):
            h = h[1:-1]
        ported.add(f"[{h}]:{port}" if ":" in h else f"{h}:{port}")
    for h in cfg.allowed_hosts:
        h = h.strip().lower()
        if h.startswith("[") and h.endswith("]"):
            h = h[1:-1]
        portless.add(f"[{h}]" if ":" in h else h)
    if cfg.public_url:
        parts = urlsplit(cfg.public_url)
        (ported if parts.port is not None else portless).add(parts.netloc.lower())
    return ported, portless


def _host_set(port: int, cfg: Config) -> frozenset[str]:
    """Host header values the desk accepts: ``_host_forms``' ported and portless values."""
    ported, portless = _host_forms(port, cfg)
    return frozenset(ported | portless)


def _origin_set(port: int, cfg: Config) -> frozenset[str]:
    """Origin values a write may carry: ``http://`` + each ported Host value, ``https://`` + each
    portless one, and ``public_url`` itself (its origin, port included when it names one)."""
    ported, portless = _host_forms(port, cfg)
    out = {f"http://{h}" for h in ported} | {f"https://{h}" for h in portless}
    if cfg.public_url:
        out.add(f"https://{_public_netloc(cfg)}")
    return frozenset(out)


class DeskServer(ThreadingHTTPServer):
    """The desk's HTTP server. ``request_queue_size`` is the listen backlog (``socketserver.TCPServer`` passes it to
    ``listen`` in ``server_activate``): the stdlib's 5 made Windows refuse page-asset connections once two browsers
    loaded at once (ERR_CONNECTION_REFUSED); 64 queues them."""
    request_queue_size = 64


def make_server(store: Store, cfg: Config, runner: Runner | None = None,
                devices: DeviceRegistry | None = None,
                hub: EventHub | None = None, engine: VoiceEngine | None = None,
                desk_lock: threading.Lock | None = None,
                bridge: BridgeV1 | None = None,
                answer_hooks: Mapping[str, Callable[[Store, Item], None]] | None = None,
                sync_errors: Callable[[], list[list[str]]] | None = None,
                brief_status: Callable[[], str | None] | None = None,
                pushes: PushStore | None = None, push_key: str | None = None,
                threads: ThreadHub | None = None, push_sender: PushSender | None = None,
                live: live_mod.LiveSessions | None = None,
                ) -> ThreadingHTTPServer:
    """A desk server bound to ``cfg.host:cfg.port`` (port 0 picks a free port).

    ``runner`` (already started) serves the lane endpoints; without one they answer
    "lanes are not running". The caller owns the runner's shutdown. ``devices`` verifies
    hello tokens; without one an empty in-memory registry does (no hello succeeds until a
    device is added to it). The server exposes ``server.devices``, ``server.sessions``,
    ``server.hub`` and ``server.desk_lock``, the lock every desk request but hello and the
    voice endpoints runs under (``desk_lock`` passes one in). ``hub`` carries
    ``/api/events``; without one the server makes its own (no bus bound: the caller binds it
    and closes it before ``server_close``).

    ``engine`` serves the TV endpoints (``/api/control``, ``/api/seen``, ``/api/choose``,
    ``/api/utterance``, ``/api/audio``,
    ``/badge``). Without one, make_server builds a ``VoiceEngine`` on this hub and desk lock with
    ``SilentSpeaker``, ``NoTranscriber`` and no state dir, and never starts its tick thread. A
    caller that needs its own engine (a fake clock, real speech) builds the hub, a
    ``threading.Lock()`` and the engine first, then passes the engine; make_server takes the hub
    and the desk lock from it::

        hub, lock = EventHub(), threading.Lock()
        engine = VoiceEngine(store, hub, cfg.voice, desk_lock=lock, clock=clock)
        server = make_server(store, cfg, engine=engine)   # hub= / desk_lock= may repeat them

    A ``hub`` or ``desk_lock`` that is not the engine's is a ValueError. The caller starts and
    closes the engine (``engine.close()`` before ``hub.close()``), the default one included;
    ``server.engine`` is it.

    ``bridge`` serves ``/v1`` (the laptop bridge). Without one, make_server builds a ``BridgeV1``
    on this store, hub, device registry, sessions and desk lock with ``cfg.voice.mcp_tools``. A
    ``bridge`` passed in brings its own sessions and device registry; its hub and desk lock must be
    the server's (ValueError otherwise). The caller starts it (``bridge.start()``: the expiry
    sweep) and closes it before ``hub.close()``; ``server.bridge`` is it.

    ``answer_hooks`` (``dragonos.adapters.plugin.answer_hooks``: item source -> the owner adapter's answer
    hook) go to every ``answer_item`` call of ``POST /api/items/<id>/answer``, and to the default engine
    make_server builds; an engine passed in brings its own.

    ``sync_errors`` (serve's ``SyncCycle.errors``) adds the git and import errors to ``/api/status``
    ``errors``; ``brief_status`` (serve's ``SyncCycle.brief_status``) is its ``brief_publish`` line (null
    without one).

    ``pushes`` (push.yml) and ``push_key`` (the VAPID public key) turn Web Push on: ``GET
    /api/push/key`` answers the key (null without one) and ``POST /api/push/subscribe`` stores a
    subscription for the session's device (409 ``push is off`` unless both are given).

    ``threads`` (v0.13.0 G4) carries the session thread frames; without one make_server builds a ``ThreadHub``
    on this hub. The thread routes read session records from ``runner.session_records`` (else a
    ``SessionStore`` on ``store``). With a runner, ``runner.on_thread`` becomes ``threads.on_frame`` (deltas
    included: serve never sets ``runner.on_delta``); ``server.threads`` is it. ``server.dragon_turns`` (Task 10)
    holds the pinned Dragon's open owner turns; every runner frame and host frame passes it first.
    ``server.dragon_lease`` (harden H3) is the Dragon host's poll lease (``lanes.dragon.DragonLease``).

    ``live`` (v0.14.0) is the live-session strip's registry. Only with ``cfg.live_sessions.enabled``: then
    make_server builds one on ``<config dir>/live-sessions.json`` unless one is passed; while it is off, a passed one
    is ignored (the routes answer as off). ``server.live`` is it (None when off)."""
    if engine is not None:
        if hub is not None and hub is not engine.hub:
            raise ValueError("make_server: hub is not the engine's hub")
        if desk_lock is not None and desk_lock is not engine.desk_lock:
            raise ValueError("make_server: desk_lock is not the engine's desk lock")
        hub, desk_lock = engine.hub, engine.desk_lock
    if bridge is not None:
        if hub is not None and hub is not bridge.hub:
            raise ValueError("make_server: hub is not the bridge's hub")
        if desk_lock is not None and desk_lock is not bridge.desk_lock:
            raise ValueError("make_server: desk_lock is not the bridge's desk lock")
        if devices is not None and devices is not bridge.devices:
            raise ValueError("make_server: devices is not the bridge's device registry")
        hub, desk_lock, sessions = bridge.hub, bridge.desk_lock, bridge.sessions
    else:
        sessions = Sessions(devices if devices is not None else DeviceRegistry(None))
    hub = hub if hub is not None else EventHub()
    desk_lock = desk_lock if desk_lock is not None else threading.Lock()
    if engine is None:
        engine = VoiceEngine(store, hub, cfg.voice, desk_lock=desk_lock, runner=runner,
                             speaker=SilentSpeaker(), transcriber=NoTranscriber(), state_dir=None,
                             answer_hooks=answer_hooks, capability_words=cfg.surface.capability_words)
    if bridge is None:
        bridge = BridgeV1(store, hub, sessions.registry, sessions, desk_lock=desk_lock,
                          mcp_tools=cfg.voice.mcp_tools)
    records = getattr(runner, "session_records", None)
    if not isinstance(records, SessionStore):
        records = SessionStore(store)
    if threads is None:
        threads = ThreadHub(hub, records=records)
    elif threads.hub is not hub:
        raise ValueError("make_server: threads is not on the server's hub")
    dragon_turns = DragonTurns()
    # Hook v3 H-R5: the lease survives a restart (``<store>/sessions/dragon-lease.json``); M-4: a Dragon start
    # handed to the holder keeps it across the connect call and the Claude home pull.
    dragon_lease = DragonLease.load(store.root / "sessions" / LEASE_FILE,
                                    start_hold=CONNECT_CALL_TIMEOUT + cfg.claude_home.start_wait_s)
    # Task 17 (G11): a session card or a long unwatched turn rings the phone; ``push_sender`` None = push off.
    session_pusher = (SessionPusher(push_sender, records, threads, cfg.sessions, quiet_hours=cfg.quiet_hours,
                                    public_url=cfg.public_url) if push_sender is not None else None)

    def on_thread(sid: str, frame: dict) -> None:
        if frame.get("type") == "answer":
            frame = {**frame, "by": "serve"}   # hook v3: the page hides a card only on serve's own answer
        dragon_turns.on_frame(sid, frame)   # an owner turn's done closes Dragon's window (Task 10)
        threads.on_frame(sid, frame)
        if session_pusher is not None:
            session_pusher.on_frame(sid, frame)   # never raises

    live_cfg = cfg.live_sessions
    if not live_cfg.enabled:
        live = None
    elif live is None:
        live = live_mod.LiveSessions(config_dir() / live_mod.FILE_NAME, stale_minutes=live_cfg.stale_minutes,
                                     max_sessions=live_cfg.max_sessions)

    if runner is not None and hasattr(runner, "on_thread"):
        runner.on_thread = on_thread   # every frame, deltas too (on_delta stays unset)
    handler = type("BoundDeskHandler", (DeskHandler,),
                   {"store": store, "lock": desk_lock, "bind_host": cfg.host.lower(),
                    "runner": runner, "cfg": cfg, "sessions": sessions, "hub": hub, "engine": engine,
                    "bridge": bridge, "answer_hooks": answer_hooks,
                    "threads": threads, "session_records": records, "dragon_turns": dragon_turns,
                    "dragon_lease": dragon_lease, "live": live, "hub_calls": CallWindow(),
                    "pushes": pushes, "push_key": push_key, "session_pusher": session_pusher,
                    "sync_errors": staticmethod(sync_errors) if sync_errors is not None else None,
                    "brief_status": staticmethod(brief_status) if brief_status is not None else None})
    attrs: dict = {}
    if ":" in cfg.host:  # an IPv6 literal such as ::1
        attrs["address_family"] = socket.AF_INET6
    if os.name == "nt":
        # On Windows SO_REUSEADDR lets a second server bind a port already in use and
        # share it silently; without it a second `dragonos serve` fails with OSError.
        attrs["allow_reuse_address"] = False
    server_class = type("DeskServer", (DeskServer,), attrs) if attrs else DeskServer
    server = server_class((cfg.host, cfg.port), handler)
    server.daemon_threads = True
    handler.allowed_hosts = _host_set(server.server_address[1], cfg)
    handler.allowed_origins = _origin_set(server.server_address[1], cfg)
    server.hub = hub
    server.devices = sessions.registry
    server.sessions = sessions
    server.desk_lock = desk_lock
    server.engine = engine
    server.bridge = bridge
    server.threads = threads
    server.dragon_turns = dragon_turns
    server.dragon_lease = dragon_lease
    server.live = live
    return server
