"""Shared test helpers for Plan 4c Task 4: laptop items filed as the bridge files them, and a fake lane runner.

Laptop items go through ``bridge_api.build_question`` and ``bridge_v1.item_from_question`` (what
``POST /v1/questions`` does), so the TV sees exactly the rows the desk stores.
"""
from __future__ import annotations

import datetime as _dt
import time

from dragonos.bridge_api import build_question
from dragonos.desk.bridge_v1 import item_from_question
from dragonos.lanes.records import Lane, Prompt
from dragonos.lanes.runner import LaneError
from dragonos.store.items import Item
from dragonos.store.store import Store

ASK_OPTIONS = [{"id": "Red", "label": "Red"}, {"id": "Blue", "label": "Blue"}]


def expires_at(seconds: float = 600) -> str:
    stamp = _dt.datetime.fromtimestamp(int(time.time() + seconds) + 1, tz=_dt.timezone.utc)
    return stamp.strftime("%Y-%m-%dT%H:%M:%SZ")


def laptop_raw(qid: str = "lq_1", kind: str = "permission", command: str = "git status --short",
               cwd: str = "C:/r/repo", tool: str = "Bash", tool_input: dict | None = None,
               body: str | None = None) -> dict:
    """What the bridge posts as ``question`` for each kind."""
    opts = {
        "permission": [{"id": "allow", "label": "Allow"}, {"id": "deny", "label": "Deny"}],
        "relay": [{"id": "allow", "label": "Allow"}, {"id": "deny", "label": "Deny"}],
        "continue": [{"id": "done", "label": "That's all for now"}],
        "ask": ASK_OPTIONS,
    }[kind]
    raw = {"id": qid, "source": "laptop", "title": f"repo: {kind}?", "body": body or command,
           "options": opts, "artifact": {"kind": "none", "ref": "", "text": ""}, "item_class": None,
           "voice_approvable": True, "nonce": None, "kind": kind}
    if kind == "permission":
        raw["title"], raw["tool_name"], raw["cwd"] = f"repo: allow {tool}?", tool, cwd
        raw["tool_input"] = tool_input if tool_input is not None else {"command": command}
    if kind == "relay":
        raw["title"], raw["tool_name"], raw["cwd"] = f"repo: allow {tool}?", tool, cwd
    return raw


def laptop_item(qid: str = "lq_1", kind: str = "permission", command: str = "git status --short",
                cwd: str = "C:/r/repo", expires_in: float = 600, **kw) -> Item:
    raw = laptop_raw(qid, kind, command, cwd, **kw)
    session = {"session_id": "s-1", "cwd": cwd, "label": "repo", "host": "LAPTOP"}
    q = build_question(raw, session)
    return item_from_question(q, raw, session, expires_at(expires_in))


def file_laptop(store: Store, qid: str = "lq_1", kind: str = "permission", **kw) -> Item:
    item = laptop_item(qid, kind, **kw)
    store.save(item)
    return store.get(qid)


class FakeLanes:
    def __init__(self) -> None:
        self.by_id: dict[str, Lane] = {}

    def list(self) -> list[Lane]:
        return list(self.by_id.values())

    def get(self, item_id: str) -> Lane | None:
        return self.by_id.get(item_id)


class FakeRunner:
    """The runner surface the engine and the desk use for lane prompts."""

    def __init__(self) -> None:
        self.lanes = FakeLanes()
        self.replies: list[tuple] = []
        self.notes: list[str] = []
        self.started: list[str] = []

    def add(self, item_id: str, cwd: str, prompt: Prompt | None) -> Lane:
        lane = Lane(item_id=item_id, host="laptop", cwd=cwd, state="idle", pending=prompt)
        self.lanes.by_id[item_id] = lane
        return lane

    def reply(self, item_id: str, prompt_id: str, *, answers=None, decision=None, text: str = "") -> dict:
        lane = self.lanes.get(item_id)
        if lane is None or lane.pending is None:
            raise LaneError("no pending prompt")
        if lane.pending.id != prompt_id:
            raise LaneError("prompt id mismatch")
        self.replies.append((item_id, prompt_id, {"answers": answers, "decision": decision, "text": text}))
        lane.pending = None
        lane.state = "running"
        return {"kind": "answer", "prompt_id": prompt_id}

    def is_offline(self, item_id: str) -> bool:
        return False

    def live_ids(self) -> list[str]:
        return []

    def view(self, item_id: str) -> dict:
        lane = self.lanes.get(item_id)
        return {"lane": None if lane is None else {"item_id": lane.item_id,
                                                  "pending": None if lane.pending is None
                                                  else {"id": lane.pending.id}},
                "offline": False, "transcript": [], "budget": None}

    def start(self, item_id: str):
        self.started.append(item_id)
        return self.lanes.get(item_id)

    def notify_owner_action(self, note: str) -> None:
        self.notes.append(note)


def permission_prompt(pid: str = "p1", tool: str = "Bash", tool_input: dict | None = None,
                      exact: bool = True) -> Prompt:
    return Prompt(id=pid, kind="permission", created="2026-10-29T12:00:00Z", tool=tool,
                  input=tool_input if tool_input is not None else {"command": "git status --short"},
                  exact=exact)


def question_prompt(pid: str = "q1", questions: list[dict] | None = None) -> Prompt:
    qs = questions if questions is not None else [
        {"question": "Which colour?", "header": "Colour", "multiSelect": False,
         "options": [{"label": "Red", "description": "warm"}, {"label": "Blue", "description": "cool"}]}]
    return Prompt(id=pid, kind="question", created="2026-10-29T12:00:00Z", questions=qs)
