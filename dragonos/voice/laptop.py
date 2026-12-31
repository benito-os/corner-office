"""Laptop items and lane prompts on the TV (Plan 4c Task 4): pure helpers for the engine's routing.

Moved in spirit from an earlier version's dragon/server.py ``_laptop_utterance``: the words, the verdict rule
(``gate.laptop_answer``), the dwell and the reply lines are Dragon's. No engine state lives here: the engine
routes, these decide. ``commit`` is the deferred write the engine runs after leaving its lock, under the
desk lock: a store laptop item goes through ``answer_item`` (via tv, so its TV gate applies), a lane
prompt through ``Runner.reply`` plus one owner ledger line.
"""
from __future__ import annotations

import logging

from dragonos.desk.answers import AnswerError, answer_item, item_json
from dragonos.desk.bridge_v1 import TEXT_OPTION
from dragonos.lanes.runner import LaneError
from dragonos.voice.gate import PERMISSION_KINDS, laptop_answer
from dragonos.voice.protocol import Question
from dragonos.voice.queue import lane_ask, lane_prompt_allowable, parse_lane_id
from dragonos.voice.say import (SAY_ALREADY_ANSWERED, SAY_CHANGED, SAY_DENIED, SAY_DONE, SAY_LAPTOP_KEYBOARD,
                                SAY_SENT, SAY_SORRY, SAY_WITHDRAWN)

log = logging.getLogger("dragonos.voice.laptop")

# Said alone on a deny-only card, these put it away for this device (UX-12); the laptop can still answer.
LATER_WORDS = frozenset({"later", "not now", "come back to this"})
PERMISSION_DWELL_S = 1.5   # a permission card must be on screen this long before an allow counts
# On a continue/ask card only these remote words navigate; every other phrase is text for the laptop.
# "details" (5c B12) is here too: it shows the raw text and never answers.
TV_NAV_ON_TEXT = frozenset({("next", None), ("scroll_down", None), ("scroll_up", None), ("details", None)})


def verdict(text: str, q: Question, phrase: str) -> tuple[str | None, str] | None:
    """``(option_id, text)`` the words answer on a laptop card, or None (``gate.laptop_answer``)."""
    return laptop_answer(text, q, phrase)


def store_option(option_id: str | None) -> str:
    """The store option for a verdict: free text (None) is the ``_text`` reply."""
    return TEXT_OPTION if option_id is None else option_id


def lane_reply_args(q: Question, prompt, option_id: str | None, text: str) -> dict:
    """``Runner.reply`` keywords for a verdict on a lane card."""
    if q.kind in PERMISSION_KINDS:
        return {"decision": option_id, "text": ""}
    ask = lane_ask(prompt)
    question = ask["question"] if ask is not None else _asked(q)
    label = next((o.label for o in q.options if o.id == option_id), option_id)
    return {"answers": {question: label if option_id is not None else text}, "text": ""}


def _asked(q: Question) -> str:
    """The question text of a lane ask card when the prompt no longer reads (R12a): its details are the
    question, then one ``- label`` line per option (``queue._lane_details``); ``body`` may be the why."""
    lines = q.details.split("\n") if q.details else []
    if len(lines) > len(q.options):
        return "\n".join(lines[:len(lines) - len(q.options)])
    return q.body


def reply_line(option_id: str | None) -> str:
    if option_id == "deny":
        return SAY_DENIED
    if option_id in ("allow", "done"):
        return SAY_DONE
    return SAY_SENT


def lane_pairs(store, runner) -> list[tuple[dict, object]]:
    """(item dict, Lane) for every lane with a pending prompt whose item is in the store; [] without a
    runner. A failure reads as no lane prompts (logged), never a failed refresh."""
    if runner is None:
        return []
    pairs = []
    try:
        lanes = runner.lanes.list()
    except Exception:  # noqa: BLE001 - the queue still shows store items
        log.exception("voice: lane records not read")
        return []
    for lane in lanes:
        if getattr(lane, "pending", None) is None:
            continue
        try:
            item = store.get(lane.item_id)
        except Exception:  # noqa: BLE001 - the orchestrator lane, or an item gone from the store
            continue
        pairs.append((item_json(item), lane))
    return pairs


def is_open(store, runner, q: Question) -> bool:
    """Is the card still waiting on the owner (the store item needs-owner, or the lane prompt pending)?"""
    lane = parse_lane_id(q.id)
    try:
        if lane is None:
            return store.get(q.id).state == "needs-owner"
        record = runner.lanes.get(lane[0]) if runner is not None else None
    except Exception:  # noqa: BLE001 - unreadable or gone: not open
        return False
    return record is not None and record.pending is not None and record.pending.id == lane[1]


def commit(store, runner, q: Question, option_id: str | None, said: str, *, deny_tools=(),
           mcp_tools=()) -> str:
    """Send one TV verdict back (the caller holds the desk lock, never the engine lock); the line to say."""
    lane = parse_lane_id(q.id)
    if lane is None:
        return _commit_item(store, runner, q, option_id, said)
    item_id, prompt_id = lane
    record = runner.lanes.get(item_id) if runner is not None else None
    prompt = record.pending if record is not None else None
    if prompt is None or prompt.id != prompt_id:
        return SAY_ALREADY_ANSWERED
    if option_id == "allow" and not lane_prompt_allowable(record, prompt, deny_tools=deny_tools,
                                                           mcp_tools=mcp_tools):
        return SAY_LAPTOP_KEYBOARD      # the card said allow, the prompt as it is now does not
    try:
        runner.reply(item_id, prompt_id, **lane_reply_args(q, prompt, option_id, said))
    except LaneError as e:
        if str(e) in ("no pending prompt", "prompt id mismatch"):
            return SAY_ALREADY_ANSWERED
        log.warning("voice: lane reply on %s failed: %s", item_id, e)
        return SAY_SORRY
    try:
        store.ledger(item_id, by="owner", note=f"tv: lane {option_id or 'reply'}")
    except Exception:  # noqa: BLE001 - the reply went out; the ledger line is the record only
        log.exception("voice: could not ledger the tv lane reply on %s", item_id)
    return reply_line(option_id)


def _commit_item(store, runner, q: Question, option_id: str | None, said: str) -> str:
    try:
        answer_item(store, runner, q.id, store_option(option_id), said, "tv", expect_updated=q.nonce)
    except AnswerError as e:
        if e.status == 409 and e.body.get("error") == "stale":
            return SAY_CHANGED
        if e.status == 409 and (e.body.get("detail") == "expired" or e.body.get("state") == "dropped"):
            return SAY_WITHDRAWN
        if e.status in (404, 409):
            return SAY_ALREADY_ANSWERED
        if e.status == 403:
            return SAY_LAPTOP_KEYBOARD
        log.warning("voice: tv answer %s on %s refused: %s", option_id, q.id, e.body)
        return SAY_SORRY
    return reply_line(option_id)
