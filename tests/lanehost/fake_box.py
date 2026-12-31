"""An in-process stand-in for the box's lane-host routes (Plan 5 Task 5), on port 0.

Speaks ``GET /api/host/work``, ``GET /api/items/<id>``, ``GET /api/projects``, ``PUT /api/lanes/<id>``,
``POST /api/lanes/<id>/transcript`` and ``GET /api/backups/latest`` from in-memory state, with the
real routes' shapes (dragonos/desk/server.py, dragonos/lanes/runner.py; D9: a transcript POST drops
an entry whose ``(run, seq)`` is at or below the stored one and answers ``last_seq``). ``down`` answers 503 to
everything; ``fail(method, prefix, status)`` answers ``status`` to the next matching request.
"""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

TOKEN = "t-l"
DELIVERY_KINDS = ("delivery", "queued")


class FakeBox:
    def __init__(self, token: str = TOKEN):
        self.token = token
        self.items: dict[str, dict] = {}       # item id -> item_json shape
        self.projects: list[dict] = []         # /api/projects rows
        self.lanes: dict[str, dict] = {}       # item id -> the last PUT record
        self.transcripts: dict[str, list] = {}
        self.ledger: list[tuple[str, str]] = []  # (item id, note) from {"kind": "ledger"} entries
        self.work: list[dict] = []             # handed out (and cleared) by the next work poll
        self.keep_work = False                 # True: every poll hands out the same work
        self.usage: dict[str, dict] = {}       # v0.12.0 D6: the work reply's usage (sent when set)
        self.backup: tuple[str, bytes] | None = None   # (date, bytes) for /api/backups/latest
        self.down = False
        self.seen: list[tuple] = []            # ("PUT", id, record) / ("entry", id, entry), in order
        # v0.13.0 Task 12: serve's session records (GET /api/sessions/<sid>) and the frame batches a session
        # host posted (POST /api/sessions/<sid>/stream), as (sid, body).
        self.sessions: dict[str, dict] = {}
        self.streams: list[tuple[str, dict]] = []
        self.session_puts: list[tuple[str, dict]] = []      # PUT /api/sessions/<sid> bodies, in order
        self.session_entries: list[tuple[str, dict]] = []   # POST /api/sessions/<sid>/transcript entries
        self.requests: list[dict] = []         # method, path, headers of every answered request
        self._fails: list[list] = []
        self.lock = threading.Lock()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(self))
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       kwargs={"poll_interval": 0.05}, daemon=True)

    @property
    def url(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}"

    def fail(self, method: str, prefix: str, status: int, times: int = 1, body: dict | None = None) -> None:
        """The next ``times`` matching requests answer ``status`` (with ``body`` when given)."""
        with self.lock:
            self._fails.append([method, prefix, status, times, body])

    def add_item(self, item_id: str, project: str = "p", **fields) -> None:
        self.items[item_id] = {
            "id": item_id, "kind": "task", "state": "open", "title": f"Do {item_id}", "body": "",
            "project": project, "source": None, "source_path": None, "class": None,
            "major": False, "options": [], "deliverables": [], "created": "", "updated": "",
            "answer": None, "extra": {}, "needs_you": False, "lane_state": None, **fields}

    def add_project(self, slug: str, paths: dict, host: str = "laptop",
                    placement: str | None = None) -> None:
        row = {"slug": slug, "name": slug.upper(), "goal": "", "progress": "",
               "next": "", "host": host, "sync": "vps", "private": False,
               "paths": dict(paths), "needs_input": 0}
        if placement is not None:     # None: a pre-5e box row without the key
            row["placement"] = placement
        self.projects.append(row)

    def events(self, kind: str | None = None) -> list[tuple]:
        with self.lock:
            return [e for e in self.seen if kind is None or e[0] == kind]

    def start(self) -> "FakeBox":
        self.thread.start()
        return self

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    # -- request handling (under self.lock) -------------------------------
    def _failure(self, method: str, path: str) -> tuple[int, dict | None] | None:
        if self.down:
            return 503, None
        for f in self._fails:
            if f[0] == method and path.startswith(f[1]) and f[3] > 0:
                f[3] -= 1
                return f[2], f[4]
        return None

    def handle(self, method: str, path: str, query: dict, body):
        """(status, json body | (filename, bytes))"""
        failure = self._failure(method, path)
        if failure is not None:
            status, out = failure
            return status, out if out is not None else {"error": "box says no" if status < 500 else "box down"}
        parts = path.split("/")
        if method == "GET" and path == "/api/host/work":
            work = list(self.work)
            if not self.keep_work:   # keep_work: hand the same work out again (an unacked box)
                self.work = []
            return 200, ({"work": work, "usage": dict(self.usage)} if self.usage else {"work": work})
        if len(parts) >= 4 and parts[:3] == ["", "api", "sessions"]:
            sid = unquote(parts[3])
            if method == "GET" and len(parts) == 4:
                rec = self.sessions.get(sid)
                return (200, {"session": dict(rec), "entries": [], "partial": None}) if rec                     else (404, {"error": "not found"})
            if method == "PUT" and len(parts) == 4:   # harden Task 6 fix r1: a session host's record
                self.session_puts.append((sid, body))
                return 200, {"session": body}
            if method == "POST" and len(parts) == 5 and parts[4] == "transcript":
                entries = body.get("entries") if isinstance(body, dict) else []
                self.session_entries.extend((sid, e) for e in entries or [])
                return 200, {"appended": len(entries or []), "last_seq": {}}
            if method == "POST" and len(parts) == 5 and parts[4] == "stream":
                self.streams.append((sid, body))
                return 200, {"ok": True, "frames": len(body.get("frames") or [])}
        if method == "GET" and path == "/api/projects":
            return 200, list(self.projects)
        if method == "GET" and len(parts) == 4 and parts[:3] == ["", "api", "items"]:
            item = self.items.get(unquote(parts[3]))
            return (200, dict(item)) if item else (404, {"error": "not found"})
        if method == "GET" and path == "/api/backups/latest":
            if self.backup is None:
                return 404, {"error": "no backup"}
            date, data = self.backup
            return 200, (f"store-{date}.db", data)
        if len(parts) >= 4 and parts[:3] == ["", "api", "lanes"]:
            item_id = unquote(parts[3])
            if item_id not in self.items:
                return 404, {"error": "not found"}
            if method == "PUT" and len(parts) == 4:
                current = self.lanes.get(item_id)
                if not isinstance(body, dict) or body.get("host") != "laptop" or (
                        current is not None and current.get("host") != "laptop"):
                    return 409, {"error": "lane host mismatch"}
                record = {**body, "item_id": item_id}
                self.lanes[item_id] = record
                self.seen.append(("PUT", item_id, record))
                return 200, {"lane": record}
            if method == "POST" and len(parts) == 5 and parts[4] == "transcript":
                entries = body.get("entries") if isinstance(body, dict) else None
                if not isinstance(entries, list) or len(entries) > 200:
                    return 400, {"error": "entries must be a list"}
                appended = 0
                for entry in entries:
                    if entry.get("kind") == "ledger":
                        self.ledger.append((item_id, entry.get("note")))
                        self.seen.append(("ledger", item_id, entry.get("note")))
                        continue
                    if entry.get("kind") in DELIVERY_KINDS:
                        continue
                    key = _run_seq(entry)
                    if key is not None and key[1] <= self._last_seq(item_id).get(key[0], 0):
                        continue   # D9: the real LaneStore.append drops it as a duplicate
                    self.transcripts.setdefault(item_id, []).append(entry)
                    self.seen.append(("entry", item_id, entry))
                    appended += 1
                return 200, {"appended": appended, "last_seq": self._last_seq(item_id)}
        return 404, {"error": "not found"}

    def _last_seq(self, item_id: str) -> dict[str, int]:
        """The highest seq per run in the item's transcript (test code may seed ``transcripts``)."""
        last: dict[str, int] = {}
        for entry in self.transcripts.get(item_id, []):
            key = _run_seq(entry)
            if key is not None and key[1] > last.get(key[0], 0):
                last[key[0]] = key[1]
        return last


def _run_seq(entry) -> tuple[str, int] | None:
    run, seq = (entry.get("run"), entry.get("seq")) if isinstance(entry, dict) else (None, None)
    if isinstance(run, str) and run and isinstance(seq, int) and not isinstance(seq, bool) \
            and seq >= 1:
        return run, seq
    return None


def _handler(box: FakeBox):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):   # quiet test output
            pass

        def _serve(self, method: str):
            url = urlsplit(self.path)
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            body = None
            if raw:
                try:
                    body = json.loads(raw.decode("utf-8"))
                except ValueError:
                    self._reply(400, {"error": "bad json"})
                    return
            if url.path == "/api/host/work" and not box.work and not box.down:
                # A long-poll with nothing to do: wait a little (the real box waits up to 30 s).
                wait = parse_qs(url.query).get("wait", ["0"])[-1]
                time.sleep(min(float(wait or 0), 0.2))
            with box.lock:
                box.requests.append({"method": method, "path": url.path, "query": url.query,
                                     "headers": dict(self.headers.items())})
                if self.headers.get("Authorization") != f"Bearer {box.token}":
                    status, out = 401, {"error": "unauthorized"}
                else:
                    status, out = box.handle(method, url.path, parse_qs(url.query), body)
            self._reply(status, out)

        def _reply(self, status: int, out):
            if isinstance(out, tuple):
                name, data = out
                self.send_response(status)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Content-Disposition", f'attachment; filename="{name}"')
                self.end_headers()
                self.wfile.write(data)
                return
            data = json.dumps(out).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):  # noqa: N802
            self._serve("GET")

        def do_PUT(self):  # noqa: N802
            self._serve("PUT")

        def do_POST(self):  # noqa: N802
            self._serve("POST")

    return Handler
