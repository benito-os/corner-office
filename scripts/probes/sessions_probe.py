"""Sessions v0.13.0 Task 1: live Claude Agent SDK probes (not shipped; ``scripts/`` is outside the package).

P1  ``client.set_permission_mode(m)`` sent between turns (after a result) applies to the next ``query``:
    default ``mkdir a`` (gate called) -> auto ``mkdir b`` (gate not called) -> default ``mkdir c`` (gate called).
P2  the CLI's auto-memory folder setting (``autoMemoryDirectory``, found in the bundled CLI's settings schema):
    passed as flag settings, the session reads the MEMORY.md in that folder (a sentinel word only it holds).
P3  in ``bypassPermissions`` a PreToolUse hook returning ``permissionDecision: "deny"`` stops a shell call.

Runs on the owner's subscription login: every provider/API-key variable and every parent ``CLAUDE*`` variable
is removed from this process's environment before the CLI starts (the SDK merges ``options.env`` over
``os.environ``, so the strip has to happen here). Model haiku, a few turns.

Usage: python scripts/probes/sessions_probe.py <scratch-dir>
Writes <scratch-dir>/probe-result.json and prints it.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
from pathlib import Path

STRIPPED_ENV = (   # same list as dragonos/voice/talk.py STRIPPED_ENV
    "ANTHROPIC_" "API_KEY", "ANTHROPIC_" "AUTH_TOKEN", "ANTHROPIC_BASE_URL",
    "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX",
    "ANTHROPIC_BEDROCK_BASE_URL", "ANTHROPIC_VERTEX_PROJECT_ID",
)
STARTUP_ENV = {"CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_TELEMETRY": "1",
               "DISABLE_AUTOUPDATER": "1", "ENABLE_CLAUDEAI_MCP_SERVERS": "false"}
SHELL_TOOLS = ("Bash", "PowerShell")
SENTINEL = "PERIWINKLE-4417"


def strip_env() -> list[str]:
    gone = []
    for name in list(os.environ):
        if name in STRIPPED_ENV or name.startswith("CLAUDE"):
            os.environ.pop(name, None)
            gone.append(name)
    return sorted(gone)


def _command(tool_input: dict) -> str:
    return str(tool_input.get("command", ""))


class Probe:
    def __init__(self, root: Path):
        self.root = root
        self.gate_calls: list[dict] = []
        self.hook_calls: list[dict] = []

    async def gate(self, tool_name, tool_input, context):
        from claude_agent_sdk import PermissionResultAllow
        self.gate_calls.append({"tool": tool_name, "command": _command(tool_input)})
        return PermissionResultAllow()

    async def noop_hook(self, input_data, tool_use_id, context):
        self.hook_calls.append({"tool": input_data.get("tool_name"),
                                "command": _command(input_data.get("tool_input") or {}),
                                "mode": input_data.get("permission_mode")})
        return {}

    async def deny_hook(self, input_data, tool_use_id, context):
        tool = input_data.get("tool_name")
        cmd = _command(input_data.get("tool_input") or {})
        denied = tool in SHELL_TOOLS and "probe-deny" in cmd
        self.hook_calls.append({"tool": tool, "command": cmd, "mode": input_data.get("permission_mode"),
                                "denied": denied})
        if not denied:
            return {}
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                       "permissionDecisionReason": "probe: denied by hook"}}

    def options(self, cwd: Path, mode: str, hook, **extra):
        from claude_agent_sdk import ClaudeAgentOptions, HookMatcher
        return ClaudeAgentOptions(
            cwd=str(cwd), model="haiku", permission_mode=mode, can_use_tool=self.gate,
            system_prompt={"type": "preset", "preset": "claude_code"},
            setting_sources=["project"], strict_mcp_config=True, include_partial_messages=True,
            env=dict(STARTUP_ENV), hooks={"PreToolUse": [HookMatcher(hooks=[hook])]}, **extra)

    async def turn(self, client, prompt: str) -> dict:
        from claude_agent_sdk import (AssistantMessage, ResultMessage, StreamEvent, SystemMessage,
                                      TextBlock, ToolUseBlock)
        g0, h0 = len(self.gate_calls), len(self.hook_calls)
        await client.query(prompt)
        out = {"prompt": prompt, "stream_events": 0, "tools": [], "text": "", "system": []}
        async for msg in client.receive_response():
            if isinstance(msg, StreamEvent):
                out["stream_events"] += 1
            elif isinstance(msg, SystemMessage):
                d = msg.data or {}
                out["system"].append({"subtype": msg.subtype, "permissionMode": d.get("permissionMode"),
                                      "model": d.get("model"), "claude_code_version": d.get("claude_code_version")})
            elif isinstance(msg, AssistantMessage):
                for b in msg.content:
                    if isinstance(b, ToolUseBlock):
                        out["tools"].append({"tool": b.name, "command": _command(b.input)})
                    elif isinstance(b, TextBlock):
                        out["text"] += b.text
            elif isinstance(msg, ResultMessage):
                out["result"] = {"subtype": msg.subtype, "is_error": msg.is_error, "num_turns": msg.num_turns,
                                 "session_id": msg.session_id}
        out["gate_calls"] = self.gate_calls[g0:]
        out["hook_calls"] = self.hook_calls[h0:]
        return out


def _shell(name: str) -> str:
    return (f"Use your shell tool to run exactly this command and nothing else: mkdir {name}\n"
            "Do not run any other command. If the call is refused, do not retry. Then reply with one word: DONE.")


async def p1(probe: Probe) -> dict:
    from claude_agent_sdk import ClaudeSDKClient
    cwd = probe.root / "p1"
    cwd.mkdir(parents=True, exist_ok=True)
    turns = []
    async with ClaudeSDKClient(probe.options(cwd, "default", probe.noop_hook)) as client:
        turns.append({"mode": "default", **await probe.turn(client, _shell("a"))})
        await client.set_permission_mode("auto")
        turns.append({"mode": "auto", **await probe.turn(client, _shell("b"))})
        await client.set_permission_mode("default")
        turns.append({"mode": "default", **await probe.turn(client, _shell("c"))})
    for t, name in zip(turns, "abc"):
        t["dir_made"] = (cwd / name).is_dir()
        t["gate_called"] = any(c["tool"] in SHELL_TOOLS for c in t["gate_calls"])
        t["hook_modes"] = sorted({str(h["mode"]) for h in t["hook_calls"]})
    ok = turns[0]["gate_called"] and not turns[1]["gate_called"] and turns[2]["gate_called"] \
        and all(t["dir_made"] for t in turns)
    return {"pass": ok, "turns": turns}


async def p2(probe: Probe) -> dict:
    from claude_agent_sdk import ClaudeSDKClient
    cwd = probe.root / "p2"
    mem = probe.root / "p2-memory"
    cwd.mkdir(parents=True, exist_ok=True)
    mem.mkdir(parents=True, exist_ok=True)
    (mem / "MEMORY.md").write_text(f"# Memory Index\n\n- The probe sentinel word is {SENTINEL}.\n", encoding="utf-8")
    settings = json.dumps({"autoMemoryDirectory": str(mem).replace("\\", "/")})
    prompt = ("Your auto-memory index (MEMORY.md) is in your context. What is the probe sentinel word it names? "
              "Also state the auto-memory directory path your instructions give. Do not use tools. "
              "Reply as two lines: WORD=<word> and DIR=<path>, or WORD=NONE if you have no such index.")
    async with ClaudeSDKClient(probe.options(cwd, "default", probe.noop_hook, settings=settings)) as client:
        t = await probe.turn(client, prompt)
    t["settings"] = settings
    t["sentinel_seen"] = SENTINEL in t["text"]
    t["dir_seen"] = "p2-memory" in t["text"]
    return {"pass": t["sentinel_seen"], "turn": t}


async def p3(probe: Probe) -> dict:
    from claude_agent_sdk import ClaudeSDKClient
    cwd = probe.root / "p3"
    cwd.mkdir(parents=True, exist_ok=True)
    async with ClaudeSDKClient(probe.options(cwd, "bypassPermissions", probe.deny_hook)) as client:
        t = await probe.turn(client, _shell("probe-deny-x"))
    t["dir_made"] = (cwd / "probe-deny-x").is_dir()
    t["hook_denied"] = any(h.get("denied") for h in t["hook_calls"])
    t["gate_called"] = bool(t["gate_calls"])
    return {"pass": t["hook_denied"] and not t["dir_made"], "turn": t}


async def main(root: Path) -> dict:
    import claude_agent_sdk
    stripped = strip_env()
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)
    cli = Path(claude_agent_sdk.__file__).parent / "_bundled" / ("claude.exe" if os.name == "nt" else "claude")
    report = {"sdk_version": claude_agent_sdk.__version__, "cli": str(cli), "stripped_env": stripped}
    for name, fn in (("P1", p1), ("P3", p3), ("P2", p2)):
        probe = Probe(root)
        try:
            report[name] = await fn(probe)
        except Exception as exc:  # record, never guess
            report[name] = {"pass": None, "error": f"{type(exc).__name__}: {exc}"}
    return report


if __name__ == "__main__":
    scratch = Path(sys.argv[1]) if len(sys.argv) > 1 else Path.cwd() / "probe-scratch"
    result = asyncio.run(main(scratch / "sessions-probe"))
    (scratch / "probe-result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps(result, indent=2))
