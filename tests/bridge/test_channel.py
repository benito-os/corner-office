"""Channel server against a fake MCP client (stdio framing), with the real daemon + stub behind it."""
import io
import json
import threading
import time

from tests.bridge.conftest import http
from dragonos.bridge.channel import Channel


class Pipe:
    """A writable file-like the channel writes to; the test reads JSON-RPC lines from it."""

    def __init__(self):
        self.buf = io.BytesIO()
        self.cond = threading.Condition()
        self.lines = []

    def write(self, data):
        with self.cond:
            self.buf.write(data)
            for line in self.buf.getvalue().splitlines():
                pass
            self.lines = [json.loads(l) for l in self.buf.getvalue().splitlines() if l.strip()]
            self.cond.notify_all()

    def flush(self):
        pass

    def wait_for(self, pred, timeout=10):
        deadline = time.time() + timeout
        with self.cond:
            while time.time() < deadline:
                for m in self.lines:
                    if pred(m):
                        return m
                self.cond.wait(0.2)
        raise AssertionError("message not seen: " + json.dumps(self.lines)[:500])


def start_channel(bridge, cwd):
    inp_r, inp_w = io.BytesIO(), None
    out = Pipe()
    ch = Channel(bridge.url, cwd, inp=iter([]), out=out, secret=bridge.cfg.secret)  # we drive handle() directly instead of stdin
    return ch, out


def test_initialize_declares_channel_capabilities(bridge):
    ch, out = start_channel(bridge, "/r")
    ch.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2026-07-28"}})
    m = out.wait_for(lambda m: m.get("id") == 1)
    res = m["result"]
    assert res["protocolVersion"] == "2025-06-18"  # never echoes the revision Claude Code refuses to register
    assert res["capabilities"]["experimental"] == {"claude/channel": {}, "claude/channel/permission": {}}
    assert "tools" in res["capabilities"] and res["serverInfo"]["name"] == "dragonos"
    ch.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert out.wait_for(lambda m: m.get("id") == 2)["result"]["tools"][0]["name"] == "say"


def test_owner_utterance_becomes_channel_notification(stub, bridge):
    http("POST", bridge.url + "/hook", {"hook_event_name": "SessionStart", "session_id": "s7", "cwd": "/r7"})
    ch, out = start_channel(bridge, "/r7")
    ch.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
    ch.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
    time.sleep(0.3)
    http("POST", f"{stub.url}/stub/sessions/s7/inbox", {"text": "what did you change?"})
    m = out.wait_for(lambda m: m.get("method") == "notifications/claude/channel", timeout=15)
    assert m["params"]["content"] == "what did you change?"
    assert m["params"]["meta"]["speaker"] == "owner"
    ch.stopped.set()


def test_permission_relay_verdict(stub, bridge):
    http("POST", bridge.url + "/hook", {"hook_event_name": "SessionStart", "session_id": "s8", "cwd": "/r8"})
    ch, out = start_channel(bridge, "/r8")
    ch.handle({"jsonrpc": "2.0", "method": "notifications/claude/channel/permission_request",
               "params": {"request_id": "abcde", "tool_name": "Bash", "description": "Run shell command",
                          "input_preview": '{"command": "git push"}'}})
    deadline = time.time() + 5
    while time.time() < deadline:
        _, body = http("GET", stub.url + "/stub/questions")
        if body["questions"]:
            break
        time.sleep(0.05)
    (q,) = body["questions"]
    assert q["kind"] == "relay" and q["body"] == '{"command": "git push"}'
    http("POST", f"{stub.url}/stub/questions/{q['id']}/answer", {"option_id": "deny"})
    m = out.wait_for(lambda m: m.get("method") == "notifications/claude/channel/permission")
    assert m["params"] == {"request_id": "abcde", "behavior": "deny"}


def test_say_tool_posts_event(stub, bridge):
    http("POST", bridge.url + "/hook", {"hook_event_name": "SessionStart", "session_id": "s9", "cwd": "/r9"})
    ch, out = start_channel(bridge, "/r9")
    ch.handle({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "say", "arguments": {"text": "working on it"}}})
    assert out.wait_for(lambda m: m.get("id") == 5)["result"]["content"][0]["text"] == "said"
    assert stub.events[-1] == {"session_id": "s9", "type": "say", "text": "working on it", "at": stub.events[-1]["at"]}
