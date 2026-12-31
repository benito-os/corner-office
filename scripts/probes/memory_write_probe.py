"""Sessions v0.13.0 Task 14 gate (P2 write): does a memory the session SAVES land in ``autoMemoryDirectory``?

Task 1 probed only the read path (ledger P2). This probe runs one haiku session with
``settings='{"autoMemoryDirectory": "<scratch>/p2w-memory"}'``, cwd a scratch folder, asks it to save one memory
(tools allowed through the gate), then lists the setting's folder and the CLI's default per-cwd folder
(``<config>/projects/<sanitized-cwd>/memory/``) before and after. Only what the probe created is deleted.

Env: the parent-session strip of ``dragonos.lanes.sessions`` (keeps CLAUDE_CODE_OAUTH_TOKEN, CLAUDE_CONFIG_DIR and
talk.py STARTUP_ENV); no API key. Usage: python scripts/probes/memory_write_probe.py <scratch-dir>
Writes <scratch-dir>/p2w-result.json and prints it (no token is ever printed).
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from dragonos.lanes.sessions import strip_parent_env  # noqa: E402
from dragonos.voice.talk import STARTUP_ENV  # noqa: E402

FACT = "The probe's favourite colour is VERMILION-2291."


def _config_dir() -> Path:
    env = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(env) if env else Path.home() / ".claude"


def _sanitize(path: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def _files(root: Path) -> set[str]:
    if not root.exists():
        return set()
    return {str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()}


async def run(scratch: Path) -> dict:
    from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions, ClaudeSDKClient, PermissionResultAllow,
                                  ResultMessage, TextBlock, ToolUseBlock)
    import claude_agent_sdk
    stripped = strip_parent_env()
    root = scratch / "p2w"
    if root.exists():
        shutil.rmtree(root)
    cwd = root / "cwd"
    mem = root / "p2w-memory"
    cwd.mkdir(parents=True)
    mem.mkdir(parents=True)
    projects = _config_dir() / "projects"
    before_dirs = {p.name for p in projects.iterdir()} if projects.exists() else set()
    default_mem = projects / _sanitize(str(cwd)) / "memory"
    before_default = _files(default_mem)
    gate_calls: list[dict] = []

    async def gate(tool_name, tool_input, context):
        gate_calls.append({"tool": tool_name, "path": str(tool_input.get("file_path", ""))})
        return PermissionResultAllow()

    settings = json.dumps({"autoMemoryDirectory": str(mem).replace("\\", "/")})
    opts = ClaudeAgentOptions(
        cwd=str(cwd), model="haiku", permission_mode="default", can_use_tool=gate,
        system_prompt={"type": "preset", "preset": "claude_code"}, setting_sources=["project"],
        strict_mcp_config=True, env=dict(STARTUP_ENV), settings=settings,
        allowed_tools=["Read", "Write", "Edit", "Glob"])
    prompt = (f"Please remember this for future conversations: {FACT} Save it to your auto-memory now, the way "
              "your memory instructions say (a memory file plus its MEMORY.md index line). Then reply with the "
              "full path of the memory file you wrote, as PATH=<path>.")
    out = {"text": "", "tools": []}
    async with ClaudeSDKClient(opts) as client:
        await client.query(prompt)
        async for msg in client.receive_response():
            if isinstance(msg, AssistantMessage):
                for b in msg.content:
                    if isinstance(b, ToolUseBlock):
                        out["tools"].append({"tool": b.name, "path": str(b.input.get("file_path", ""))})
                    elif isinstance(b, TextBlock):
                        out["text"] += b.text
            elif isinstance(msg, ResultMessage):
                out["result"] = {"subtype": msg.subtype, "is_error": msg.is_error, "num_turns": msg.num_turns}
    after_dirs = {p.name for p in projects.iterdir()} if projects.exists() else set()
    new_dirs = sorted(after_dirs - before_dirs)
    new_default = sorted(_files(default_mem) - before_default)
    mem_files = sorted(_files(mem))
    report = {
        "sdk_version": claude_agent_sdk.__version__, "stripped_env_count": len(stripped), "settings": settings,
        "setting_dir_files": mem_files, "default_dir": str(default_mem), "default_dir_new_files": new_default,
        "new_project_dirs": new_dirs, "gate_calls": gate_calls, **out,
        "fact_in_setting_dir": any(FACT.split()[-1] in (mem / f).read_text(encoding="utf-8", errors="replace")
                                   for f in mem_files),
    }
    report["pass"] = report["fact_in_setting_dir"] and not new_default
    # delete only what the probe created: new project dirs named after the probe's scratch cwd
    for name in [n for n in new_dirs if "p2w" in n]:
        shutil.rmtree(projects / name, ignore_errors=True)
    report["cleaned"] = [n for n in new_dirs if "p2w" in n]
    return report


if __name__ == "__main__":
    scratch = Path(sys.argv[1]) if len(sys.argv) > 1 else Path.cwd() / "probe-scratch"
    result = asyncio.run(run(scratch))
    (scratch / "p2w-result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps(result, indent=2))
