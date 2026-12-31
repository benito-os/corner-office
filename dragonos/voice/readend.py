"""Read to the end: which options need the card read to its bottom, the card's content digest and the
``question`` frame (moved from an earlier version's dragon/server.py).

The client answers ``seen_end{shown_id, show_seq}`` once the bottom of a card has been on screen; until then
every option outside ``NEVER_LOCKED`` is refused with ``SAY_UNREAD``.
"""
from __future__ import annotations

import hashlib
import json

from dragonos.voice.gate import TEXT_KINDS
from dragonos.voice.protocol import Question, question_to_wire
from dragonos.voice.say import hint_for

# Server-defined verdicts that never need seen_end (safe direction or "not yet"). Every other option id,
# including ones a future adapter adds, is locked until the card was read to the end (default locked). On
# laptop ask/continue cards the poster picks the ids, so there every option is locked (classified by kind).
NEVER_LOCKED = frozenset({"deny", "skip", "hold", "cancel"})


def option_locked(q: Question, option_id: str | None) -> bool:
    """The one place that decides whether an option needs the card read to the end. Free text (None) is a
    message, never locked; on laptop ask/continue cards the poster chose the ids, so every option is locked;
    elsewhere everything but NEVER_LOCKED is. The client gets this as ``options[].locked``."""
    if option_id is None:
        return False
    if q.source == "laptop" and q.kind in TEXT_KINDS:
        return True
    return option_id not in NEVER_LOCKED


def question_frame(q: Question, show_seq: int, digest: str | None, *, phrase: str = "ship it") -> dict:
    """The ``question`` frame: the wire question with per-option ``locked`` flags and the server's
    ``hint`` (P3). No frame-level ``label`` (Plan 5c B7: ``question.meta`` replaces it); origin and details
    stay server-side."""
    wire = question_to_wire(q)
    for o in wire["options"]:
        o["locked"] = option_locked(q, o["id"])
    wire["hint"] = hint_for(q, phrase)
    return {"type": "question", "question": wire, "show_seq": show_seq, "digest": digest}


def content_digest(q: Question, extra: str = "") -> str:
    """Everything a card's face shows that an approval is about: changes when the text the owner read
    changes. Plan 5c B5: question (title) + why + body + option labels + the face artifact; ``meta`` (the
    age ticks) and ``details`` (never on the face, A1) are left out. ``extra`` carries what the wire does
    not (an image file's mtime and size)."""
    blob = json.dumps([q.title, q.body, q.artifact.kind, q.artifact.ref, q.artifact.text,
                       [(o.id, o.label) for o in q.options], extra, q.why], ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()
