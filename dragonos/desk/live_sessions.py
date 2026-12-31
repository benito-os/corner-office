"""The live-session strip's registry (v0.14.0, read-only): which Claude Code sessions are running where.

A ``hook`` device's Claude Code hook (``deploy/hooks/dragon-live-hook.py`` on a laptop or box session,
``deploy/hooks/dragon-hub-hook.py`` on a hub) posts one small event per session change; the phone and the desk
read the list back. Six events (v0.18.0): ``start`` and ``prompt`` (running), ``notify`` (needs you), ``stop``
(idle), ``answered`` (needs you back to running, never a new row) and ``end`` (the row goes). A known row changes
only for the device that set it (a renamed device's old rows only age out). It is memory plus one JSON file in the
config dir (``live-sessions.json``, written atomically) so a serve restart keeps the strip. Only what the strip
shows is kept: never a cwd path, a transcript or a prompt.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Callable

log = logging.getLogger("dragonos.desk.live_sessions")

FILE_NAME = "live-sessions.json"
MAX_BODY = 4 * 1024                       # a hook event is a few hundred bytes
HOST_RE = re.compile(r"[a-z][a-z0-9-]{0,23}")   # a short word: box, laptop
SID_RE = re.compile(r"[A-Za-z0-9_-]{1,80}")
URL_PREFIX = "https://claude.ai/code/"
URL_RE = re.compile(r"https://claude\.ai/code/[A-Za-z0-9_./?=&%-]{1,200}")
MAX_PROJECT = 80
MAX_TITLE = 120
STATUS = {"start": "running", "notify": "needs you", "stop": "idle",   # "end" removes the session
          "prompt": "running"}            # v0.18.0: a prompt was submitted, so a turn runs again
ANSWERED = "answered"                     # v0.18.0: needs you -> running for the same device; nothing else
EVENTS = (*STATUS, ANSWERED, "end")
SHORT_SID = 12


class LiveError(ValueError):
    """A refused hook event (the route answers 400 with its text)."""


def _project(raw) -> str:
    """The folder basename only: any path (either slash) is stripped, then trimmed to one short line."""
    if raw is None or raw == "":
        return ""
    if not isinstance(raw, str):
        raise LiveError("project must be a string")
    name = re.split(r"[\\/]", raw.strip().rstrip("\\/"))[-1]
    name = " ".join(name.split())[:MAX_PROJECT]
    return "" if name in (".", "..") else name


def _title(raw) -> str:
    if raw is None or raw == "":
        return ""
    if not isinstance(raw, str):
        raise LiveError("title must be a string")
    return " ".join(raw.split())[:MAX_TITLE]   # one line: newlines and runs of spaces fold to one space


def _url(raw) -> str:
    """Kept only when it is a claude.ai/code link (anything else is dropped, not refused)."""
    if not isinstance(raw, str) or not raw.startswith(URL_PREFIX):
        return ""
    return raw if URL_RE.fullmatch(raw) else ""


def parse_event(body: dict) -> dict:
    """The hook body checked and trimmed: {host, session_id, event, project, title, url}. LiveError when bad."""
    if not isinstance(body, dict):
        raise LiveError("body must be a JSON object")
    host, sid, event = body.get("host"), body.get("session_id"), body.get("event")
    if not isinstance(host, str) or not HOST_RE.fullmatch(host):
        raise LiveError("host must be a short lower-case word")
    if not isinstance(sid, str) or not SID_RE.fullmatch(sid):
        raise LiveError("session_id must match [A-Za-z0-9_-]{1,80}")
    if event not in EVENTS:
        raise LiveError(f"event must be one of {', '.join(EVENTS)}")
    return {"host": host, "session_id": sid, "event": event, "project": _project(body.get("project")),
            "title": _title(body.get("title")), "url": _url(body.get("url"))}


class LiveSessions:
    """Thread-safe registry of live sessions, keyed by (host, session_id)."""

    def __init__(self, path: Path | None, *, stale_minutes: int = 240, max_sessions: int = 20,
                 clock: Callable[[], float] = time.time):
        self.path = path
        self.stale_s = max(1, int(stale_minutes)) * 60
        self.max_sessions = max(1, int(max_sessions))
        self.clock = clock
        self._lock = threading.Lock()
        self._rows: dict[str, dict] = {}
        self._load()

    @staticmethod
    def _key(host: str, sid: str) -> str:
        return f"{host}/{sid}"

    def _load(self) -> None:
        if self.path is None:
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as e:
            log.warning("live sessions: %s unreadable, starting empty: %s", self.path, e)
            return
        rows = data.get("sessions") if isinstance(data, dict) else None
        for row in rows if isinstance(rows, list) else []:
            try:
                ev = parse_event({**row, "event": "start"})
                status = row.get("status") if row.get("status") in STATUS.values() else "running"
                seen = float(row["last_seen"])
                device = str(row.get("device", ""))[:32]
            except (LiveError, KeyError, TypeError, ValueError):
                continue
            self._rows[self._key(ev["host"], ev["session_id"])] = {
                **{k: ev[k] for k in ("host", "session_id", "project", "title", "url")},
                "status": status, "last_seen": seen, "device": device}

    def _save(self) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(json.dumps({"sessions": list(self._rows.values())}, ensure_ascii=False),
                           encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError as e:   # the strip is a convenience: a full disk never fails the hook's POST
            log.warning("live sessions: could not write %s: %s", self.path, e)

    def _prune(self, now: float) -> None:
        for key in [k for k, r in self._rows.items() if now - r["last_seen"] > self.stale_s]:
            del self._rows[key]
        while len(self._rows) > self.max_sessions:
            oldest = min(self._rows, key=lambda k: self._rows[k]["last_seen"])
            del self._rows[oldest]

    def record(self, body: dict, device: str) -> dict:
        """Apply one hook event (``parse_event`` checks it). Returns {"ok", "status"}; status None after end and
        after an ``answered`` for an unknown session."""
        ev = parse_event(body)
        now = self.clock()
        key = self._key(ev["host"], ev["session_id"])
        with self._lock:
            old = self._rows.get(key)
            if old is not None and old.get("device", "") != str(device)[:32]:
                # v0.18.0: a known row changes only for the device that set it (every event, start and notify
                # included), so one hook token cannot take over, hide or end another device's session. Side effect:
                # rows of a device that was renamed or re-minted under another name only age out (stale_minutes)
                status = old["status"]
            elif ev["event"] == "end":
                self._rows.pop(key, None)
                status = None
            elif ev["event"] == ANSWERED:
                # v0.18.0: the one event that hides a waiting session, so only the device that set the row may
                # clear it (a hub's token cannot clear a row the laptop's hook set)
                old = self._rows.get(key)
                if old is None:
                    status = None                                  # never creates a row
                elif old["status"] == "needs you" and old.get("device", "") == str(device)[:32]:
                    old.update(status="running", last_seen=now, url=ev["url"] or old["url"])
                    status = "running"
                else:
                    status = old["status"]                         # unchanged, last_seen not refreshed
            else:
                old = self._rows.get(key, {})
                status = STATUS[ev["event"]]
                self._rows[key] = {
                    "host": ev["host"], "session_id": ev["session_id"],
                    # a later event without them keeps what the start said
                    "project": ev["project"] or old.get("project", ""),
                    "title": ev["title"] or old.get("title", ""),
                    "url": ev["url"] or old.get("url", ""),
                    "status": status, "last_seen": now, "device": str(device)[:32]}
            self._prune(now)
            self._save()
        return {"ok": True, "status": status}

    def view(self) -> list[dict]:
        """The page's rows: needs-you first, then newest first. ``session_id`` is shortened."""
        now = self.clock()
        with self._lock:
            before = len(self._rows)
            self._prune(now)
            if len(self._rows) != before:
                self._save()
            rows = list(self._rows.values())
        rows.sort(key=lambda r: (r["status"] != "needs you", -r["last_seen"]))
        return [{"host": r["host"], "session_id": r["session_id"][:SHORT_SID], "project": r["project"],
                 "title": r["title"], "status": r["status"], "url": r["url"] or None,
                 "last_seen": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(r["last_seen"])),
                 "age_s": max(0, int(now - r["last_seen"]))} for r in rows]
