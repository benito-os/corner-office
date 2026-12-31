#!/usr/bin/env python3
"""DragonOS live-session hook (v0.14.0, design only: install by hand, see live-hook.settings.example.json).

A Claude Code hook for SessionStart, UserPromptSubmit, Stop, Notification and SessionEnd. It reads the hook's JSON on stdin and posts
one small event to the desk's ``POST /api/live-sessions`` with a ``hook`` device's bearer token, so the phone and the
desk show which sessions run where and which one waits on the owner. Stdlib only, Python 3.11+.

It never prints to stdout (SessionStart stdout would become Claude's context), never raises, and always exits 0:
a dead or slow desk must never break a Claude session. The POST times out after 3 s.

What it sends: host (a short word), session_id, event (start | prompt | notify | stop | end), the cwd's folder basename (never
the path), an optional one-line title, and a claude.ai/code URL only when one is known. Never the transcript, the
prompt or the message text. v0.18.0: UserPromptSubmit posts ``prompt`` (the row is running again after the owner
answers a question or sends the next prompt); it sends the event only, never the prompt, and prints nothing (stdout
there would enter Claude's context). The desk must run v0.18.0 or later: an older one answers 400 for ``prompt``,
which this hook ignores. It is not async (a late ``prompt`` could land after the turn's ``notify`` and hide it), so
its POST waits at most 0.8 s and the settings give it a 1 s timeout.

The URL (v0.14.6): ``DRAGON_LIVE_SESSION_URL`` when the owner's setup states one; else, when the session runs with
Remote Control (the claude.ai/code bridge), Claude Code puts the bridge session id in its own environment as
``CLAUDE_CODE_BRIDGE_SESSION_ID`` (``session_...``), which every hook it starts inherits, and the link is
``https://claude.ai/code/<that id>`` (the same link the claude.ai and Claude apps open). A plain terminal session has
no bridge id and no claude.ai page: the row says so. The id can appear after SessionStart (Remote Control turned on
mid-session); a later Stop or Notification event carries it, and the desk keeps a URL once it has one.

Config: env ``DRAGON_LIVE_URL`` (the desk base, e.g. https://desk.example:8780), ``DRAGON_LIVE_TOKEN_FILE`` (a file
holding the hook device's token), ``DRAGON_LIVE_HOST`` (box | laptop); else the same keys (``url``, ``token_file``,
``host``) in ``~/.dragonos/live-hook.json``. Env wins key by key. Without a URL or a token it does nothing.
"""
from __future__ import annotations

import json
import os
import re
import sys
import urllib.request
from pathlib import Path

TIMEOUT_S = 3.0
PROMPT_TIMEOUT_S = 0.8   # v0.18.0: UserPromptSubmit runs before the turn starts; its settings timeout is 1 s
CONFIG_FILE = Path.home() / ".dragonos" / "live-hook.json"
EVENTS = {"SessionStart": "start", "UserPromptSubmit": "prompt", "Stop": "stop", "Notification": "notify",
          "SessionEnd": "end"}
HOST_RE = re.compile(r"[a-z][a-z0-9-]{0,23}")
SID_RE = re.compile(r"[A-Za-z0-9_-]{1,80}")
URL_PREFIX = "https://claude.ai/code/"
BRIDGE_ENV = "CLAUDE_CODE_BRIDGE_SESSION_ID"
BRIDGE_RE = re.compile(r"session_[A-Za-z0-9]{8,80}")
MAX_STDIN = 256 * 1024


def read_config(env: dict | None = None, path: Path | None = None) -> dict:
    """{url, token, host}: env first, then the JSON file; missing values are "". Never raises."""
    env = os.environ if env is None else env
    path = CONFIG_FILE if path is None else path
    file_cfg: dict = {}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            file_cfg = data
    except Exception:  # noqa: BLE001 - no file or a bad one: env only
        pass

    def pick(env_key: str, file_key: str) -> str:
        val = env.get(env_key) or file_cfg.get(file_key) or ""
        return val.strip() if isinstance(val, str) else ""

    token = ""
    token_file = pick("DRAGON_LIVE_TOKEN_FILE", "token_file")
    if token_file:
        try:
            token = Path(os.path.expanduser(token_file)).read_text(encoding="utf-8").strip()
        except Exception:  # noqa: BLE001
            token = ""
    host = pick("DRAGON_LIVE_HOST", "host").lower()
    return {"url": pick("DRAGON_LIVE_URL", "url").rstrip("/"), "token": token,
            "host": host if HOST_RE.fullmatch(host) else ""}


def session_url(env: dict | None = None) -> str:
    """The session's claude.ai/code link: ``DRAGON_LIVE_SESSION_URL`` when set to one, else built from the Remote
    Control bridge id (``CLAUDE_CODE_BRIDGE_SESSION_ID``, ``session_<letters and digits>``), else "". Never built
    from the hook's ``session_id``: that is the local transcript id, which has no claude.ai page."""
    env = os.environ if env is None else env
    url = (env.get("DRAGON_LIVE_SESSION_URL") or "").strip()
    if url.startswith(URL_PREFIX):
        return url
    bridge = (env.get(BRIDGE_ENV) or "").strip()
    return URL_PREFIX + bridge if BRIDGE_RE.fullmatch(bridge) else ""


def build_payload(hook: dict, host: str, env: dict | None = None) -> dict | None:
    """The desk event for one hook input, or None when this input is not one to send."""
    if not isinstance(hook, dict) or not host:
        return None
    event = EVENTS.get(hook.get("hook_event_name"))
    sid = hook.get("session_id")
    if event is None or not isinstance(sid, str) or not SID_RE.fullmatch(sid):
        return None
    payload = {"host": host, "session_id": sid, "event": event}
    cwd = hook.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        name = re.split(r"[\\/]", cwd.strip().rstrip("\\/"))[-1]
        if name:
            payload["project"] = name[:80]   # the folder name only, never the path
    title = hook.get("session_title")   # SessionStart may carry one; never the prompt or a message
    if isinstance(title, str) and title.strip():
        payload["title"] = " ".join(title.split())[:120]
    url = session_url(env)
    if url:
        payload["url"] = url
    return payload


def post(cfg: dict, payload: dict, opener=None, timeout: float = TIMEOUT_S) -> bool:
    """POST the event; True on a 2xx. Never raises."""
    try:
        req = urllib.request.Request(
            cfg["url"] + "/api/live-sessions", data=json.dumps(payload).encode("utf-8"), method="POST",
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {cfg['token']}"})
        with (opener or urllib.request.urlopen)(req, timeout=timeout) as r:
            return 200 <= r.status < 300
    except Exception:  # noqa: BLE001 - a dead desk is not the session's problem
        return False


def run(stdin_text: str, env: dict | None = None, config_path: Path | None = None, opener=None) -> bool:
    """One hook call: parse, build, post. True when an event was sent and accepted. Never raises."""
    try:
        cfg = read_config(env, config_path)
        if not (cfg["url"] and cfg["token"] and cfg["host"]):
            return False
        if not cfg["url"].startswith(("https://", "http://")):
            return False
        hook = json.loads(stdin_text) if stdin_text else None
        payload = build_payload(hook, cfg["host"], env)
        if not payload:
            return False
        return post(cfg, payload, opener, PROMPT_TIMEOUT_S if payload["event"] == "prompt" else TIMEOUT_S)
    except Exception:  # noqa: BLE001
        return False


def main() -> int:
    try:
        text = sys.stdin.read(MAX_STDIN)
    except Exception:  # noqa: BLE001
        text = ""
    run(text)
    return 0


if __name__ == "__main__":
    try:
        main()
    finally:
        sys.exit(0)
