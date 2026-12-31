"""Stub desk server: implements the bridge-facing half of docs/bridge-contract.md on loopback, for tests and demos.

The real DragonOS desk (`dragonos serve`, /v1 routes) replaces this. Extra `/stub/*` endpoints let a test act as the TV:
  POST /stub/live {"live": true|false}          toggle "a TV session is live"
  GET  /stub/questions                          list pending questions (what the TV would show)
  POST /stub/questions/{id}/answer {...}        answer as the TV (same body as the TV app would send the desk)
  POST /stub/sessions/{sid}/inbox {"text": ..} drop an unsolicited utterance into a session's inbox (channel mode)

Run standalone:  python -m dragonos.bridge.stub_server --port 8799 --token devtoken
"""
from __future__ import annotations

import argparse
import json
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse


class StubState:
    def __init__(self, token: str, live: bool = True):
        self.token = token
        self.live = live
        self.lock = threading.Condition()
        self.questions: dict[str, dict] = {}   # id -> {"question", "session", "expires_at", "answer"|None, "withdrawn"}
        self.sessions: dict[str, dict] = {}
        self.events: list[dict] = []
        self.inbox: dict[str, list[dict]] = {}
        self.log: list[str] = []

    def answer(self, qid: str, option_id: str | None, text: str) -> bool:
        with self.lock:
            q = self.questions.get(qid)
            if not q or q.get("withdrawn") or q.get("answer"):
                return False
            q["answer"] = {"question_id": qid, "option_id": option_id, "text": text, "answered_at": time.time()}
            self.lock.notify_all()
            return True

    def push_inbox(self, sid: str, text: str) -> dict:
        with self.lock:
            m = {"id": "m_" + uuid.uuid4().hex[:10], "text": text, "at": time.time()}
            self.inbox.setdefault(sid, []).append(m)
            self.lock.notify_all()
            return m


class StubHandler(BaseHTTPRequestHandler):
    state: StubState  # set by make_server
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # quiet
        self.state.log.append(fmt % args)

    # helpers
    def _json(self, code: int, body=None):
        raw = json.dumps(body).encode() if body is not None else b""
        self.send_response(code)
        if raw:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        if raw:
            self.wfile.write(raw)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def _authed(self) -> bool:
        return self.headers.get("Authorization") == f"Bearer {self.state.token}"

    def _route(self):
        u = urlparse(self.path)
        parts = [p for p in u.path.split("/") if p]
        qs = {k: v[-1] for k, v in parse_qs(u.query).items()}
        st = self.state
        m = self.command

        # ---- test-harness side (no token; loopback only)
        if parts[:1] == ["stub"]:
            if parts == ["stub", "live"] and m == "POST":
                st.live = bool(self._body().get("live", True))
                return self._json(200, {"live": st.live})
            if parts == ["stub", "questions"] and m == "GET":
                with st.lock:
                    pend = [
                        {"id": k, **v["question"], "session": v["session"]}
                        for k, v in st.questions.items()
                        if not v.get("answer") and not v.get("withdrawn")
                    ]
                return self._json(200, {"questions": pend})
            if len(parts) == 4 and parts[1] == "questions" and parts[3] == "answer" and m == "POST":
                b = self._body()
                ok = st.answer(parts[2], b.get("option_id"), str(b.get("text") or ""))
                return self._json(200 if ok else 404, {"ok": ok})
            if len(parts) == 4 and parts[1] == "sessions" and parts[3] == "inbox" and m == "POST":
                return self._json(200, st.push_inbox(parts[2], str(self._body().get("text") or "")))
            if parts == ["stub", "state"] and m == "GET":
                with st.lock:
                    return self._json(200, {"live": st.live, "sessions": st.sessions, "events": st.events,
                                            "questions": st.questions})
            return self._json(404, {"error": "unknown stub route"})

        # ---- bridge-facing side (token required)
        if not self._authed():
            return self._json(401, {"error": "bad token"})
        if parts[:1] != ["v1"]:
            return self._json(404, {"error": "not found"})

        if parts[1:2] == ["sessions"] and len(parts) >= 3:
            sid = parts[2]
            if len(parts) == 3 and m == "PUT":
                st.sessions[sid] = self._body()
                return self._json(200, {"ok": True})
            if len(parts) == 3 and m == "DELETE":
                st.sessions.pop(sid, None)
                return self._json(200, {"ok": True})
            if parts[3:] == ["events"] and m == "POST":
                st.events.append({"session_id": sid, **self._body()})
                return self._json(202, {"ok": True})
            if parts[3:] == ["inbox"] and m == "GET":
                deadline = time.monotonic() + min(60, int(qs.get("wait", "25")))
                with st.lock:
                    while not st.inbox.get(sid) and time.monotonic() < deadline:
                        st.lock.wait(deadline - time.monotonic())
                    msgs = st.inbox.pop(sid, [])
                return self._json(200, {"messages": msgs}) if msgs else self._json(204)

        if parts == ["v1", "questions"] and m == "POST":
            if not st.live:
                return self._json(409, {"error": "tv_not_live"})
            b = self._body()
            q = b.get("question") or {}
            if q.get("source") != "laptop" or not q.get("id"):
                return self._json(400, {"error": "bad question"})
            with st.lock:
                st.questions[q["id"]] = {
                    "question": q, "session": b.get("session") or {},
                    "expires_at": time.time() + int(b.get("expires_in") or 600), "answer": None, "withdrawn": False,
                }
            return self._json(202, {"id": q["id"], "status": "pending"})

        if len(parts) == 4 and parts[1] == "questions" and parts[3] == "answer" and m == "GET":
            qid = parts[2]
            deadline = time.monotonic() + min(60, int(qs.get("wait", "25")))
            with st.lock:
                while True:
                    q = st.questions.get(qid)
                    if not q:
                        return self._json(404, {"error": "unknown question"})
                    if q.get("withdrawn") or time.time() > q["expires_at"]:
                        return self._json(410, {"error": "gone"})
                    if q.get("answer"):
                        return self._json(200, q["answer"])
                    if time.monotonic() >= deadline:
                        return self._json(204)
                    st.lock.wait(deadline - time.monotonic())

        if len(parts) == 3 and parts[1] == "questions" and m == "DELETE":
            with st.lock:
                q = st.questions.get(parts[2])
                if q:
                    q["withdrawn"] = True
                    st.lock.notify_all()
            return self._json(200, {"ok": True})

        return self._json(404, {"error": "not found"})

    def do_GET(self): self._route()      # noqa: E704
    def do_POST(self): self._route()     # noqa: E704
    def do_PUT(self): self._route()      # noqa: E704
    def do_DELETE(self): self._route()   # noqa: E704


def make_server(port: int = 0, token: str = "devtoken", live: bool = True, host: str = "127.0.0.1"):
    state = StubState(token, live)
    handler = type("BoundStubHandler", (StubHandler,), {"state": state})
    srv = ThreadingHTTPServer((host, port), handler)
    srv.daemon_threads = True
    return srv, state


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8799)
    ap.add_argument("--token", default="devtoken")
    ap.add_argument("--not-live", action="store_true")
    a = ap.parse_args(argv)
    srv, _ = make_server(a.port, a.token, not a.not_live)
    print(f"stub dragon on http://127.0.0.1:{srv.server_address[1]} token={a.token}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
