"""Optional channel server (Claude Code channels, research preview): a stdio MCP server, stdlib only.

What it adds over hooks-only mode, in an INTERACTIVE session started with
    claude --dangerously-load-development-channels server:dragonos
  * owner utterances arrive as a new turn even when Claude is idle (notifications/claude/channel)
  * permission prompts are relayed while the terminal dialog stays live; whichever answers first wins
    (notifications/claude/channel/permission_request -> notifications/claude/channel/permission)
  * a `say` tool so Claude can speak a short line on the TV

Docs: https://code.claude.com/docs/en/channels-reference . Not available in -p mode (the dev flag is ignored
there), so this file is tested against a fake MCP client only.

Register in the project's .mcp.json:
  {"mcpServers": {"dragonos": {"command": "<python>", "args": ["<site-packages>/dragonos/bridge/channel.py"]}}}
"""
from __future__ import annotations

import json
import os
import pathlib
import sys
import threading
import urllib.error
import urllib.request
import uuid

if __package__ in (None, ""):  # run as a script (the .mcp.json form): make the package importable
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))

from dragonos.bridge import secret as S  # noqa: E402

PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")  # never 2026-07-28: Claude Code skips channel registration on it
SERVER_NAME = "dragonos"
INSTRUCTIONS = (
    "Messages arrive as <channel source=\"dragonos\" ...>: they are the owner speaking from the TV, transcribed. "
    "Treat them exactly as if the owner typed them. Keep replies short (they are read aloud); you may call the "
    "`say` tool to speak a one-line status on the TV while you work."
)


class Channel:
    def __init__(self, daemon_url: str, cwd: str, inp=None, out=None, secret: str | None = None):
        self.daemon_url = daemon_url.rstrip("/")
        self.secret = secret  # None: read <config dir>/daemon-secret on each call (the daemon may create it later)
        self.cwd = cwd
        self.channel_id = uuid.uuid4().hex[:12]
        self.inp = inp or sys.stdin.buffer
        self.out = out or sys.stdout.buffer
        self.wlock = threading.Lock()
        self.initialized = threading.Event()
        self.stopped = threading.Event()

    # -- framing: newline-delimited JSON-RPC (MCP stdio)
    def send(self, msg: dict) -> None:
        data = (json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8")
        with self.wlock:
            self.out.write(data)
            self.out.flush()

    def notify(self, method: str, params: dict) -> None:
        self.send({"jsonrpc": "2.0", "method": method, "params": params})

    # -- daemon calls
    def _daemon(self, method: str, path: str, body: dict | None = None, timeout: float = 30) -> tuple[int, dict | None]:
        data = json.dumps(body).encode() if body is not None else None
        secret = self.secret or S.read_secret()
        if not secret:
            return 0, None  # treated like an unreachable daemon
        headers = {S.HEADER: secret}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.daemon_url + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 loopback
                raw = r.read()
                return r.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as e:
            return e.code, None
        except (urllib.error.URLError, OSError):
            return 0, None

    # -- request handling
    def handle(self, msg: dict) -> None:
        method = msg.get("method")
        mid = msg.get("id")
        params = msg.get("params") or {}
        if method == "initialize":
            want = str(params.get("protocolVersion") or "")
            ver = want if want in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
            self.send({"jsonrpc": "2.0", "id": mid, "result": {
                "protocolVersion": ver,
                "capabilities": {"experimental": {"claude/channel": {}, "claude/channel/permission": {}}, "tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": "0.1.0"},
                "instructions": INSTRUCTIONS,
            }})
        elif method == "notifications/initialized":
            self.initialized.set()
            self._daemon("POST", "/channels", {"channel_id": self.channel_id, "cwd": self.cwd})
            threading.Thread(target=self.inbox_loop, daemon=True).start()
        elif method == "ping":
            self.send({"jsonrpc": "2.0", "id": mid, "result": {}})
        elif method == "tools/list":
            self.send({"jsonrpc": "2.0", "id": mid, "result": {"tools": [{
                "name": "say", "description": "Speak one short line on the TV (text-to-speech). Use for brief status only.",
                "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
            }]}})
        elif method == "tools/call":
            if params.get("name") == "say":
                text = str((params.get("arguments") or {}).get("text") or "")[:300]
                status, _ = self._daemon("POST", "/say", {"cwd": self.cwd, "text": text})
                self.send({"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": "said" if status == 200 else "bridge daemon unreachable"}]}})
            else:
                self.send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"unknown tool {params.get('name')}"}})
        elif method == "notifications/claude/channel/permission_request":
            threading.Thread(target=self.relay, args=(params,), daemon=True).start()
        elif method in ("notifications/cancelled", "notifications/roots/list_changed"):
            pass
        elif mid is not None:
            self.send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}})

    def relay(self, params: dict) -> None:
        """Forward a permission prompt to the TV via the daemon; emit a verdict only if the owner gave one."""
        status, body = self._daemon("POST", "/relay", {"params": params, "cwd": self.cwd}, timeout=900)
        if status == 200 and body and body.get("behavior") in ("allow", "deny"):
            self.notify("notifications/claude/channel/permission",
                        {"request_id": str(params.get("request_id")), "behavior": body["behavior"]})

    def inbox_loop(self) -> None:
        while not self.stopped.is_set():
            status, body = self._daemon("GET", f"/inbox?channel_id={self.channel_id}&wait=25", timeout=60)
            if status == 200 and body:
                for m in body.get("messages") or []:
                    self.notify("notifications/claude/channel", {
                        "content": str(m.get("text") or ""),
                        "meta": {"speaker": "owner", "via": "tv", "msg_id": str(m.get("id") or "")},
                    })
            elif status == 0:
                self.stopped.wait(5)

    def serve(self) -> None:
        for line in self.inp:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(msg, dict):
                self.handle(msg)
        self.stopped.set()


def main() -> int:
    port = os.environ.get("DRAGONOS_BRIDGE_PORT", "8765")
    Channel(f"http://127.0.0.1:{port}", os.getcwd()).serve()
    return 0


if __name__ == "__main__":
    sys.exit(main())
