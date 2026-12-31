"""Map Agent SDK messages to JSON-safe transcript entries (pure)."""
from __future__ import annotations

import json

from claude_agent_sdk import (
    AssistantMessage,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

MAX_TEXT = 4000
_CUT = " …[cut]"


def _cut(text: str) -> str:
    return text if len(text) <= MAX_TEXT else text[:MAX_TEXT] + _CUT


def _result_text(content) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    return "\n".join(str(part.get("text", "")) for part in content
                     if isinstance(part, dict) and part.get("type") == "text")


def _tool_result(block: ToolResultBlock) -> dict:
    return {"kind": "tool_result", "tool_use_id": block.tool_use_id,
            "text": _cut(_result_text(block.content)), "is_error": bool(block.is_error)}


def entries_from_message(message: object) -> list[dict]:
    if isinstance(message, AssistantMessage):
        entries: list[dict] = []
        for block in message.content:
            if isinstance(block, TextBlock):
                entries.append({"kind": "text", "role": "assistant", "text": _cut(block.text)})
            elif isinstance(block, ToolUseBlock):
                entries.append({"kind": "tool_use", "id": block.id, "name": block.name,
                                "input": json.dumps(block.input, ensure_ascii=False,
                                                    default=str)[:MAX_TEXT]})
            elif isinstance(block, ToolResultBlock):
                entries.append(_tool_result(block))
        return entries
    if isinstance(message, UserMessage):
        if isinstance(message.content, str):
            return []
        return [_tool_result(b) for b in message.content if isinstance(b, ToolResultBlock)]
    if isinstance(message, SystemMessage):
        if message.subtype != "init":
            return []
        data = message.data or {}
        entry = {"kind": "system", "subtype": "init", "session_id": data.get("session_id")}
        for key in ("tools", "mcp_servers"):   # what the session can reach, for audit
            if key in data:
                entry[key] = data[key]
        return [entry]
    if isinstance(message, ResultMessage):
        return [{"kind": "result", "subtype": message.subtype, "is_error": bool(message.is_error),
                 "num_turns": message.num_turns, "cost_usd": message.total_cost_usd,
                 "session_id": message.session_id, "text": _cut(message.result or "")}]
    return []
