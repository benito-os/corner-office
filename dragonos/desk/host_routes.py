"""Host routes of the desk server, composed into ``DeskHandler`` as a mixin: lane hosts' work polls
and transcripts, the backup download, and the /v1 laptop bridge.
"""
from __future__ import annotations

import datetime as _dt
import logging
import os
import re
import time
from dataclasses import asdict
from urllib.parse import parse_qs, unquote, urlsplit

from dragonos.bridge_api import MAX_BODY_BYTES
from dragonos.desk.devices import role_of
from dragonos.desk.plumbing import _Reply
from dragonos.lanes.dragon import DRAGON_LABEL, LEASE_HEADER, LEASE_REFUSED
from dragonos.lanes.hosts import HOME_LEDGER_KEY
from dragonos.lanes.remote import SESSION_HOST
from dragonos.lanes.errors import LaneForbidden
from dragonos.lanes.runner import LaneError, LaneInvalid, LaneNotFound, Runner
from dragonos.store.backup import BACKUP_DIR, last_backup
from dragonos.claudehome.boxlinks import AGENTS_RELINKED
from dragonos.claudehome.sync import GUARDED_BRANCH, GUARDED_UNDONE
from dragonos.clock import local_today
from dragonos.roles.record import agents_notice

AGENTS_LINES = {GUARDED_UNDONE: "undone", AGENTS_RELINKED: "relinked",   # Hubs build Phase 8
                GUARDED_BRANCH: "branch"}

log = logging.getLogger("dragonos.desk")

MAX_TRANSCRIPT_BODY = 2 * 1024 * 1024  # POST /api/lanes/<id>/transcript: up to 200 mirrored entries
MAX_HOST_WAIT = 30                     # GET /api/host/work?wait=: seconds a poll may wait
STREAM_CHUNK = 256 * 1024              # GET /api/backups/latest: bytes per write
MAX_FREE_CHARS = 32                    # harden K-1: a host's ``free=`` figure, cut to this
PULL_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")   # harden K-1: a host's ``pull=`` (UTC)


class HostRoutesMixin:
    """Lane hosts and the /v1 laptop bridge."""

    # -- /v1: the laptop bridge ------------------------------------------
    def _is_v1(self) -> bool:
        path = urlsplit(self.path).path
        return path == "/v1" or path.startswith("/v1/")

    def _v1_body(self) -> tuple[bytes, bool]:
        """(body, too_large): at most MAX_BODY_BYTES are kept; a larger body is drained (up to
        MAX_DRAIN, else the connection closes). A malformed length or chunked body is 400."""
        if self.headers.get("Transfer-Encoding") is not None:
            self.close_connection = True
            raise _Reply(400, {"error": "bad_content_length"})
        values = [v.strip() for v in self.headers.get_all("Content-Length") or []]
        if not values:
            return b"", False
        if not all(v.isdigit() for v in values) or len({int(v) for v in values}) != 1:
            self.close_connection = True
            raise _Reply(400, {"error": "bad_content_length"})
        length = int(values[0])
        if length > MAX_BODY_BYTES:
            self._drain()
            return b"", True
        return self.rfile.read(length), False

    def _v1(self) -> None:
        """Any verb on ``/v1/...``: the bridge's routes, outside the desk lock (its long-polls
        wait without it). Host guard only: the bridge authenticates with its device token."""
        try:
            if (self.headers.get("Host") or "").strip().lower() not in self._allowed_hosts():
                self._drain()
                raise _Reply(403, {"error": "forbidden host"})
            body, too_large = self._v1_body()
            url = urlsplit(self.path)
            query = {k: v[-1] for k, v in parse_qs(url.query).items() if v}
            status, data = self.bridge.handle(self.command, url.path, query,
                                              self.headers.get("Authorization"), body, too_large)
        except _Reply as e:
            self._json(e.status, e.body)
            return
        except ConnectionError:
            raise
        except Exception as e:  # noqa: BLE001 - always answer instead of dropping the socket
            log.exception("desk: %s %s failed", self.command, self.path)
            self.close_connection = True
            self._json(500, {"error": "internal", "detail": str(e)})
            return
        if data is None:
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
        else:
            self._json(status, data)

    # -- lane hosts -----------------------------------------------------
    def _host_runner(self) -> Runner:
        if self.runner is None:
            raise _Reply(409, {"error": "lanes are not running"})
        return self.runner

    @staticmethod
    def _host_call(fn):
        try:
            return fn()
        except LaneNotFound:
            raise _Reply(404, {"error": "not found"}) from None
        except LaneInvalid as e:
            raise _Reply(400, {"error": str(e)}) from None
        except LaneForbidden as e:   # hook v3 R-S6: no lane placed here
            raise _Reply(403, {"error": str(e)}) from None
        except LaneError as e:
            raise _Reply(409, {"error": str(e)}) from None

    def _host_work(self) -> None:
        """``GET /api/host/work?wait=<s>``: the lane host's work, at once when there is some, else after
        the next start/delivery/stop or ``wait`` seconds (0-30). Outside the desk lock; every poll
        marks the host seen (its liveness). ``caps=a,b`` (optional) is the host's capability words;
        an unknown word is a 400, an absent ``caps`` leaves the last list. ``sessions=1``: the role's session
        work (``{"sid", "action", "entry"}``) follows its lane work."""
        raw = parse_qs(urlsplit(self.path).query).get("wait", ["0"])[-1]
        try:
            wait = min(max(float(raw), 0.0), MAX_HOST_WAIT)
        except ValueError:
            raise _Reply(400, {"error": "wait must be a number of seconds"}) from None
        if wait != wait:   # NaN
            raise _Reply(400, {"error": "wait must be a number of seconds"})
        caps = None
        raw_caps = parse_qs(urlsplit(self.path).query, keep_blank_values=True).get("caps")
        if raw_caps is not None:
            caps = sorted({w for w in raw_caps[-1].split(",") if w})
            for w in caps:
                if w not in self.cfg.surface.capability_words:   # before the poll marks the host seen
                    raise _Reply(400, {"error": f"unknown capability: {w}"})
        # v0.13.0: ``sessions=1`` asks for the role's session work too (``SessionMixin.session_work``). A host
        # that does not say it never gets work it cannot take (and so never polls at once, again and again).
        sessions = parse_qs(urlsplit(self.path).query).get("sessions", ["0"])[-1] == "1"
        runner, role = self._host_runner(), self._host_role()
        # Harden H3 (D2, S-3): the Dragon host's token polls Dragon's work alone, and only the poll lease's holder
        # gets it (403 ``lease`` for any other: a Bash child of Dragon that read the token); every other host's
        # poll never carries Dragon's work. The Dragon host is not the role's liveness (its sessions host is).
        dragon = self._dragon_principal()
        lease = self.headers.get(LEASE_HEADER)
        if dragon and not self.dragon_lease.claim(lease):
            raise _Reply(403, {"error": LEASE_REFUSED})
        hosts, deadline = runner.hosts, time.monotonic() + wait
        self._host_memory(role, hosts, label=DRAGON_LABEL if dragon else role, line=not dragon)
        while True:
            if not dragon:
                hosts.seen(role, caps)
            since = hosts.generation   # before the look: a notify after it ends the wait at once
            if dragon:
                work = self._dragon_work(runner.session_work(role, pinned=True), lease) if sessions else []
            else:
                work = runner.host_work(role) + (runner.session_work(role, pinned=False) if sessions else [])
            left = deadline - time.monotonic()
            if work or left <= 0:
                break
            hosts.wait(left, since=since)
        if not dragon:
            hosts.seen(role)
        body: dict = {"work": work}
        usage = runner.host_usage(work)   # v0.12.0 D6: the box's figure, which the lane host enforces
        if usage:
            body["usage"] = usage
        self._json(200, body)

    def _host_memory(self, role: str, hosts, *, label: str | None = None, line: bool = True) -> None:
        """Task 14 (G10): ``memory=<line>`` is the host's Claude home desk line (empty clears it); each
        ``note=<line>`` a new conflict, written once to the ledger as ``<line> (<label>)`` (the role; the Dragon
        host's ``box-dragon``, whose desk line is not the role's: ``line`` False). Harden K-1: ``free`` and
        ``pull`` likewise (below)."""
        query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
        if line and "memory" in query:
            hosts.set_memory(role, query["memory"][-1].strip()[:300])
        # Harden K-1: ``free=<figure>`` and ``pull=<UTC ...Z>`` are the role's capacity figure and last Claude home
        # pull for the new-session sheet (empty clears; a pull that is not such a time is ignored). Not the Dragon
        # host's (``line`` False): its uid is not the role's sessions host.
        if line and "free" in query:
            hosts.set_free(role, query["free"][-1].strip()[:MAX_FREE_CHARS])
        if line and "pull" in query:
            pull = query["pull"][-1].strip()
            if not pull or PULL_RE.fullmatch(pull):
                hosts.set_pull(role, pull)
        for note in query.get("note", [])[:20]:
            note = note.strip()[:300]
            kind = AGENTS_LINES.get(note)
            if kind is not None:   # Hubs build Phase 8: a fixed agents/ line is also a notice (the line, never text)
                try:
                    agents_notice(self.store, kind, label or role, _dt.date.fromisoformat(local_today()))
                except Exception:  # noqa: BLE001 - the poll still answers
                    log.exception("desk: agents notice not filed")
            if note:
                try:
                    self.store.ledger_free(HOME_LEDGER_KEY, by="dragonos", note=f"{note} ({label or role})")
                except Exception:  # noqa: BLE001 - the poll still answers
                    log.exception("desk: Claude home note not written")

    def _host_transcript(self, raw_id: str) -> None:
        """``POST /api/lanes/<id>/transcript {entries}``: the host's transcript entries;
        ``{"appended": n, "last_seq": {run: n}}`` (D9: the host's mirror trims its queue by it)."""
        body = self._read_json(MAX_TRANSCRIPT_BODY)
        runner, role = self._host_runner(), self._host_role()
        item_id = unquote(raw_id)
        n, last_seq = self._host_call(lambda: runner.mirror_transcript(
            role, item_id, body.get("entries")))
        self._json(200, {"appended": n, "last_seq": last_seq})

    def _host_session_put(self, raw_sid: str) -> None:
        """``PUT /api/sessions/<sid>`` (a session host's bearer, Task 13): its record merged into serve's;
        ``{"session"}`` (the merged record)."""
        body = self._read_json()
        rec = self._mirror_session(self._host_role(), unquote(raw_sid), body)
        self._json(200, {"session": asdict(rec)})

    def _host_session_transcript(self, raw_sid: str) -> None:
        """``POST /api/sessions/<sid>/transcript {entries}`` (a session host's bearer, Task 13):
        ``{"appended": n, "last_seq": {run: n}}``, as the lanes' route."""
        body = self._read_json(MAX_TRANSCRIPT_BODY)
        n, last_seq = self._mirror_session_entries(self._host_role(), unquote(raw_sid), body.get("entries"))
        self._json(200, {"appended": n, "last_seq": last_seq})

    def _backup_latest(self) -> None:
        """``GET /api/backups/latest``: the newest ``backups/store-<date>.db``, streamed; 404 when none."""
        if role_of(self.principal) == SESSION_HOST:
            # v0.13.0 G2: the box session host's sessions may not read the store; a backup is the store.
            raise _Reply(403, {"error": "no store backups for the box session host"})
        date = last_backup(self.store)
        if date is None:
            raise _Reply(404, {"error": "no backup"})
        name = f"store-{date}.db"
        try:
            f = open(self.store.root / BACKUP_DIR / name, "rb")
        except OSError:
            raise _Reply(404, {"error": "no backup"}) from None
        with f:
            size = os.fstat(f.fileno()).st_size
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(size))
            self.send_header("Content-Disposition", f'attachment; filename="{name}"')
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            left = size
            while left > 0 and (chunk := f.read(min(STREAM_CHUNK, left))):
                self.wfile.write(chunk)
                left -= len(chunk)

    def _v1_or_405(self) -> None:
        if self._is_v1():
            self._v1()
            return
        self._drain()
        self._json(405, {"error": "method not allowed"})
