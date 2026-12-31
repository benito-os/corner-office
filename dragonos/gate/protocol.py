"""The shim-to-host wire format (spec "Raising the card"; rulings V-6, V-20): env names, exit codes, one JSON line
each way.

Request (shim to host), one line: ``{"v":1,"sid","key","tool","argv","cwd","effect","rule","fingerprint"}``.
Reply (host to shim), one line: ``{"decision": "allow"|"deny"|"pending", "reason": str, "mode": str}``. The host
sends no wait value (V-20): the shim waits ``DEFAULT_WAIT_S`` unless the host's env for the session shortens it
(``ENV_WAIT``).
"""
from __future__ import annotations

import json
from dataclasses import dataclass

from dragonos.gate.effects import Effect

ENV_GATE = "DRAGONOS_GATE"            # a Unix socket path, or ``tcp:127.0.0.1:<port>``
ENV_KEY = "DRAGONOS_GATE_KEY"         # the per-session key (tcp; empty on a Unix socket)
ENV_BIN = "DRAGONOS_GATE_BIN"         # the shim directory: find_real skips it on PATH
# Read by the shim, set by the host with the others (Task 5 choice: nothing in the spec carries them otherwise).
ENV_WAIT = "DRAGONOS_GATE_WAIT_S"     # seconds the shim waits for an answer (default DEFAULT_WAIT_S)
ENV_FOLDER = "DRAGONOS_GATE_FOLDER"   # the session folder (V-1 local remotes, path checks); default: the cwd
ENV_ROOTS = "DRAGONOS_GATE_ROOTS"     # extra roots, os.pathsep-separated

EXIT_PENDING = 75
EXIT_DENIED = 1
EXIT_NOT_FOUND = 127

DEFAULT_WAIT_S = 540.0
VERSION = 1
DECISIONS = frozenset({"allow", "deny", "pending"})
MAX_LINE = 64 * 1024                  # a reply longer than this is not a reply


@dataclass(frozen=True)
class Reply:
    decision: str                     # "allow" | "deny" | "pending"
    reason: str = ""
    mode: str = ""


def request(sid: str, key: str, tool: str, argv: list[str], cwd: str, effect: Effect, fingerprint: str) -> bytes:
    """One request line, newline-terminated, UTF-8 (surrogates kept: argv on POSIX may hold any bytes)."""
    body = {"v": VERSION, "sid": sid, "key": key, "tool": tool, "argv": list(argv), "cwd": cwd,
            "effect": effect.text, "rule": effect.rule, "fingerprint": fingerprint}
    return (json.dumps(body, ensure_ascii=True, separators=(",", ":")) + "\n").encode("ascii")


def parse_request(line: bytes) -> dict:
    """The host's side of ``request`` (the listener, Task 6): the decoded dict; ``ValueError`` on a malformed line."""
    try:
        body = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"bad request line: {exc}") from None
    if not isinstance(body, dict) or body.get("v") != VERSION:
        raise ValueError("bad request: not a v1 object")
    for name in ("sid", "key", "tool", "cwd", "effect", "rule", "fingerprint"):
        if not isinstance(body.get(name), str):
            raise ValueError(f"bad request: {name}")
    if not isinstance(body.get("argv"), list) or not all(isinstance(a, str) for a in body["argv"]):
        raise ValueError("bad request: argv")
    return body


def reply(decision: str, reason: str = "", mode: str = "") -> bytes:
    """One reply line (the host's side)."""
    if decision not in DECISIONS:
        raise ValueError(f"unknown decision: {decision!r}")
    return (json.dumps({"decision": decision, "reason": reason, "mode": mode}, ensure_ascii=True) + "\n").encode()


def parse_reply(line: bytes) -> Reply:
    """A reply line as a ``Reply``; ``ValueError`` when it is not one."""
    try:
        body = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"bad reply line: {exc}") from None
    if not isinstance(body, dict) or body.get("decision") not in DECISIONS:
        raise ValueError("bad reply: no decision")
    reason, mode = body.get("reason", ""), body.get("mode", "")
    return Reply(body["decision"], reason if isinstance(reason, str) else "", mode if isinstance(mode, str) else "")
