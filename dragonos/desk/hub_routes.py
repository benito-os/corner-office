"""A hub's own card routes (Hubs build Phase 9, offload design §1.1, §1.2), composed into ``DeskHandler`` as a mixin.

Only a ``hub`` device reaches them (``access.HUB_ROUTES``); its hub is the slug it was minted with, its projects are
``hubs.map.<hub>.projects`` read at request time (an unmapped hub, or one without a project, is 403). While config
``hubs.cards.enabled`` is off the three routes answer 404.

- ``POST /api/hub/cards``: files one card (``dragonos.hubcards``): 201 ``{id}``; the same key again: 200 ``{id,
  existing: true}``. 413 past 8 KiB; 429 past 60 calls a minute (this token) or past the hub's filing caps (with
  ``retry_after_s``); 409 ``too many open``.
- ``GET /api/hub/cards``: ``{open, answered, other_open}`` (``hubcards.rows``).
- ``POST /api/hub/cards/<id>/withdraw``: drops the hub's own card while it waits on the owner (by
  ``adapter:hub-<slug>``); 404 for a card that is not this hub's, 409 when it is not waiting.
"""
from __future__ import annotations

import datetime as _dt
import logging
import threading
import time
from collections import deque
from urllib.parse import unquote, urlsplit

from dragonos import clock, hubcards
from dragonos.config import queue_surface
from dragonos.desk.plumbing import _Reply
from dragonos.store.store import Conflict

log = logging.getLogger("dragonos.desk")

WINDOW_S = 60.0
READ_TIMEOUT_S = 5.0   # audit fix 4: a hub's body is read outside the desk lock, within this socket timeout


class CallWindow:
    """Calls per token in the last minute (memory only: a restart forgets it; the filing caps are read from the
    store)."""

    def __init__(self, limit: int = hubcards.CALLS_PER_MINUTE, clock=time.monotonic):
        self.limit = limit
        self.clock = clock
        self._lock = threading.Lock()
        self._calls: dict[str, deque] = {}

    def take(self, name: str) -> int | None:
        """Count one call by ``name``; None when it may go, else the seconds until it may."""
        now = self.clock()
        with self._lock:
            q = self._calls.setdefault(name, deque())
            while q and now - q[0] >= WINDOW_S:
                q.popleft()
            if len(q) >= self.limit:
                return max(1, int(WINDOW_S - (now - q[0])) + 1)
            q.append(now)
            if len(self._calls) > 4096:   # many revoked tokens: drop the idle ones
                for k in [k for k, v in self._calls.items() if not v]:
                    del self._calls[k]
            return None


class HubRoutesMixin:
    """The three hub card routes."""

    hub_calls: CallWindow | None = None

    def _hub_gate(self) -> tuple[str, tuple[str, ...]]:
        """(the caller's hub, its projects) once the routes are on and the hub is mapped; else the refusal. Counts
        the call against the token's minute."""
        cards = getattr(getattr(self.cfg, "hubs", None), "cards", None)
        if cards is None or not cards.enabled:
            if self.command == "POST":
                self._drain()
            raise _Reply(404, {"error": "not found"})
        principal = self.principal
        hub = getattr(principal, "hub", "") if principal is not None and principal.kind == "hub" else ""
        mapping = self.cfg.hubs.map.get(hub) if hub else None
        if mapping is None or not mapping.projects:
            if self.command == "POST":
                self._drain()
            raise _Reply(403, {"error": "hub not mapped", "fix": "add the hub and its projects to hubs.map"})
        window = self.hub_calls
        wait = window.take(principal.name) if window is not None else None
        if wait is not None:
            if self.command == "POST":
                self._drain()
            raise _Reply(429, {"error": f"over {hubcards.CALLS_PER_MINUTE} calls a minute", "retry_after_s": wait})
        return hub, tuple(mapping.projects)

    def _hub_body(self) -> dict:
        """The request body, read OUTSIDE the desk lock with a socket timeout (audit fix 4: a stalled hub never holds up
        the desk); 408 when it does not arrive in time."""
        try:
            self.connection.settimeout(READ_TIMEOUT_S)
        except (AttributeError, OSError):
            pass
        try:
            return self._read_json(limit=hubcards.REQUEST_MAX)
        except (TimeoutError, OSError):
            self.close_connection = True
            raise _Reply(408, {"error": "body not received in time"}) from None

    def _hub_now(self) -> _dt.datetime:
        return _dt.datetime.now(_dt.timezone.utc)

    def _hub_tz(self):
        try:
            return clock.zone(self.cfg.timezone)
        except ValueError:
            return None

    def _hub_cards_post(self) -> None:
        hub, projects = self._hub_gate()
        raw = self._hub_body()
        try:
            card = hubcards.check(raw, hub, self.principal.name, projects, queue_surface(self.cfg))
        except hubcards.CardRefused as e:
            raise _Reply(e.status, e.body) from None
        with self.lock:   # the desk lock, once the body is in (audit fix 4)
            self._hub_file(hub, card)

    def _hub_file(self, hub: str, card) -> None:
        limits = self.cfg.hubs.cards
        with self.store.write():
            try:
                existing = self.store.get(card.id)
            except KeyError:
                pass
            else:
                if hubcards.hub_of_item(existing) != hub:   # audit fix 5: never another hub's card or another item
                    raise _Reply(409, {"error": "id taken", "fix": "file it under another key"})
                self._json(200, {"id": card.id, "existing": True})
                return
            mine = hubcards.own_cards(self.store.list_items(source=hubcards.SOURCE), hub)
            now = self._hub_now()
            wait = hubcards.retry_after(mine, now, self._hub_tz(), limits.per_hour, limits.per_day)
            if wait is not None:
                raise _Reply(429, {"error": f"over the hub's card caps ({limits.per_hour} an hour, {limits.per_day} "
                                            "a day; withdrawn cards count)", "retry_after_s": wait})
            if hubcards.filed_counts(mine, now, self._hub_tz())[2] >= limits.max_open:
                raise _Reply(409, {"error": "too many open", "max_open": limits.max_open,
                                   "fix": "wait for answers, or withdraw a card the owner answered elsewhere"})
            item = hubcards.to_item(card)
            item.created = now.astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")   # the caps' clock (N1)
            self.store.save(item)
            raised = f", raised from {card.asked or 'none'}" if card.klass != card.asked else ""
            self.store.ledger(item.id, by=hubcards.by(hub),
                              note=f"filed by hub {hub} (device {self.principal.name}): class "
                                   f"{card.klass or 'none'}{raised}")
        log.info("desk: hub %s filed %s", hub, card.id)
        self._json(201, {"id": card.id})

    def _hub_cards_get(self) -> None:
        hub, projects = self._hub_gate()
        items = self.store.list_items(source=hubcards.SOURCE) + [
            it for p in projects for it in self.store.list_items(state="needs-owner", project=p)
            if it.source != hubcards.SOURCE]
        self._json(200, hubcards.rows(items, hub, projects, self._hub_now()))

    def _hub_card_withdraw(self, item_id: str) -> None:
        hub, _projects = self._hub_gate()
        self._hub_body()   # a body is read (and ignored) outside the desk lock: a POST always carries one
        with self.lock:
            self._hub_drop(hub, item_id)

    def _hub_drop(self, hub: str, item_id: str) -> None:
        try:
            item = self.store.get(item_id)
        except KeyError:
            raise _Reply(404, {"error": "not found"}) from None
        if hubcards.hub_of_item(item) != hub:
            raise _Reply(404, {"error": "not found"})
        if item.state != "needs-owner":
            raise _Reply(409, {"error": "not waiting", "state": item.state})
        try:
            self.store.transition(item.id, "dropped", by=hubcards.by(hub), note=hubcards.WITHDRAWN_NOTE,
                                  expect_state="needs-owner")
        except Conflict as c:
            raise _Reply(409, {"error": "not waiting", "state": c.actual}) from None
        self._json(200, {"id": item.id, "state": "dropped"})

    def _hub_route(self) -> None:
        """Dispatch ``/api/hub/cards`` and ``/api/hub/cards/<id>/withdraw`` (the table already checked the kind)."""
        parts = urlsplit(self.path).path.split("/")
        if parts == ["", "api", "hub", "cards"]:
            if self.command == "GET":
                self._hub_cards_get()
            else:
                self._hub_cards_post()
            return
        if len(parts) == 6 and parts[:4] == ["", "api", "hub", "cards"] and parts[5] == "withdraw" \
                and self.command == "POST":
            self._hub_card_withdraw(unquote(parts[4]))
            return
        if self.command == "POST":
            self._drain()
        raise _Reply(404, {"error": "not found"})
