"""Claude Code hook entrypoint: forward the hook's stdin JSON to the bridge daemon, print what it returns.

Fails open: if the daemon is down, unreachable, or returns nothing, print nothing and exit 0, which leaves the
session's normal behaviour untouched (terminal permission dialog shows / Claude stops). Inside a DragonOS lane
(DRAGONOS_LANE set) it does nothing at all: a lane's questions travel through the lane, not the bridge.

Wire it in .claude/settings.json (``dragonos bridge settings`` prints the block). Hook `timeout` must exceed the daemon's wait
for that event plus a margin; DRAGONOS_BRIDGE_HOOK_TIMEOUT caps this process' own wait (default 870 s).
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request

try:
    from . import secret as S
except ImportError:  # run as a plain script
    from dragonos.bridge import secret as S  # type: ignore[no-redef]


def forward(raw: str, daemon_url: str, timeout: float, secret: str | None = None) -> str | None:
    secret = secret or S.read_secret()
    if not secret:
        return None  # no daemon secret on this machine: the daemon would refuse us; fall through
    req = urllib.request.Request(daemon_url.rstrip("/") + "/hook", data=raw.encode("utf-8"), method="POST",
                                 headers={"Content-Type": "application/json", S.HEADER: secret})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 loopback
            body = resp.read().decode("utf-8")
            return body if resp.status == 200 and body.strip() else None
    except (urllib.error.URLError, OSError, ValueError):
        return None


FIRED_AT = "dragonos_fired_at"   # daemon.FIRED_AT: when an async UserPromptSubmit fired (wall clock)


def stamp(raw: str, payload) -> str:
    """An async UserPromptSubmit arrives at the daemon late; stamp the time it fired so the daemon withdraws no
    question filed after it. Other events pass through unchanged."""
    if isinstance(payload, dict) and payload.get("hook_event_name") == "UserPromptSubmit":
        return json.dumps({**payload, FIRED_AT: time.time()})
    return raw


def main() -> int:
    if os.environ.get("DRAGONOS_LANE"):
        return 0  # a DragonOS lane's own session: its questions go through the lane, never the bridge
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return 0
    raw = stamp(raw, payload)
    port = os.environ.get("DRAGONOS_BRIDGE_PORT", "8765")
    timeout = float(os.environ.get("DRAGONOS_BRIDGE_HOOK_TIMEOUT", "870"))
    out = forward(raw, f"http://127.0.0.1:{port}", timeout)
    if out:
        sys.stdout.write(out)
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
