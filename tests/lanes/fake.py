"""Scripted stand-in for ClaudeSDKClient, so lane tests never spawn the Claude CLI."""
from __future__ import annotations

import asyncio
import contextlib
import threading
import uuid

from claude_agent_sdk import (
    AssistantMessage,
    ResultMessage,
    StreamEvent,
    SystemMessage,
    TextBlock,
    ToolPermissionContext,
)

_END = object()


class FakeClient:
    """Scripted client. `script` maps the n-th query (0-based) to a list of SDK messages to emit;
    a list element ("ask", input_dict) calls can_use_tool("AskUserQuestion", input_dict, ctx) first;
    ("permission", tool, input_dict) calls can_use_tool(tool, input_dict, ctx). Every result is
    recorded in `permission_results`; a cancelled callback ends the turn without raising.
    ("hold", event) waits until the threading.Event is set before playing the rest.
    ("tool", tool, input_dict) plays a tool call as the CLI would (v0.13.0 lane modes): the options'
    PreToolUse hooks first; a hook "ask" calls can_use_tool, a hook "deny" denies; with no hook
    decision the SDK mode decides (``auto``/``bypassPermissions`` allow without a card, ``default``
    calls can_use_tool). Each call lands in `tool_calls` as (tool, "hook-ask" | "hook-deny" | "mode"
    | "card"). `mode` is the SDK mode now (options, then set_permission_mode); `query_modes` the
    mode each query was sent in.
    An Exception instance in the list is raised from receive_messages(); the string "end"
    makes receive_messages() return (the stream ends without an error).
    `connect_error` makes connect() raise; `gate` (a threading.Event) holds connect() until set."""

    def __init__(self, options: dict, can_use_tool, script: dict[int, list], *,
                 connect_error: Exception | None = None, gate: threading.Event | None = None):
        self.options = options
        self.connect_error = connect_error
        self.gate = gate
        self.can_use_tool = can_use_tool
        self.script = script
        self.connected = False
        self.disconnected = False
        self.queries: list[str] = []
        self.permission_results: list = []
        self.modes: list[str] = []   # each set_permission_mode, in order (v0.13.0 sessions)
        self.order: list[tuple[str, str]] = []   # ("query", text) and ("mode", mode), interleaved
        self.interrupts = 0
        self.mode = options.get("permission_mode") or "default"
        self.query_modes: list[str] = []
        self.tool_calls: list[tuple[str, str]] = []
        self._queue: asyncio.Queue | None = None
        self._player: asyncio.Task | None = None    # the last turn queued
        self._current: asyncio.Task | None = None   # the turn playing (or played last)
        self._interrupting = False
        self._session_id = ""   # the last session id the script played (an interrupted turn's result carries it)

    async def connect(self):
        while self.gate is not None and not self.gate.is_set():
            await asyncio.sleep(0.005)
        if self.connect_error is not None:
            raise self.connect_error
        self._queue = asyncio.Queue()
        self.connected = True

    async def query(self, text: str):
        if not self.connected:
            raise RuntimeError("not connected")
        steps = list(self.script.get(len(self.queries), []))
        self.queries.append(text)
        self.query_modes.append(self.mode)
        self.order.append(("query", text))
        # Played in the background, chained after the previous turn, like a real session.
        self._player = asyncio.get_running_loop().create_task(self._play(steps, self._player))

    async def _play(self, steps: list, previous: asyncio.Task | None):
        if previous is not None:
            await asyncio.wait({previous})   # an interrupted turn before this one ends here without raising
            if previous.cancelled():   # a disconnect (an interrupted turn ends normally, with its result)
                raise asyncio.CancelledError
            if previous.exception() is not None:
                raise previous.exception()   # any other failure of the turn before still ends this one
        self._current = asyncio.current_task()
        try:
            await self._steps(steps)
        except asyncio.CancelledError:
            if not self._interrupting:
                raise
        if self._interrupting:   # interrupt(): the turn's result, before any queued turn plays
            self._interrupting = False
            await self._queue.put(interrupted(self._session_id))

    async def _steps(self, steps: list):
        for step in steps:
            if isinstance(step, str) and step == "end":   # the stream ends cleanly here
                await self._queue.put(_END)
            elif isinstance(step, tuple) and step and step[0] == "hold":
                await self._drain()
                while not step[1].is_set():   # a threading.Event the test sets
                    await asyncio.sleep(0.005)
            elif isinstance(step, tuple) and step and step[0] in ("ask", "permission"):
                tool, data = ("AskUserQuestion", step[1]) if step[0] == "ask" else step[1:3]
                await self._drain()   # like the CLI's ordered stream: earlier messages first
                try:
                    outcome = await self.can_use_tool(tool, data, ToolPermissionContext())
                except asyncio.CancelledError:
                    return   # the prompt was cancelled (lane stopped): the turn is gone
                self.permission_results.append(outcome)
            elif isinstance(step, tuple) and step and step[0] == "tool":
                await self._drain()
                try:
                    await self._tool(step[1], step[2])
                except asyncio.CancelledError:
                    return
            else:
                sid = getattr(step, "session_id", None) or (
                    (step.data or {}).get("session_id") if isinstance(step, SystemMessage) else None)
                self._session_id = sid or self._session_id
                await self._queue.put(step)

    async def _tool(self, tool: str, data: dict):
        decision = None
        for hook in (self.options.get("hooks") or {}).get("PreToolUse") or []:
            out = await hook({"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": data},
                             "toolu-fake", None)
            decision = ((out or {}).get("hookSpecificOutput") or {}).get("permissionDecision")
            if decision:
                break
        if decision == "deny":
            self.tool_calls.append((tool, "hook-deny"))
            return
        if decision != "ask" and self.mode in ("auto", "bypassPermissions"):
            self.tool_calls.append((tool, "mode"))
            return
        self.tool_calls.append((tool, "hook-ask" if decision == "ask" else "card"))
        self.permission_results.append(await self.can_use_tool(tool, data, ToolPermissionContext()))

    async def _drain(self):
        # Wait until the consumer has taken every queued message, then let it handle the last.
        for _ in range(1000):
            if self._queue.empty():
                break
            await asyncio.sleep(0)
        for _ in range(3):
            await asyncio.sleep(0)

    async def receive_messages(self):
        while True:
            message = await self._queue.get()
            if message is _END:
                return
            if isinstance(message, BaseException):
                raise message
            yield message

    async def set_permission_mode(self, mode: str):
        if not self.connected:
            raise RuntimeError("not connected")
        self.modes.append(mode)
        self.mode = mode
        self.order.append(("mode", mode))

    async def interrupt(self):
        """Like the CLI (v0.13.1 F-8): the turn playing now ends at once with an ``error_during_execution``
        result; turns queued after it still play. Nothing playing: nothing comes."""
        self.interrupts += 1
        turn = self._current
        if turn is None or turn.done():
            return
        self._interrupting = True
        turn.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await turn

    async def disconnect(self):
        self.disconnected = True
        self.connected = False
        for player in (self._player, self._current):   # a queued turn waits on the one playing
            if player is not None and not player.done():
                player.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await player
        if self._queue is not None:
            await self._queue.put(_END)


def make_factory(script: dict[int, list] | list[dict[int, list]], created: list, *,
                 fail_connects: int = 0, gate: threading.Event | None = None,
                 client_cls: type = FakeClient):
    """The first `fail_connects` clients fail to connect; every client waits on `gate`.
    A list of scripts gives the n-th client script[n] (an empty script past the end).
    `client_cls` is a FakeClient subclass a test uses for odd client behaviour."""
    def factory(options: dict, can_use_tool) -> FakeClient:
        error = RuntimeError("connect refused") if len(created) < fail_connects else None
        n = len(created)
        own = script if isinstance(script, dict) else (script[n] if n < len(script) else {})
        client = client_cls(options, can_use_tool, own, connect_error=error, gate=gate)
        created.append(client)
        return client
    return factory


def result(session_id="s1", turns=1, cost=0.0) -> ResultMessage:
    return ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                         num_turns=turns, session_id=session_id, total_cost_usd=cost, result="")


def interrupted(session_id="s1") -> ResultMessage:
    """The result the CLI ends an interrupted turn with."""
    return ResultMessage(subtype="error_during_execution", duration_ms=1, duration_api_ms=1, is_error=True,
                         num_turns=1, session_id=session_id, total_cost_usd=None, result="")


def said(text) -> AssistantMessage:
    return AssistantMessage(content=[TextBlock(text=text)], model="fake")


def init(session_id="s1") -> SystemMessage:
    return SystemMessage(subtype="init", data={"session_id": session_id})


def delta(text, session_id="s1") -> StreamEvent:
    """A streamed text delta, as ``include_partial_messages=True`` yields it."""
    return StreamEvent(uuid=uuid.uuid4().hex, session_id=session_id,
                       event={"type": "content_block_delta", "index": 0,
                              "delta": {"type": "text_delta", "text": text}})
