"""An item lane's own tools, served as an in-process SDK MCP server per lane (Plan 5e R10).

``handoff_note``: the lane records what is done, the next step and open questions before it
stops, so a fresh session (here or on another host) can pick the item up. ``grade_rubric``
(v0.12.0 D3): the lane grades its item's outcome rubric, each criterion met or not with evidence.
A handler never raises: refusals and failures come back as text starting ``error: ``.
"""
from __future__ import annotations

import logging
from typing import Awaitable, Callable

from claude_agent_sdk import create_sdk_mcp_server, tool

log = logging.getLogger("dragonos.lanes")

LANE_SERVER = "dragonos_lane"
HANDOFF_TOOL = f"mcp__{LANE_SERVER}__handoff_note"
# v0.12.0 D8: the lane's own tools, the only names can_use_tool lets past the card gate (no desk
# card per call). Each one only records into the item; none can start a lane, answer, merge or send.
LANE_TOOL_NAMES: tuple[str, ...] = ("handoff_note", "grade_rubric")
LANE_MCP_NAMES: tuple[str, ...] = tuple(f"mcp__{LANE_SERVER}__{n}" for n in LANE_TOOL_NAMES)
MAX_FIELD = 2000   # characters kept of each note field

_S = {"type": "string"}
HANDOFF_SCHEMA = {"type": "object",
                  "properties": {"done": _S, "next": _S, "open": _S},
                  "required": ["done", "next"]}
HANDOFF_DESCRIPTION = (
    "Record the handoff note for this item before you stop: what is done, the next step and any "
    "open questions (DragonOS shows it to the next session, on this host or another)"
)

_RESULT = {"type": "object",
           "properties": {"id": _S, "met": {"type": "boolean"}, "evidence": _S},
           "required": ["id", "met"]}
GRADE_SCHEMA = {"type": "object",
                "properties": {"results": {"type": "array", "items": _RESULT}},
                "required": ["results"]}
GRADE_DESCRIPTION = (
    "Grade this item's outcome rubric before you say Done: one result per criterion you checked, with its "
    "id, met (true or false) and evidence (a commit sha, file:line or a command output line; met needs it)"
)


def _text(text: str) -> dict:
    return {"content": [{"type": "text", "text": text}]}


def _field(args: dict, key: str) -> str:
    value = args.get(key, "")
    if not isinstance(value, str):
        raise ValueError(f"{key} must be text")
    return value.strip()[:MAX_FIELD]


def make_lane_server(on_note: Callable[[dict], Awaitable[str]],
                     on_grade: Callable[[list], Awaitable[str]] | None = None):
    """The SDK server ``dragonos_lane`` with ``handoff_note(done, next, open="")`` and
    ``grade_rubric(results)``. ``on_note`` gets ``{"done", "next", "open"}`` (each trimmed, at most
    2000 characters) and returns the reply; ``on_grade`` gets the results list and returns the reply
    (a ValueError is a refusal). Without ``on_grade`` grading is refused."""

    async def handoff_note(args: dict) -> dict:
        args = args if isinstance(args, dict) else {}
        try:
            note = {key: _field(args, key) for key in ("done", "next", "open")}
        except ValueError as e:
            return _text(f"error: {e}")
        if not note["done"] or not note["next"]:
            return _text("error: done and next are required")
        try:
            return _text(await on_note(note))
        except Exception as e:  # noqa: BLE001 - a handler never raises to the SDK
            log.warning("lanes: handoff_note failed: %s: %s", type(e).__name__, e)
            return _text(f"error: {type(e).__name__}: {e}")

    async def grade_rubric(args: dict) -> dict:
        args = args if isinstance(args, dict) else {}
        results = args.get("results")
        if not isinstance(results, list) or not results \
                or not all(isinstance(r, dict) for r in results):
            return _text("error: results must be a non-empty list of {id, met, evidence}")
        if on_grade is None:
            return _text("error: grading is not available in this lane")
        try:
            return _text(await on_grade(results))
        except ValueError as e:
            return _text(f"error: {e}")
        except Exception as e:  # noqa: BLE001 - a handler never raises to the SDK
            log.warning("lanes: grade_rubric failed: %s: %s", type(e).__name__, e)
            return _text(f"error: {type(e).__name__}: {e}")

    tools = [tool("handoff_note", HANDOFF_DESCRIPTION, HANDOFF_SCHEMA)(handoff_note),
             tool("grade_rubric", GRADE_DESCRIPTION, GRADE_SCHEMA)(grade_rubric)]
    return create_sdk_mcp_server(LANE_SERVER, "1.0.0", tools)
