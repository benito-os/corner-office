"""Agent SDK client options for a lane: the client factory, item-lane confinement, the lane browser's
tool sets.
"""
from __future__ import annotations

import logging
from collections import deque
from typing import Callable

from dragonos.desk.redact import redact
from dragonos.lanes.lanetools import LANE_SERVER
from dragonos.lanes.modes import SDK_MODE
from dragonos.lanes.records import LANE_MODES
from dragonos.lanes.storetools import READ_SERVER

log = logging.getLogger("dragonos.lanes")

ClientFactory = Callable[[dict, Callable], object]
# factory(options: dict, can_use_tool) -> client with: async connect(), async query(str),
# receive_messages() async iterator, async disconnect()
# options keys: item_id, cwd, session_id | resume, cli_path (None allowed);
# the orchestrator's also carry mcp_servers, allowed_tools, tools, setting_sources,
# strict_mcp_config, permission_mode and env (merged over DRAGONOS_LANE)

BROWSER_TOOL_PREFIX = "mcp__browser__"   # the lane browser's tools (config browser_mcp, Plan 5d)
BROWSER_ASK_TOOLS = frozenset({"mcp__browser__browser_file_upload",   # these still get a card
                               "mcp__browser__browser_evaluate"})
# Never, no card (R9/R10): arbitrary Node beside the profile; full request headers and bodies
# (bearer and refresh tokens); page-registered WebMCP tools (--no-webmcp leaves these two on).
BROWSER_DENY_TOOLS = frozenset({"mcp__browser__browser_run_code_unsafe",
                                "mcp__browser__browser_network_request",
                                "mcp__browser__browser_webmcp_list",
                                "mcp__browser__browser_webmcp_call"})


def item_lane_options(browser_mcp: list[str] | None = None, lane_server=None, *,
                      mode: str | None = None, hook=None, read_server=None,
                      env: dict[str, str] | None = None) -> dict:
    """Confinement an item lane adds to its spawn options: the project's own Claude Code settings
    only (``setting_sources=["project"]``: no user-level hooks, plugins or local settings), no MCP
    servers from any config (``strict_mcp_config`` with none given) and no claude.ai connectors.
    Without this a lane inherits the host's whole Claude Code setup: every user-level MCP server
    starts beside the lane (on Windows each gets a console window, and a desktop MCP server even a
    sign-in dialog) and the host's hooks fire inside the lane.

    ``browser_mcp`` (config ``browser_mcp``, Plan 5d) is a stdio command; when given, it is the
    lane's MCP server named ``browser``, still under ``strict_mcp_config``.

    ``lane_server`` (Plan 5e R10) is the lane's own in-process SDK server (``handoff_note``),
    served as ``dragonos_lane``; the Runner always passes one. No ``allowed_tools``:
    ``can_use_tool`` gates every tool.

    ``mode`` (v0.13.0 G14) is the task's lane mode, ``ask`` or ``auto`` only (ValueError otherwise: nothing
    unattended runs in bypass); it sets ``permission_mode``. ``hook`` is the lane's PreToolUse hook
    (``modes.make_hook``). The Runner passes both on every item lane start; without ``mode`` the key is
    left out (the SDK's own default, ``default``).

    ``read_server`` (v0.13.0 Task 9, R13) is the lane's ``dragon_read`` server (``storetools.read_server``):
    the read-only store tools every session has. Still no ``allowed_tools``: ``can_use_tool`` lets exactly
    ``READ_MCP_NAMES`` past the card gate.

    ``env`` (v0.13.2 Task 7) is merged into the lane's env: the shim directory on ``PATH``, the gate's variables
    and the lane's own temp dir (``install.gate_env``)."""
    options = {"setting_sources": ["project"], "strict_mcp_config": True,
               "env": {"ENABLE_CLAUDEAI_MCP_SERVERS": "false", **(env or {})}}
    if mode is not None:
        if mode not in LANE_MODES:
            raise ValueError(f"lane mode must be ask or auto, not {mode!r}")
        options["permission_mode"] = SDK_MODE[mode]
    if hook is not None:
        options["hooks"] = {"PreToolUse": [hook]}
    servers = {}
    if browser_mcp:
        cmd = list(browser_mcp)   # a copy: later config edits do not reach a lane's options
        servers["browser"] = {"command": cmd[0], "args": cmd[1:]}
        # CLI deny rules beat every allow rule, so a project's .claude/settings.json cannot
        # allow these past can_use_tool (R10).
        options["disallowed_tools"] = sorted(BROWSER_DENY_TOOLS)
    if lane_server is not None:
        servers[LANE_SERVER] = lane_server
    if read_server is not None:
        servers[READ_SERVER] = read_server
    if servers:
        options["mcp_servers"] = servers
    return options


async def _noop_hook(input_data, tool_use_id, context) -> dict:
    return {}


STDERR_LINE_MAX = 300


class StderrRing:
    """The SDK client's ``stderr`` callback (v0.13.1 L7-1): the CLI's last ``maxlen`` stderr lines, so a start
    failure can say what the CLI said. Blank lines are skipped; each line is redacted (Bearer and ``token=``
    values) and cut to ``STDERR_LINE_MAX`` characters, since a failure note reaches the owner's thread."""

    def __init__(self, maxlen: int = 40):
        self._lines: deque[str] = deque(maxlen=maxlen)

    def __call__(self, line: str) -> None:
        text = redact(str(line).rstrip())
        if text.strip():
            self._lines.append(text[:STDERR_LINE_MAX])

    def tail(self, n: int = 5) -> list[str]:
        return list(self._lines)[-n:] if n > 0 else []


def _sdk_factory(options: dict, can_use_tool) -> object:
    from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient, HookMatcher

    # Merged over the parent environment: lets a user-level hook recognise a lane session. An owner
    # session (v0.13.0) has no item id; its env carries DRAGONOS_SESSION instead.
    env = dict(options.get("env") or {})
    if "item_id" in options:
        env = {"DRAGONOS_LANE": options["item_id"], **env}
    # The SDK docs' workaround: a dummy PreToolUse hook keeps the stream open for can_use_tool.
    # A session passes its own PreToolUse hooks (modes.make_hook), which do the same.
    pre = (options.get("hooks") or {}).get("PreToolUse") or [_noop_hook]
    # The CLI's stderr into a ring (L7-1): without a callback the SDK does not pipe it at all.
    ring = StderrRing()
    kw = {
        "stderr": ring,
        "cwd": options["cwd"],
        "cli_path": options.get("cli_path"),
        "can_use_tool": can_use_tool,
        # Claude Code's own system prompt; None would send --system-prompt "" (an empty one). A session's own
        # (the pinned one's preset + DRAGON_PROMPT append) passes through.
        "system_prompt": options.get("system_prompt") or {"type": "preset", "preset": "claude_code"},
        "env": env,
        "hooks": {"PreToolUse": [HookMatcher(hooks=list(pre))]},
    }
    # The orchestrator's tool surface and confinement; item lanes carry the confinement keys and
    # mcp_servers (their own dragonos_lane server, plus the browser when configured); sessions
    # carry include_partial_messages (streamed deltas).
    for key in ("mcp_servers", "allowed_tools", "disallowed_tools", "tools", "setting_sources",
                "strict_mcp_config", "permission_mode", "include_partial_messages", "settings"):
        if key in options:
            kw[key] = options[key]
    if options.get("resume"):
        kw["resume"] = options["resume"]
    elif options.get("session_id"):
        kw["session_id"] = options["session_id"]
    client = ClaudeSDKClient(ClaudeAgentOptions(**kw))
    client.stderr_ring = ring
    return client
