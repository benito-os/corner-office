"""A recording gate listener for the shim tests (both transports): every request line is parsed and kept in
``requests``; the reply is ``decision`` = (decision, reason), sent after ``delay`` seconds (``None``: never reply,
the connection stays open until the gate stops)."""
from __future__ import annotations

import json
import os
import shutil
import socket
import tempfile
import threading
import time

from dragonos.gate import protocol


class FakeGate:
    def __init__(self, transport: str = "tcp", decision: tuple[str, str] = ("deny", "fake gate denies"),
                 key: str = ""):
        self.transport = transport
        self.decision = decision
        self.delay: float | None = 0.0
        self.key = key
        self.requests: list[dict] = []
        self._stop = threading.Event()
        self._dir = None
        if transport == "tcp":
            self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self._srv.bind(("127.0.0.1", 0))
            self.endpoint = f"tcp:127.0.0.1:{self._srv.getsockname()[1]}"
        else:
            self._dir = tempfile.mkdtemp(prefix="dg")          # short: AF_UNIX paths stop at ~104 bytes
            path = os.path.join(self._dir, "g.sock")
            self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self._srv.bind(path)
            self.endpoint = path
        self._srv.listen(8)
        self._srv.settimeout(0.1)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        with conn:
            conn.settimeout(10)
            buf = b""
            try:
                while b"\n" not in buf:
                    chunk = conn.recv(4096)
                    if not chunk:
                        return
                    buf += chunk
            except OSError:
                return
            self.requests.append(json.loads(buf.split(b"\n", 1)[0]))
            if self.delay is None:
                self._stop.wait()
                return
            if self._stop.wait(self.delay):
                return
            decision, reason = self.decision
            try:
                conn.sendall(protocol.reply(decision, reason, "auto"))
            except OSError:
                pass

    def close(self) -> None:
        self._stop.set()
        self._srv.close()
        self._thread.join(2)
        if self._dir:
            shutil.rmtree(self._dir, ignore_errors=True)


def wait_for(pred, timeout: float = 5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return pred()
