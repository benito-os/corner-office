"""Harden v0.13.1 Task 1 (L7-1): start one laptop owner session the way the lane host does, and say why it fails.

Builds the production ``session_options(...)`` for a ``Session`` whose folder is a fresh
``<laptop_root>/_new/probe-<ts>`` (``git init``), strips this process's env with ``strip_parent_env()`` (the
owner's subscription login only: every API-key/provider variable and parent ``CLAUDE*`` marker goes), builds the
client with the production ``_sdk_factory``, connects, sends "say ok" and writes what happened to a JSON file:
init (model, permission mode, CLI version), first text, elapsed times, the error if any, every CLI stderr line.
Model haiku. Not shipped (``scripts/`` is outside the package).

Vary one factor per run:
  --no-settings          leave out the flag settings (``autoMemoryDirectory``)
  --no-hook              no session PreToolUse hook (the factory's no-op hook instead)
  --no-read-server       no in-process ``dragon_read`` server
  --sources LIST         setting sources, comma separated (default user,project,local)
  --folder PATH          an existing folder instead of a fresh one
  --no-git               the fresh folder without ``git init`` (as the live S-2 folder was)
  --debug                pass ``--debug-to-stderr`` to the CLI (more stderr lines)
  --priority CLASS       set this process's priority class first (normal | below); the CLI inherits it
  --extra-arg FLAG       pass ``--FLAG`` to the CLI (repeatable; e.g. a bogus flag to force a start failure)
  --timeout S            overall limit in seconds (default 120)
  --out FILE             the JSON file (default $DRAGONOS_PROBE_SCRATCH or the temp dir, l71-<ts>.json)

Usage: python scripts/probes/lanehost_session_probe.py [flags]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SCRATCH = Path(os.environ.get("DRAGONOS_PROBE_SCRATCH") or tempfile.gettempdir())


def _args(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--no-settings", action="store_true")
    p.add_argument("--no-hook", action="store_true")
    p.add_argument("--no-read-server", action="store_true")
    p.add_argument("--sources", default="user,project,local")
    p.add_argument("--folder")
    p.add_argument("--no-git", action="store_true")
    p.add_argument("--debug", action="store_true")
    p.add_argument("--priority", choices=("normal", "below"))
    p.add_argument("--extra-arg", action="append")
    p.add_argument("--timeout", type=float, default=120.0)
    p.add_argument("--out")
    return p.parse_args(argv)


async def _run(a, out: dict, t0: float) -> None:
    from dragonos import config as cfgmod
    from dragonos.claudehome.layout import live_memory_dir
    from dragonos.lanes import sessions as sessmod
    from dragonos.lanes.records import Session
    from dragonos.lanes.sdkopts import _sdk_factory
    from dragonos.lanes.storetools import read_server

    cfg = cfgmod.load()
    root = cfg.sessions.laptop_root
    out["laptop_root"] = str(root)
    if a.folder:
        folder = Path(a.folder)
        out["fresh_folder"] = False
    else:
        folder = Path(root) / "_new" / f"probe-{time.strftime('%Y%m%d-%H%M%S')}"
        folder.mkdir(parents=True)
        out["fresh_folder"] = True
        if not a.no_git:
            subprocess.run(["git", "init", "-q", str(folder)], check=True, timeout=30)
    out["folder"] = folder.as_posix()
    rec = Session(sid="S-probe", name="probe", host="laptop", folder=folder.as_posix(), mode="ask",
                  state="starting")
    rs = None if a.no_read_server else read_server(None, rec.sid, session=True)
    memory = None if a.no_settings else live_memory_dir(root).as_posix()
    options = sessmod.session_options(rec, cfg, read_server=rs, memory_dir=memory)
    options["setting_sources"] = [s for s in a.sources.split(",") if s]
    if a.no_hook:
        options.pop("hooks", None)
    out["options"] = {k: (v if isinstance(v, (str, int, float, bool, list, type(None))) else repr(type(v)))
                      for k, v in options.items() if k not in ("env", "hooks", "mcp_servers")}
    out["options"]["env_keys"] = sorted(options.get("env") or {})
    out["options"]["hooks"] = len((options.get("hooks") or {}).get("PreToolUse") or [])
    out["options"]["mcp_servers"] = sorted(options.get("mcp_servers") or {})
    out["stripped"] = sessmod.strip_parent_env()
    out["api_key_in_env"] = any(k in os.environ for k in ("ANTHROPIC_" "API_KEY", "ANTHROPIC_" "AUTH_TOKEN"))

    stderr: list[str] = out["stderr"]

    async def allow(tool_name, tool_input, context):
        from claude_agent_sdk import PermissionResultAllow
        return PermissionResultAllow()

    out["t_before_connect"] = round(time.monotonic() - t0, 2)
    client = _sdk_factory(options, allow)
    client.options.model = "haiku"
    ring = client.stderr_ring   # the production ring still gets every line (the failure note reads it)

    def on_stderr(line: str) -> None:
        ring(line)
        stderr.append(f"{time.monotonic() - t0:7.2f} {line.rstrip()}")

    client.options.stderr = on_stderr
    extra = dict(client.options.extra_args or {})
    if a.debug:
        extra["debug-to-stderr"] = None
    for flag in a.extra_arg or ():
        extra[flag] = None
    client.options.extra_args = extra
    try:
        try:
            await client.connect()
        except Exception as e:
            from dragonos.lanes.sessions import start_failure_note
            out["note"] = start_failure_note(e, client)   # what the owner's thread would show
            raise
        out["connect_s"] = round(time.monotonic() - t0, 2)
        try:
            out["cli_priority"] = _pid_priority(client._transport._process.pid)
        except Exception as e:   # noqa: BLE001 - diagnostics only
            out["cli_priority"] = f"{type(e).__name__}: {e}"
        await client.query("say ok")
        from claude_agent_sdk import AssistantMessage, ResultMessage, SystemMessage, TextBlock
        async for msg in client.receive_response():
            if isinstance(msg, SystemMessage) and msg.subtype == "init":
                d = msg.data or {}
                out["init"] = {"model": d.get("model"), "permissionMode": d.get("permissionMode"),
                               "claude_code_version": d.get("claude_code_version"),
                               "apiKeySource": d.get("apiKeySource"),
                               "mcp_servers": d.get("mcp_servers"), "init_s": round(time.monotonic() - t0, 2)}
            elif isinstance(msg, AssistantMessage) and "first_text" not in out:
                text = "".join(b.text for b in msg.content if isinstance(b, TextBlock))
                if text:
                    out["first_text"] = text[:200]
                    out["first_text_s"] = round(time.monotonic() - t0, 2)
            elif isinstance(msg, ResultMessage):
                out["result"] = {"subtype": msg.subtype, "is_error": msg.is_error,
                                 "s": round(time.monotonic() - t0, 2)}
        out["outcome"] = "ok"
    finally:
        try:
            await asyncio.wait_for(client.disconnect(), 10)
        except BaseException as e:   # noqa: BLE001 - the probe reports, never hides the first error
            out["disconnect_error"] = f"{type(e).__name__}: {e}"


PRIORITY = {"normal": 0x20, "below": 0x4000}


def _priority(name: str | None) -> str | None:
    """This process's priority class after setting ``name`` (Windows only; None elsewhere)."""
    if os.name != "nt":
        return None
    import ctypes
    k32 = ctypes.windll.kernel32
    k32.GetCurrentProcess.restype = ctypes.c_void_p
    proc = ctypes.c_void_p(k32.GetCurrentProcess())
    if name:
        k32.SetPriorityClass(proc, PRIORITY[name])
    cls = k32.GetPriorityClass(proc)
    return {v: k for k, v in PRIORITY.items()}.get(cls, hex(cls))


def _pid_priority(pid: int) -> dict | None:
    """CPU class, I/O priority and memory priority of process ``pid`` (Windows only)."""
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.GetProcessInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    h = k32.OpenProcess(0x0400 | 0x1000, False, pid)
    if not h:
        return {"pid": pid, "error": ctypes.get_last_error()}
    io, mem = wintypes.ULONG(0), wintypes.ULONG(0)
    st = ctypes.WinDLL("ntdll").NtQueryInformationProcess(h, 33, ctypes.byref(io), 4, None)
    ok = k32.GetProcessInformation(h, 0, ctypes.byref(mem), 4)
    res = {"pid": pid, "class": hex(k32.GetPriorityClass(h)), "io": io.value if st == 0 else None,
           "memory": mem.value if ok else None}
    k32.CloseHandle(h)
    return res


def main(argv=None) -> int:
    a = _args(argv)
    out_path = Path(a.out) if a.out else SCRATCH / f"l71-{time.strftime('%Y%m%d-%H%M%S')}.json"
    t0 = time.monotonic()
    out: dict = {"argv": sys.argv[1:], "pid": os.getpid(), "user": os.environ.get("USERNAME"),
                 "stdin_isatty": sys.stdin.isatty() if sys.stdin else None,
                 "has_console": bool(sys.stdout and sys.stdout.isatty()), "stderr": [],
                 "started": time.strftime("%Y-%m-%dT%H:%M:%S"),
                 "priority_before": _priority(None), "priority": _priority(a.priority)}
    try:
        asyncio.run(asyncio.wait_for(_run(a, out, t0), a.timeout))
    except BaseException as e:   # noqa: BLE001 - written to the file
        out["outcome"] = "error"
        out["error"] = f"{type(e).__name__}: {e}"
    out["elapsed_s"] = round(time.monotonic() - t0, 2)
    if out.get("fresh_folder") and out.get("folder"):
        for _ in range(5):   # the CLI may still hold its cwd for a moment after disconnect
            shutil.rmtree(out["folder"], ignore_errors=True)
            if not Path(out["folder"]).exists():
                break
            time.sleep(1)
    out["stderr"] = out["stderr"][-400:]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(out, indent=1), encoding="utf-8")
    summary = {k: out.get(k) for k in ("outcome", "error", "priority", "t_before_connect", "connect_s",
                                       "first_text", "elapsed_s")}
    summary["stderr_lines"] = len(out["stderr"])
    try:
        print(json.dumps(summary))
    except Exception:   # no console under a scheduled task
        pass
    return 0 if out.get("outcome") == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
