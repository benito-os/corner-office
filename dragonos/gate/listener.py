"""The host side of the gate (spec "Raising the card", "Blocking and timeouts"; rulings V-6, V-20): one listener
per live session or item lane, each request turned into that session's card through the runner's
``GateMixin._shim_call``, and the owner's allows remembered for ``allow_s``.

Transports: ``unix`` (POSIX: ``<state_dir>/<rid>.sock``, mode 0600, the directory 0700; the key is not checked,
the file mode is the bound) and ``tcp`` (``127.0.0.1:0`` per session with a ``secrets.token_hex(16)`` key that
every request must carry). Each connection is one request line and one reply line. The listener thread hands the
request to the runner loop and waits up to ``wait_s``; past it the reply is ``pending`` while the card stays open
on the phone, and the owner's later allow is remembered (Review Focus 2), so the shim's retry passes without a
second card.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import hmac
import json
import logging
import os
import secrets
import socket
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Literal

from dragonos.gate import protocol as P

log = logging.getLogger("dragonos.gate")

READ_S = 10.0          # a shim sends its one line at once; a connection silent this long is dropped
ACCEPT_POLL_S = 0.2    # how often an accept loop looks at its stop flag


def allow_key(rid: str, tool: str, argv: list[str], cwd: str, fingerprint: str) -> str:
    """The remembered-allow key: sha256 of ``[rid, tool, argv, cwd, fingerprint]`` as JSON."""
    raw = json.dumps([rid, tool, list(argv), cwd, fingerprint])
    return hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest()


def request_key(rid: str, req: dict) -> str:
    return allow_key(rid, req["tool"], req["argv"], req["cwd"], req["fingerprint"])


@dataclass
class _Listener:
    kind: str
    rid: str
    sock: socket.socket
    env: dict
    key: str = ""
    path: str = ""                                    # the Unix socket file ("" on tcp)
    stop: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None


class GateServer:
    """Per-session gate listeners of one runner, and the remembered allows they share.

    ``open(kind, rid)`` starts (or reuses) the listener of session or lane ``rid`` and returns the env its
    shims need; ``close(rid)`` stops it and removes its socket file; ``remembered(key)`` says whether an allow
    for ``key`` (``request_key``) is still fresh. The runner's loop calls ``remember`` when the owner allows."""

    def __init__(self, runner, *, state_dir: Path, allow_s: float = 600, wait_s: float = 540,
                 transport: Literal["unix", "tcp"] | None = None, bin_dir: str | os.PathLike = "",
                 clock: Callable[[], float] | None = None):
        if transport is None:
            transport = "tcp" if sys.platform == "win32" or not hasattr(socket, "AF_UNIX") else "unix"
        if transport not in ("unix", "tcp"):
            raise ValueError(f"unknown gate transport: {transport!r}")
        self.runner = runner
        self.state_dir = Path(state_dir)
        self.allow_s = float(allow_s)
        self.wait_s = float(wait_s)
        self.transport = transport
        self.bin_dir = str(bin_dir) if bin_dir else ""
        self.clock = clock or runner.clock
        self._lock = threading.Lock()
        self._listeners: dict[str, _Listener] = {}
        self._allowed: dict[str, float] = {}           # key -> clock() when the allow ends

    # -- remembered allows ----------------------------------------------
    def remember(self, key: str) -> None:
        with self._lock:
            self._allowed[key] = self.clock() + self.allow_s

    def remembered(self, key: str) -> bool:
        now = self.clock()
        with self._lock:
            for k in [k for k, end in self._allowed.items() if end <= now]:
                del self._allowed[k]
            return key in self._allowed

    # -- listeners ------------------------------------------------------
    def open(self, kind: str, rid: str, *, folder: str = "", roots: list[str] | tuple = ()) -> dict[str, str]:
        """The env for session or lane ``rid``'s shims: ``DRAGONOS_GATE``, ``DRAGONOS_GATE_KEY`` (empty on a
        Unix socket), ``DRAGONOS_GATE_WAIT_S``, ``DRAGONOS_GATE_BIN`` when the server knows the shim directory,
        ``DRAGONOS_GATE_FOLDER``/``DRAGONOS_GATE_ROOTS`` when given. A listener already open for ``rid`` is kept
        (its endpoint and key do not change). OSError when the socket cannot be made."""
        with self._lock:
            old = self._listeners.get(rid)
        if old is not None and old.kind == kind and not old.stop.is_set():
            return self._env(old, folder, roots)
        if old is not None:
            self.close(rid)
        lst = self._bind(kind, rid)
        lst.thread = threading.Thread(target=self._serve, args=(lst,), name=f"dragonos-gate-{rid}", daemon=True)
        with self._lock:
            self._listeners[rid] = lst
        lst.thread.start()
        return self._env(lst, folder, roots)

    def _env(self, lst: _Listener, folder: str, roots) -> dict[str, str]:
        env = dict(lst.env)
        if folder:
            env[P.ENV_FOLDER] = str(folder)
        if roots:
            env[P.ENV_ROOTS] = os.pathsep.join(str(r) for r in roots)
        return env

    def _bind(self, kind: str, rid: str) -> _Listener:
        env = {P.ENV_WAIT: f"{self.wait_s:g}"}
        if self.bin_dir:
            env[P.ENV_BIN] = self.bin_dir
        if self.transport == "tcp":
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                srv.bind(("127.0.0.1", 0))
                srv.listen(16)
            except OSError:
                srv.close()
                raise
            key = secrets.token_hex(16)
            env.update({P.ENV_GATE: f"tcp:127.0.0.1:{srv.getsockname()[1]}", P.ENV_KEY: key})
            srv.settimeout(ACCEPT_POLL_S)
            return _Listener(kind, rid, srv, env, key=key)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.state_dir, 0o700)
        path = str(self.state_dir / f"{rid}.sock")
        try:
            os.unlink(path)                            # a socket left by a crashed host
        except FileNotFoundError:
            pass
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            srv.bind(path)
            os.chmod(path, 0o600)
            srv.listen(16)
        except OSError:
            srv.close()
            raise
        env.update({P.ENV_GATE: path, P.ENV_KEY: ""})
        srv.settimeout(ACCEPT_POLL_S)
        return _Listener(kind, rid, srv, env, path=path)

    def close(self, rid: str) -> None:
        with self._lock:
            lst = self._listeners.pop(rid, None)
        if lst is None:
            return
        lst.stop.set()
        try:
            lst.sock.close()
        except OSError:
            pass
        if lst.path:
            try:
                os.unlink(lst.path)
            except OSError:
                pass
        if lst.thread is not None and lst.thread is not threading.current_thread():
            lst.thread.join(ACCEPT_POLL_S * 5)

    def close_all(self) -> None:
        with self._lock:
            rids = list(self._listeners)
        for rid in rids:
            self.close(rid)

    def is_open(self, rid: str) -> bool:
        with self._lock:
            return rid in self._listeners

    # -- serving --------------------------------------------------------
    def _serve(self, lst: _Listener) -> None:
        while not lst.stop.is_set():
            try:
                conn, _ = lst.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            threading.Thread(target=self._handle, args=(lst, conn), name=f"dragonos-gate-{lst.rid}-req",
                             daemon=True).start()

    def _handle(self, lst: _Listener, conn: socket.socket) -> None:
        with conn:
            line = _read_line(conn)
            if line is None:
                return
            decision, reason, mode = self._answer(lst, line)
            try:
                conn.settimeout(READ_S)
                conn.sendall(P.reply(decision, reason, mode))
            except OSError:
                pass                                   # the shim is gone (its own timeout): the card stays

    def _answer(self, lst: _Listener, line: bytes) -> tuple[str, str, str]:
        try:
            req = P.parse_request(line)
        except ValueError as e:
            return "deny", str(e), ""
        if lst.key and not hmac.compare_digest(req["key"].encode("utf-8", "surrogatepass"), lst.key.encode()):
            return "deny", "bad key", ""                # tcp only: a Unix listener has no key (its file mode is)
        if req["sid"] != lst.rid:
            return "deny", "unknown session", ""
        if req["rule"] == "gh-create":                 # the shim denies it itself (D1); never a card
            return "deny", req["effect"], ""
        if lst.stop.is_set():
            return "deny", "session stopped", ""
        runner = self.runner
        loop = getattr(runner, "loop", None)
        if loop is None or loop.is_closed():
            return "deny", "lane runner is not running", ""

        async def call() -> tuple[str, str, str]:
            decision, reason = await runner._shim_call(lst.kind, lst.rid, req)
            return decision, reason, runner._gate_mode(lst.kind, lst.rid)

        try:
            fut = asyncio.run_coroutine_threadsafe(call(), loop)
        except RuntimeError:
            return "deny", "lane runner is not running", ""
        try:
            return fut.result(timeout=self.wait_s)
        except concurrent.futures.TimeoutError:
            # The card stays open (the coroutine goes on); the owner's allow is remembered for the retry.
            return "pending", "", runner._gate_mode(lst.kind, lst.rid)
        except concurrent.futures.CancelledError:
            return "deny", "session stopped", ""
        except Exception as e:  # noqa: BLE001 - one request never takes the listener down
            log.warning("gate: %s: request failed: %s", lst.rid, e)
            return "deny", f"gate error: {e}", ""


def _read_line(conn: socket.socket) -> bytes | None:
    conn.settimeout(READ_S)
    buf = b""
    try:
        while b"\n" not in buf:
            chunk = conn.recv(4096)
            if not chunk:
                return None
            buf += chunk
            if len(buf) > P.MAX_LINE:
                return None
    except OSError:
        return None
    return buf.split(b"\n", 1)[0]
