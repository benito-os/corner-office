"""Request plumbing of the desk server, composed into ``DeskHandler`` as a mixin: replies, the Host and
Origin guard, auth, body reads and the dispatch every route goes through.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import logging
import time
from dataclasses import dataclass
from importlib import resources
from urllib.parse import urlsplit

from dragonos.config import Config
from dragonos.desk import access
from dragonos.desk.devices import DRAGON_ROLE, role_of
from dragonos.desk.sessions import Session
from dragonos.lanes.dragon import LEASE_HEADER, LEASE_REFUSED, NOT_DRAGON

log = logging.getLogger("dragonos.desk")

MAX_BODY = 64 * 1024
MAX_DRAIN = 1024 * 1024  # oversized bodies up to this size are read and discarded
STATIC = {"client.js": "text/javascript; charset=utf-8",   # /static/<name>: the one page's files, nothing else
          "boot.js": "text/javascript; charset=utf-8",
          "desk.js": "text/javascript; charset=utf-8",
          "desk.css": "text/css; charset=utf-8",
          "tv.js": "text/javascript; charset=utf-8",
          "tv.css": "text/css; charset=utf-8",
          "card.js": "text/javascript; charset=utf-8",
          "brief.js": "text/javascript; charset=utf-8",
          "sessions.js": "text/javascript; charset=utf-8",
          "live.js": "text/javascript; charset=utf-8",   # v0.14.0: the live-session strip
          "planner.js": "text/javascript; charset=utf-8",   # v0.18.0: the planner and the Items status filter
          "card.css": "text/css; charset=utf-8",
          "tokens.css": "text/css; charset=utf-8",
          "dragon.svg": "image/svg+xml",
          "dragon-head.png": "image/png",
          "assets.json": "application/json; charset=utf-8",
          "manifest.webmanifest": "application/manifest+json",   # Plan 5b: the phone PWA
          "sw.js": "text/javascript; charset=utf-8",
          "offline.html": "text/html; charset=utf-8",   # v0.14.4: the worker's page for "can't reach the box"
          "icon-192.png": "image/png",
          "icon-512.png": "image/png",
          "atkinson-hyperlegible-400.woff2": "font/woff2",   # Hearth: self-hosted type (P8, ledger R5)
          "atkinson-hyperlegible-400-italic.woff2": "font/woff2",
          "atkinson-hyperlegible-700.woff2": "font/woff2",
          "brygada-1918-latin-wght-normal.woff2": "font/woff2",   # v0.12.2 T8: display face (ledger R17)
          "ibm-plex-mono-latin-400-normal.woff2": "font/woff2"}


def _web_bytes(name: str) -> bytes:
    return resources.files("dragonos.desk").joinpath("web", name).read_bytes()


# v0.14.4: the page and its files are revalidated (ETag + ``no-cache``), never stored blind: an upgrade still shows at
# the next open, and a phone on a slow link gets a 304 instead of ~450 KB. Text files go gzipped when the client asks.
GZIP_TYPES = ("text/", "application/json", "application/manifest+json", "image/svg+xml")
GZIP_MIN = 1024   # smaller bodies go as they are
_GZIPPED: dict[str, bytes] = {}   # etag -> gzipped body (the files change only with an upgrade, i.e. a restart)


def _etag(body: bytes) -> str:
    return '"' + hashlib.sha256(body).hexdigest()[:24] + '"'


def _gzipped(etag: str, body: bytes) -> bytes:
    hit = _GZIPPED.get(etag)
    if hit is None:
        hit = _GZIPPED[etag] = gzip.compress(body, compresslevel=6, mtime=0)
    return hit


def _etag_matches(header: str | None, *tags: str) -> bool:
    """``If-None-Match`` names one of ``tags`` (weak or strong), or is ``*``."""
    if not header:
        return False
    wanted = {t.strip().removeprefix("W/") for t in header.split(",")}
    return "*" in wanted or any(t in wanted for t in tags)


def _accepts_gzip(header: str | None) -> bool:
    """``Accept-Encoding`` names gzip (or ``*``) without ``q=0``."""
    for part in (header or "").split(","):
        name, _, params = part.strip().partition(";")
        if name.strip().lower() in ("gzip", "*"):
            q = params.strip().lower().replace(" ", "")
            return not (q.startswith("q=") and q[2:].rstrip("0").rstrip(".") in ("0", ""))
    return False


class _Reply(Exception):
    """Abort a request with a JSON error reply."""

    def __init__(self, status: int, body: dict):
        super().__init__(body)
        self.status = status
        self.body = body


@dataclass
class Principal:
    """Who a request comes from: a session's device, or a lane host by its bearer token (no session)."""
    kind: str
    name: str
    session: Session | None
    role: str = ""   # a host device's role (v0.13.0); read through devices.role_of, never directly
    dragon: bool = False   # harden H3 (D2): the Dragon host's token (a host of role box with the flag)
    hub: str = ""   # Hubs Phase 9: the hub slug a ``hub`` device is bound to ("" for every other principal)


def _public_netloc(cfg: Config | None) -> str:
    """``public_url``'s ``host[:port]``, lower-cased; "" without one."""
    url = cfg.public_url if cfg is not None else ""
    return urlsplit(url).netloc.lower() if url else ""


class PlumbingMixin:
    """Replies, guard, auth, body reads, dispatch."""

    def _send(self, status: int, body: bytes, ctype: str, *, no_store: bool,
              headers: dict[str, str] | None = None) -> None:
        self._access_log(status)
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        if no_store:
            self.send_header("Cache-Control", "no-store")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        try:
            self.end_headers()
            self.wfile.write(body)
        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError) as e:
            # The client went away mid-reply (a closed tab, a phone asleep): nothing to tell it.
            log.debug("desk: client went away during %s: %s", self.path, type(e).__name__)

    def _access_log(self, status: int) -> None:
        """v0.14.4: one line per non-2xx ``/api`` answer (method, path without its query, status, device, ms): 4xx at
        INFO, 5xx at WARNING. Never the query, a header, a cookie, a token or a body."""
        if 200 <= status < 300:
            return
        path = urlsplit(self.path or "").path
        if not (path == "/api" or path.startswith("/api/")):
            return
        started = getattr(self, "_started", None)
        ms = int((time.monotonic() - started) * 1000) if started is not None else -1
        principal = getattr(self, "principal", None)
        who = principal.name if principal is not None else "-"
        log.log(logging.WARNING if status >= 500 else logging.INFO, "desk: %s %s -> %d (%s, %d ms)",
                self.command, path[:200], status, who, ms)

    def _static(self, name: str, ctype: str, headers: dict[str, str] | None = None) -> None:
        """One of the page's files (v0.14.4): ``Cache-Control: no-cache`` with an ETag, 304 on a matching
        ``If-None-Match``, gzipped (its own ETag) for a text type when the client accepts it."""
        body = _web_bytes(name)
        etag = _etag(body)
        gz = (ctype.startswith(GZIP_TYPES) and len(body) >= GZIP_MIN
              and _accepts_gzip(self.headers.get("Accept-Encoding")))
        tag = etag[:-1] + '-gz"' if gz else etag
        extra = {"ETag": tag, "Cache-Control": "no-cache", "Vary": "Accept-Encoding", **(headers or {})}
        if _etag_matches(self.headers.get("If-None-Match"), tag):
            self.send_response(304)
            for k, v in extra.items():
                self.send_header(k, v)
            try:
                self.end_headers()
            except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
                pass
            return
        if gz:
            self._send(200, _gzipped(etag, body), ctype, no_store=False,
                       headers={"Content-Encoding": "gzip", **extra})
            return
        self._send(200, body, ctype, no_store=False, headers=extra)

    def _json(self, status: int, data, headers: dict[str, str] | None = None) -> None:
        body = json.dumps(data, default=str, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8", no_store=True,
                   headers=headers)

    def _allowed_hosts(self) -> frozenset[str]:
        return self.allowed_hosts

    def _guard(self, *, write: bool) -> None:
        """Refuse DNS-rebound reads and cross-origin writes."""
        allowed = self._allowed_hosts()
        if (self.headers.get("Host") or "").strip().lower() not in allowed:
            if write:
                self._drain()
            raise _Reply(403, {"error": "forbidden host"})
        if not write:
            return
        origin = self.headers.get("Origin")
        if origin is not None and origin.strip().lower() not in self.allowed_origins:
            self._drain()  # an unread body makes Windows reset the socket before the reply
            raise _Reply(403, {"error": "forbidden origin"})
        if self.headers.get_content_type() != "application/json":
            self._drain()
            raise _Reply(415, {"error": "Content-Type must be application/json"})

    def _secure(self) -> bool:
        """True when the request reached the desk over https: the proxy's first
        ``X-Forwarded-Proto`` value is ``https``, or the Host is ``public_url``'s. Either one is
        enough (R3); a spoofed header only marks the sender's own cookie ``Secure``."""
        proto = (self.headers.get("X-Forwarded-Proto") or "").split(",", 1)[0].strip().lower()
        if proto == "https":
            return True
        netloc = _public_netloc(self.cfg)
        return bool(netloc) and (self.headers.get("Host") or "").strip().lower() == netloc

    def _drain(self, limit: int = MAX_DRAIN) -> None:
        """Discard a refused body (up to ``limit`` bytes) so the client sees the reply, then close."""
        self.close_connection = True  # never parse a leftover body as a request
        try:
            remaining = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return
        if remaining > limit:
            return
        while remaining > 0 and (chunk := self.rfile.read(min(remaining, 65536))):
            remaining -= len(chunk)

    def _auth(self) -> Principal:
        """This request's principal, once the kind binding table lets it call this route: the cookie's
        session first, else an ``Authorization: Bearer`` laptop token (verified outside the desk lock).
        None is 401 ``hello first``; a kind the table refuses is 403; a route no kind has is 404."""
        method, path = self.command, urlsplit(self.path).path
        session = self._session()
        principal = (Principal(session.kind, session.device, session) if session is not None
                     else self._bearer())
        try:
            if principal is None:
                raise _Reply(401, {"error": "hello first"})
            if not access.allowed(principal.kind, method, path):
                if access.known(method, path):
                    raise _Reply(403, {"error": f"not allowed for {principal.kind}"})
                raise _Reply(404, {"error": "not found"})
            if principal.session is None and principal.dragon and role_of(principal) == DRAGON_ROLE:
                self._dragon_route(method, path)
        except _Reply:
            if method in ("POST", "PUT"):
                self._drain()   # an unread body makes Windows reset the socket before the reply
            raise
        self.principal = principal
        return principal

    def _dragon_route(self, method: str, path: str) -> None:
        """Hook v3 R-S5: the Dragon host's token is 403 ``NOT_DRAGON`` off ``access.DRAGON_HOST_ROUTES`` (a lane
        record or transcript, a handoff: a Bash child of Dragon that read the token writes nothing there), and
        every call it makes carries the poll lease's holder (403 ``lease``): checked here unless the route checks
        it itself (``access.DRAGON_SELF_LEASED``: the poll claims it, the others write the refusal's ledger line)."""
        if not access.dragon_allowed(method, path):
            raise _Reply(403, {"error": NOT_DRAGON})
        if access.dragon_self_leased(method, path):
            # Task 14 minor: a lease-less call is 403 before the route's 404/400 (it learns nothing of a sid),
            # except the poll (it claims the lease) and the routes that write the refusal's ledger line.
            ledgered = path.startswith("/api/dragon/") or path.endswith("/transcript")
            if not (method == "GET" and path == "/api/host/work") and not ledgered \
                    and not self.dragon_lease.check(self.headers.get(LEASE_HEADER)):
                raise _Reply(403, {"error": LEASE_REFUSED})
            return
        self._dragon_lease_seen()

    def _dragon_lease_seen(self, refused: str | None = None) -> None:
        """The Dragon token's call carries the poll lease's holder (403 ``lease``; ``refused``, when given, is written
        as a ledger line first), and is counted as heard from it. One check for ``_dragon_route`` and
        ``_dragon_gate`` (Task 14 minor: it was written twice)."""
        lease = self.headers.get(LEASE_HEADER)
        if not self.dragon_lease.check(lease):
            if refused:
                self._dragon_ledger(refused)
            raise _Reply(403, {"error": LEASE_REFUSED})
        self.dragon_lease.seen(lease)

    def _bearer(self) -> Principal | None:
        """The lane host (a laptop, or a host device with a known role), or a ``hook`` device (v0.14.0: the
        live-session hook; no role, and ``access`` lets it post only its events), or a ``hub`` device (Hubs Phase 9:
        no role, bound to one hub slug; ``access`` lets it post strip events and reach its own cards), named by
        ``Authorization: Bearer <token>``; any other kind's token is None."""
        scheme, _, token = (self.headers.get("Authorization") or "").strip().partition(" ")
        token = token.strip()
        if scheme.lower() != "bearer" or not token:
            return None
        device = self.sessions.registry.verify(token)
        if device is None:
            return None
        if device.kind == "hook":
            return Principal("hook", device.name, None)
        if device.kind == "hub":
            return Principal("hub", device.name, None, hub=getattr(device, "hub", "") or "")
        if role_of(device) is None:
            return None
        return Principal(device.kind, device.name, None, device.role, bool(getattr(device, "dragon", False)))

    def _host_role(self) -> str:
        """The caller's host role (``devices.role_of``): what its lane and work routes are scoped to."""
        role = role_of(self.principal)
        if role is None:
            raise _Reply(403, {"error": f"not allowed for {self.principal.kind}"})
        return role

    def _dispatch(self, route, *, write: bool = False, locked: bool = True) -> None:
        """Run ``route`` under the desk lock (``locked``; the voice endpoints run outside it), once the
        Host guard and, on every ``/api`` route but hello, ``_auth`` let it in (both outside the lock)."""
        self.principal = None   # a kept-alive connection's handler serves the next request too
        self._started = time.monotonic()
        try:
            self._guard(write=write)
            if access.guarded(self.command, urlsplit(self.path).path):
                self._auth()
            if locked:
                with self.lock:  # one request at a time touches the store
                    route()
            else:
                route()
        except _Reply as e:
            self._json(e.status, e.body)
        except ConnectionError:
            raise
        except Exception as e:  # noqa: BLE001 - always answer instead of dropping the socket
            log.exception("desk: %s %s failed", self.command, self.path)
            self.close_connection = True
            self._json(500, {"error": "internal", "detail": str(e)})

    def _read_json(self, limit: int = MAX_BODY) -> dict:
        """The request body as a JSON object, within ``limit`` bytes (MAX_BODY)."""
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            self.close_connection = True
            raise _Reply(400, {"error": "missing or bad Content-Length"}) from None
        if length < 0:
            self.close_connection = True
            raise _Reply(400, {"error": "bad Content-Length"})
        if length > limit:
            self._drain(max(MAX_DRAIN, 2 * limit))
            raise _Reply(413, {"error": "body too large", "limit": limit})
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):   # deep nesting too
            raise _Reply(400, {"error": "body is not JSON"}) from None
        if not isinstance(data, dict):
            raise _Reply(400, {"error": "body must be a JSON object"})
        return data
