"""A fake GitHub REST API for the github adapter tests: an ``http.server`` on a thread serving canned JSON
per ``(method, path with query)`` and recording every request as ``(method, path, body, headers)``.

An unknown route answers 404 ``{"message": "Not Found"}``."""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeGitHub:
    def __init__(self) -> None:
        self.routes: dict[tuple[str, str], tuple[int, object, dict]] = {}
        self.requests: list[tuple[str, str, object, dict]] = []
        self.delays: dict[tuple[str, str], float] = {}   # (method, path) -> seconds to wait before answering
        self._lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def _serve(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                body = json.loads(raw.decode("utf-8")) if raw else None
                with fake._lock:
                    fake.requests.append((self.command, self.path, body, dict(self.headers)))
                    status, payload, extra = fake.routes.get((self.command, self.path),
                                                             (404, {"message": "Not Found"}, {}))
                    delay = fake.delays.get((self.command, self.path), 0.0)
                if delay:
                    time.sleep(delay)
                data = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                for k, v in extra.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_PUT = do_PATCH = do_POST = _serve

            def log_message(self, *args) -> None:   # quiet
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}"

    def start(self) -> "FakeGitHub":
        self.thread.start()
        return self

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def route(self, method: str, path: str, status: int, body: object, headers: dict | None = None) -> None:
        with self._lock:
            self.routes[(method, path)] = (status, body, dict(headers or {}))

    def calls(self, method: str | None = None) -> list[tuple[str, str, object, dict]]:
        with self._lock:
            return [r for r in self.requests if method is None or r[0] == method]

    # -- canned repos -----------------------------------------------------------------------------------

    def repo_meta(self, repo: str, pushed_at: str | None, *, status: int = 200) -> None:
        """Serve ``GET /repos/<repo>`` (v0.18.0 planner: the repo's ``pushed_at``)."""
        self.route("GET", f"/repos/{repo}", status,
                   {"full_name": repo, "pushed_at": pushed_at} if status == 200 else {"message": "Not Found"})


    def repo(self, repo: str, prs: list[dict], closed: list[dict] | None = None, *, status: int = 200) -> None:
        """Serve ``repo``'s open list (``prs``: dicts with number, head, and optionally title, author, draft,
        mergeable, checks in success|failure|pending|none, labels, files) and its closed list
        (``closed``: dicts with number, head, merged). ``status`` other than 200 makes the open list fail."""
        if status != 200:
            self.route("GET", f"/repos/{repo}/pulls?state=open&per_page=100", status,
                       {"message": "Server Error\nsecond line"})
            return
        listing = []
        for p in prs:
            n, head = p["number"], p["head"]
            listing.append({"number": n, "title": p.get("title", f"Change {n}"),
                            "user": {"login": p.get("author", "octo")},
                            "html_url": f"https://github.example/{repo}/pull/{n}",
                            "head": {"sha": head}, "draft": p.get("draft", False),
                            "labels": [{"name": lb} for lb in p.get("labels", [])]})
            self.route("GET", f"/repos/{repo}/pulls/{n}", 200,
                       {"number": n, "mergeable": p.get("mergeable", True), "draft": p.get("draft", False),
                        "changed_files": p.get("files", 3)})
            checks = p.get("checks", "success")
            statuses = [] if checks == "none" else [{"state": {"success": "success", "failure": "failure",
                                                                "pending": "pending"}[checks]}]
            self.route("GET", f"/repos/{repo}/commits/{head}/status", 200,
                       {"state": "pending" if not statuses else statuses[0]["state"],
                        "total_count": len(statuses), "statuses": statuses})
            runs = [] if checks == "none" else [
                {"status": "in_progress" if checks == "pending" else "completed",
                 "conclusion": None if checks == "pending" else checks}]
            self.route("GET", f"/repos/{repo}/commits/{head}/check-runs?per_page=100", 200,
                       {"total_count": len(runs), "check_runs": runs})
        self.route("GET", f"/repos/{repo}/pulls?state=open&per_page=100", 200, listing)
        self.route("GET", f"/repos/{repo}/pulls?state=closed&sort=updated&direction=desc&per_page=50", 200,
                   [{"number": c["number"], "head": {"sha": c["head"]},
                     "merged_at": "2026-10-31T00:00:00Z" if c.get("merged") else None}
                    for c in closed or []])
