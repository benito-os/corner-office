"""The shim's socket client (spec "Raising the card", "Blocking and timeouts", "Failure modes").

``ask`` sends one request line and reads one reply line. A connect that fails (no socket file, refused, a host that
is not there, a Unix socket on a Python without ``AF_UNIX``) raises ``GateUnreachable``, and so does a host that
closes without a valid reply; no answer within ``wait_s`` is ``pending`` (the card stays open on the phone).
"""
from __future__ import annotations

import socket
import time

from dragonos.gate.protocol import MAX_LINE, Reply, parse_reply

CONNECT_S = 5.0                       # a live host accepts at once; longer is a dead or wedged one


class GateUnreachable(Exception):
    """The gate could not be asked (the shim prints ``UNREACHABLE_TEXT`` and exits 1)."""


def _connect(endpoint: str) -> socket.socket:
    if endpoint.startswith("tcp:"):
        host, sep, port = endpoint[len("tcp:"):].rpartition(":")
        if not sep or not port.isdigit():
            raise GateUnreachable(f"bad endpoint {endpoint!r}")
        try:
            return socket.create_connection((host.strip("[]"), int(port)), timeout=CONNECT_S)
        except OSError as exc:
            raise GateUnreachable(str(exc)) from None
    family = getattr(socket, "AF_UNIX", None)
    if family is None or not endpoint:
        raise GateUnreachable(f"no Unix socket support for {endpoint!r}")
    s = socket.socket(family, socket.SOCK_STREAM)
    s.settimeout(CONNECT_S)
    try:
        s.connect(endpoint)
    except OSError as exc:
        s.close()
        raise GateUnreachable(str(exc)) from None
    return s


def ask(endpoint: str, key: str, payload: bytes, wait_s: float) -> Reply:
    """Send ``payload`` (one ``protocol.request`` line, which already carries ``key``) to ``endpoint`` and wait up
    to ``wait_s`` seconds for the reply. ``key`` is the session key the payload was built with; the client does not
    re-send it (the request line is the whole message)."""
    del key                            # carried inside payload; kept in the signature for the plan's interface
    s = _connect(endpoint)
    try:
        try:
            s.settimeout(CONNECT_S)
            s.sendall(payload)
        except OSError as exc:
            raise GateUnreachable(str(exc)) from None
        deadline = time.monotonic() + max(0.0, wait_s)
        buf = b""
        while b"\n" not in buf:
            left = deadline - time.monotonic()
            if left <= 0:
                return Reply("pending")
            s.settimeout(left)
            try:
                chunk = s.recv(4096)
            except socket.timeout:
                return Reply("pending")
            except OSError as exc:
                raise GateUnreachable(str(exc)) from None
            if not chunk:
                raise GateUnreachable("the gate closed without a reply")
            buf += chunk
            if len(buf) > MAX_LINE:
                raise GateUnreachable("reply too long")
        try:
            return parse_reply(buf.split(b"\n", 1)[0])
        except ValueError as exc:
            raise GateUnreachable(str(exc)) from None
    finally:
        s.close()
