"""Bridge daemon: loopback HTTP that hook scripts (and the optional channel server) talk to.

It is the only process that holds the bridge device token. It turns hook payloads into Questions, posts them to
the DragonOS desk, waits for the owner's answer and returns the hook output JSON. It never accepts inbound connections
from anywhere but 127.0.0.1 and it never accepts an answer except as the reply to a question it asked.

Every request must carry (else it is refused before anything else happens):
  * ``Host: 127.0.0.1:<port>`` or ``localhost:<port>`` exactly (403): defeats DNS rebinding;
  * ``X-DragonOS-Daemon: <secret>`` from ``<config dir>/daemon-secret`` (401, see secret.py): a browser page can
    reach loopback but cannot read that file;
  * on POST, ``Content-Type: application/json`` (415): no CORS-"simple" form/text POSTs.
Malformed Content-Length or ``?wait`` is a 400.

Run:  dragonos bridge daemon   (or python -m dragonos.bridge.daemon --desk-url http://127.0.0.1:8780)
"""
from __future__ import annotations

import argparse
import hmac
import json
import logging
import os
import secrets
import socket
import sys
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import questions as Q
from . import secret as S
from .secret import config_dir
from .desk_client import DeskClient, DeskError, NotLive

MAX_BODY = 1024 * 1024
MAX_INBOX_WAIT = 60

log = logging.getLogger("dragonos.bridge")

# Hook events that prove the terminal moved past a question this daemon still holds for that session; each one
# withdraws it with ``reason=keyboard`` (contract §2) and releases the waiting hook, which falls through.
#   UserPromptSubmit: the owner typed in the terminal (a waiting hook was interrupted, or the "what next?" was
#     answered there). SessionEnd: the session is gone. Stop: the turn ended, so nothing in it still waits.
#   PostToolUse / PostToolUseFailure: the asked tool call itself ran, so its permission or AskUserQuestion was
#     settled elsewhere; matched by tool_use_id when both sides carry one, else tool name and input.
# Not triggers: Notification (permission_prompt arrives while the question is live), SessionStart, and a new
# PreToolUse or PermissionRequest (parallel tool calls ask side by side).
KEYBOARD_SESSION_EVENTS = frozenset({"UserPromptSubmit", "Stop", "SessionEnd"})
KEYBOARD_TOOL_EVENTS = frozenset({"PostToolUse", "PostToolUseFailure"})
# The hook stamps an async UserPromptSubmit with the time it fired (hook.FIRED_AT): one that fired before a question
# was filed arrives late, says nothing about that question, and withdraws nothing filed after it.
FIRED_AT = "dragonos_fired_at"


@dataclass
class Pending:
    """One question the daemon is waiting on. Whoever removes it from ``BridgeState.pending`` under the lock owns
    its end: the waiting thread (answer, or ``timeout`` withdraw) or a keyboard event (``keyboard`` withdraw)."""
    question: dict
    session_id: str
    tool: dict          # tool_name / tool_input / tool_use_id of the hook that asked; {} for a channel relay
    cancel: threading.Event = field(default_factory=threading.Event)
    created: float = field(default_factory=time.time)   # wall clock: compared with a hook's FIRED_AT stamp


def _tool_of(payload: dict) -> dict:
    return {"tool_name": payload.get("tool_name"), "tool_input": payload.get("tool_input"),
            "tool_use_id": payload.get("tool_use_id")}


def _same_tool_call(asked: dict, payload: dict) -> bool:
    if not asked or not asked.get("tool_name") or asked.get("tool_name") != payload.get("tool_name"):
        return False
    a, b = asked.get("tool_use_id"), payload.get("tool_use_id")
    if a and b:
        return a == b

    def _input(d):  # AskUserQuestion's PostToolUse input carries the "answers" it was given
        return {k: v for k, v in d.items() if k != "answers"} if isinstance(d, dict) else d
    return _input(asked.get("tool_input")) == _input(payload.get("tool_input"))


@dataclass
class BridgeConfig:
    desk_url: str
    token: str
    host: str = "127.0.0.1"
    port: int = 8765
    permission_wait: int = 300   # s to hold a PermissionRequest hook before falling through to the terminal dialog
    continue_wait: int = 600     # s to hold a Stop hook waiting for "what next"
    ask_wait: int = 600          # s per AskUserQuestion question
    relay_wait: int = 600        # s for a channel permission relay (terminal dialog stays live meanwhile)
    secret: str = ""             # X-DragonOS-Daemon value; make_server generates one if empty

    def wait_for(self, kind: str) -> int:
        return {Q.KIND_PERMISSION: self.permission_wait, Q.KIND_CONTINUE: self.continue_wait,
                Q.KIND_ASK: self.ask_wait, Q.KIND_RELAY: self.relay_wait}.get(kind, 300)


@dataclass
class BridgeState:
    cfg: BridgeConfig
    client: DeskClient
    pending: dict[str, Pending] = field(default_factory=dict)    # question id -> asked, not yet resolved
    sessions: dict[str, dict] = field(default_factory=dict)      # session_id -> session dict
    channels: dict[str, dict] = field(default_factory=dict)      # channel_id -> {"cwd":..}
    lock: threading.Lock = field(default_factory=threading.Lock)

    def session_for(self, payload: dict) -> dict:
        sid = str(payload.get("session_id") or "unknown")
        s = {"session_id": sid, "cwd": str(payload.get("cwd") or ""), "label": Q.session_label(payload),
             "permission_mode": payload.get("permission_mode"), "host": socket.gethostname()}
        with self.lock:
            self.sessions[sid] = s
        return s

    def session_for_cwd(self, cwd: str) -> dict | None:
        with self.lock:
            cands = [s for s in self.sessions.values() if s.get("cwd") == cwd]
        return cands[-1] if cands else None

    # -- core: ask the TV and wait
    def ask(self, question: dict, session: dict, tool: dict | None = None) -> dict | None:
        """Post one Question and wait for its answer. Returns the answer dict or None (not live / expired / timeout /
        answered in the terminal first). ``tool``: the asking hook's tool call, for PostToolUse matching."""
        wait = self.cfg.wait_for(question.get("kind", ""))
        try:
            qid = self.client.post_question(question, session, expires_in=wait)
        except NotLive:
            log.info("TV not live; %s falls through", question.get("kind"))
            return None
        except (DeskError, OSError) as e:
            log.warning("dragon unreachable (%s); falling through", e)
            return None
        if qid != question["id"]:
            log.warning("dragon returned a different id (%s != %s); refusing", qid, question["id"])
            self.client.withdraw(qid, "id_mismatch")
            return None
        entry = Pending(question, str(session.get("session_id") or "unknown"), tool or {})
        with self.lock:
            self.pending[qid] = entry
        answer = None
        owned = False
        try:
            answer = self.client.wait_answer(qid, deadline=time.monotonic() + wait, cancel=entry.cancel)
        except Exception as e:  # noqa: BLE001 - any failure falls through to the terminal
            log.warning("waiting for %s failed (%s); falling through", qid, type(e).__name__)
        finally:
            with self.lock:
                owned = self.pending.get(qid) is entry
                if owned:
                    del self.pending[qid]
            if owned and answer is None:
                self.client.withdraw(qid, "timeout")  # never leave a card on the TV for a dead wait
        if not owned:  # a keyboard event took it and sent the only DELETE; the terminal's answer stands
            log.info("%s answered in the terminal first; falling through", qid)
            return None
        if answer is None:
            return None
        if str(answer.get("question_id")) != qid:
            log.warning("answer for a different question dropped")
            return None
        return answer

    def withdraw_answered_elsewhere(self, payload: dict) -> list[str]:
        """Withdraw (``reason=keyboard``) every question this session still waits on that ``payload`` proves the
        terminal moved past (see KEYBOARD_*_EVENTS), and release its waiting hook. Returns the withdrawn ids."""
        ev = payload.get("hook_event_name")
        sid = str(payload.get("session_id") or "unknown")
        whole_session = ev in KEYBOARD_SESSION_EVENTS
        if not whole_session and ev not in KEYBOARD_TOOL_EVENTS:
            return []
        fired = payload.get(FIRED_AT) if ev == "UserPromptSubmit" else None
        fired = fired if isinstance(fired, (int, float)) and not isinstance(fired, bool) else None
        with self.lock:
            gone = [(qid, p) for qid, p in self.pending.items()
                    if p.session_id == sid and (whole_session or _same_tool_call(p.tool, payload))
                    and (fired is None or p.created <= fired)]
            for qid, _ in gone:
                del self.pending[qid]  # owned here now: the waiter neither answers nor sends "timeout"
        for qid, p in gone:
            log.info("%s answered in the terminal first (%s); withdrawing", qid, ev)
            try:
                self.client.withdraw(qid, "keyboard")  # the desk answers the waiter's long poll 410 ...
            except Exception as e:  # noqa: BLE001 - one failed DELETE must not cost the other questions theirs
                log.warning("withdrawing %s failed (%s)", qid, type(e).__name__)
            finally:
                p.cancel.set()                         # ... and this releases it even if the desk is unreachable
        return [qid for qid, _ in gone]

    # -- hook entrypoint
    def handle_hook(self, payload: dict) -> dict | None:
        ev = payload.get("hook_event_name")
        session = self.session_for(payload)
        self.withdraw_answered_elsewhere(payload)  # before Stop asks its own question
        if ev == "SessionStart":
            try:
                self.client.register_session({**session, "mode": "hooks"})
            except (DeskError, OSError) as e:
                log.info("register_session failed: %s", e)
            return None
        if ev == "SessionEnd":
            self.client.unregister_session(session["session_id"])
            with self.lock:
                self.sessions.pop(session["session_id"], None)
            return None
        if ev == "Notification":
            self.client.post_event(session["session_id"], {
                "type": "notification", "notification_type": payload.get("notification_type"),
                "message": payload.get("message"), "title": payload.get("title"), "at": time.time()})
            return None
        qs = Q.questions_from_hook(payload)
        if not qs:
            return None
        answers: dict[str, dict | None] = {}
        for q in qs:
            answers[q["id"]] = self.ask(q, session, _tool_of(payload))
            if answers[q["id"]] is None and q["kind"] == Q.KIND_ASK:
                break  # one unanswered -> whole AskUserQuestion falls through to the terminal
        return Q.hook_output(payload, qs, answers)

    # -- channel relay entrypoint
    def handle_relay(self, params: dict, cwd: str) -> str | None:
        session = self.session_for_cwd(cwd) or {"session_id": "channel:" + cwd, "cwd": cwd, "label": Q.session_label({"cwd": cwd})}
        q = Q.question_from_relay(params, cwd)
        if q is None:
            return None  # too long to show exactly; the terminal dialog decides
        q["relay_request_id"] = str(params.get("request_id") or "")
        return Q.relay_verdict(q, self.ask(q, session))


class Handler(BaseHTTPRequestHandler):
    state: BridgeState
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        log.debug(fmt, *args)

    def _json(self, code: int, body=None):
        raw = json.dumps(body).encode() if body is not None else b""
        try:
            self.send_response(code)
            if raw:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            if raw:
                self.wfile.write(raw)
        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
            log.debug("client went away before the response (%s %s)", self.command, self.path)

    def _refuse(self) -> None:
        """Before a refusal: close afterwards, and swallow a small unread body first (closing a socket with
        unread data resets it on Windows, and the client would never see the status)."""
        self.close_connection = True
        try:
            self.connection.settimeout(0.2)
            raw_len = (self.headers.get("Content-Length") or "").strip()
            n = int(raw_len) if raw_len.isdigit() else 64 * 1024
            if 0 < n <= MAX_BODY:
                self.rfile.read1(min(n, 64 * 1024)) if hasattr(self.rfile, "read1") else self.rfile.read(n)
        except (OSError, ValueError):
            pass

    def _guard(self, *, post: bool) -> bool:
        """Host, secret and (POST) Content-Type checks. False = a refusal was already sent."""
        port = self.server.server_address[1]
        if self.headers.get("Host") not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            self._refuse()
            self._json(403, {"error": "bad host"})
            return False
        got = self.headers.get(S.HEADER) or ""
        if not hmac.compare_digest(got.encode("utf-8", "replace"), self.state.cfg.secret.encode("utf-8")):
            self._refuse()
            self._json(401, {"error": "unauthorized"})
            return False
        if post:
            ct = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ct != "application/json":
                self._refuse()
                self._json(415, {"error": "content-type must be application/json"})
                return False
        return True

    def _body(self) -> dict:
        """Raises ValueError on a malformed or oversize Content-Length, a short body or non-object JSON."""
        raw_len = (self.headers.get("Content-Length") or "").strip()
        if raw_len == "":
            return {}
        if not raw_len.isdigit():
            raise ValueError("bad content-length")
        n = int(raw_len)
        if n > MAX_BODY:
            raise ValueError("body too large")
        if n == 0:
            return {}
        data = self.rfile.read(n)
        if len(data) != n:
            raise ValueError("short body")
        body = json.loads(data)
        if not isinstance(body, dict):
            raise ValueError("body must be a JSON object")
        return body

    def do_GET(self):
        if not self._guard(post=False):
            return
        u = urlparse(self.path)
        qs = {k: v[-1] for k, v in parse_qs(u.query).items()}
        st = self.state
        if u.path == "/health":
            with st.lock:
                return self._json(200, {"ok": True, "desk_url": st.cfg.desk_url, "pending": len(st.pending),
                                        "sessions": list(st.sessions)})
        if u.path == "/inbox":  # channel mode: unsolicited owner utterances for the session paired with this channel
            raw_wait = qs.get("wait", "25")
            if not raw_wait.isdigit():  # junk or negative: never a 500 or a negative sleep
                return self._json(400, {"error": "bad wait"})
            wait = min(MAX_INBOX_WAIT, int(raw_wait))
            ch = st.channels.get(qs.get("channel_id", ""))
            sess = st.session_for_cwd(ch["cwd"]) if ch else None
            if not sess:
                time.sleep(min(5, wait))
                return self._json(204)
            try:
                msgs = st.client.poll_inbox(sess["session_id"], wait=wait)
            except (DeskError, OSError):
                msgs = []
            return self._json(200, {"messages": msgs, "session_id": sess["session_id"]}) if msgs else self._json(204)
        return self._json(404, {"error": "not found"})

    def do_POST(self):
        if not self._guard(post=True):
            return
        u = urlparse(self.path)
        st = self.state
        try:
            body = self._body()
        except ValueError:  # includes json.JSONDecodeError
            self._refuse()
            return self._json(400, {"error": "bad request body"})
        if u.path == "/hook":
            out = st.handle_hook(body)
            return self._json(200, out) if out is not None else self._json(204)
        if u.path == "/relay":
            verdict = st.handle_relay(body.get("params") or {}, str(body.get("cwd") or ""))
            return self._json(200, {"behavior": verdict}) if verdict else self._json(204)
        if u.path == "/channels":
            cid = str(body.get("channel_id") or "")
            st.channels[cid] = {"cwd": str(body.get("cwd") or "")}
            sess = st.session_for_cwd(st.channels[cid]["cwd"])
            if sess:
                try:
                    st.client.register_session({**sess, "mode": "channel"})
                except (DeskError, OSError):
                    pass
            return self._json(200, {"ok": True, "session_id": sess["session_id"] if sess else None})
        if u.path == "/say":  # channel reply tool -> the desk speaks it
            sess = st.session_for_cwd(str(body.get("cwd") or ""))
            st.client.post_event((sess or {}).get("session_id", "channel"), {"type": "say", "text": body.get("text", ""), "at": time.time()})
            return self._json(200, {"ok": True})
        return self._json(404, {"error": "not found"})


def make_server(cfg: BridgeConfig) -> tuple[ThreadingHTTPServer, BridgeState]:
    if not cfg.secret:
        cfg.secret = secrets.token_urlsafe(32)  # nothing can talk to this daemon without knowing it
    state = BridgeState(cfg, DeskClient(cfg.desk_url, cfg.token))
    handler = type("BoundHandler", (Handler,), {"state": state})
    srv = ThreadingHTTPServer((cfg.host, cfg.port), handler)
    srv.daemon_threads = True
    return srv, state


def config_from_args(argv=None) -> BridgeConfig:
    ap = argparse.ArgumentParser(description="DragonOS laptop bridge daemon")
    ap.add_argument("--desk-url", default=os.environ.get("DRAGONOS_DESK_URL", "http://127.0.0.1:8780"))
    ap.add_argument("--token-file", default=os.environ.get("DRAGONOS_BRIDGE_TOKEN_FILE", str(config_dir() / "bridge-token")))
    ap.add_argument("--port", type=int, default=int(os.environ.get("DRAGONOS_BRIDGE_PORT", "8765")))
    ap.add_argument("--secret-file", default=None,
                    help="X-DragonOS-Daemon secret file (default <config dir>/daemon-secret or DRAGONOS_DAEMON_SECRET_FILE)")
    ap.add_argument("--permission-wait", type=int, default=300)
    ap.add_argument("--continue-wait", type=int, default=600)
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args(argv)
    tok = os.environ.get("DRAGONOS_BRIDGE_TOKEN") or Path(a.token_file).read_text(encoding="utf-8").strip()
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    secret = S.load_or_create(Path(a.secret_file) if a.secret_file else None)
    return BridgeConfig(a.desk_url, tok, port=a.port, permission_wait=a.permission_wait,
                        continue_wait=a.continue_wait, secret=secret)


def main(argv=None):
    cfg = config_from_args(argv)
    srv, _ = make_server(cfg)
    log.info("bridge daemon on http://%s:%s -> %s", cfg.host, srv.server_address[1], cfg.desk_url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
