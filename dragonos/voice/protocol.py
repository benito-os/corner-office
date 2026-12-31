"""Wire protocol between the TV client and the dragon server.

DragonOS 4b (moved from an earlier version's dragon/protocol.py): ``hello{device, mode[, token]}`` (mode tv|phone|desk),
``choose{item_id, option_id}``; ``control.action`` adds ``regular``/``quiet`` (the TV layout keys);
server -> client adds ``change{kind, key, state}`` (a store event, desk/events.py) and ``layout{name}``
(``quiet`` or ``regular``).

Every frame is one JSON object with a ``type`` key. ``REQUIRED`` lists, per
type, the fields that must be present; ``encode`` and ``decode`` both
validate against it and raise ``ProtocolError`` on an unknown type or a
missing field.

Client -> server: hello, utterance, audio, choose, control, seen_end.
Server -> client: question, say, screen, wipe, error, queue, notice, view, scroll, config, help.

Additive (UX-11 proposal): ``help{lines: [str]}`` asks the client to show the help card (what can be said)
over the current screen until the next key, question or wipe; old clients ignore it.

``config{phrase}`` follows a successful hello: the confirmation phrase the chips show (cfg.phrase).
``question.options[].locked`` (bool) says whether that option needs the card read to the end
(server.option_locked); ``screen`` may carry ``live`` (bool): after the frame the client's owner-session
flag is that value (pending after an empty-queue star, clear after an answer or ``later``).

Additive (read to the end): ``question`` frames carry ``show_seq`` (int) and ``digest`` (the
server's content digest, the client's key for cards already read); the client answers
``seen_end{shown_id, show_seq}`` once the bottom of that card has been on screen (at once if it fits).
``scroll{dir: "up"|"down"}`` asks the client to scroll the card (spoken "scroll down"/"scroll up").
``control{scrolling}`` (client, at most every 10 s while auto-scroll moves) keeps the idle clock alive.

``audio.pcm16_b64`` is base64-encoded PCM16; ``say.wav_b64`` may be "".

``control.action``: ``star`` opens a session; ``blank`` wipes and blacks the
screen; ``next``/``later`` and ``previous`` move through the queue; ``goto``
with a 1-based ``index`` shows that queue position; ``wiped`` tells the server
the client wiped its own screen (idle); ``zoom`` is a display-only note.

Additive server -> client frames (old clients ignore unknown types):
``queue{items:[{id, source, title[, kind]}], current}`` is the pending queue in
order with the id this client shows (or null), sent on every change;
``notice{text}`` is a thin top-of-screen banner ("LAPTOP · needs permission");
``view{zoom}`` asks the client to zoom the artifact in (true) or out (false).
``screen{clear, live}`` (additive state): the queue is empty after an answer or ``later``; the client
drops the payload (keeping the spoken caption), dims the dragon, shows "Nothing waiting. HH:MM" in local
time and goes black on its own after 60 s. ``live`` (bool) says whether the owner session is still open
(true after an answer, false after ``later``); the client keeps its session flag to match. ``queue.items[].label`` is the strip's source word
("DEMO", "OPS", "LAPTOP", "TV"); a client without it falls back to its own source map.

Optional fields (additive; receivers ignore unknown fields): ``utterance`` and
``audio`` may carry ``shown_id`` (string or null), the question id the TV was
displaying when the owner spoke. The server answers or approves only that
question, and only if its screen has not changed since the frame arrived; a
frame without it can still talk, never approve. ``question.kind`` is set on
laptop questions (bridge/CONTRACT.md).
Plan 5c (the card on the wire): ``question`` gains ``why`` (string) and ``meta`` (``{project, kind,
source_label, age, series}`` or null) and ``hint`` (the server's hint line, set at frame time); options may
carry ``recommended: true``. The frame-level ``label`` is gone (``meta`` replaces it); ``queue.items`` keep
``label`` and ``title`` (the card question). ``details`` never rides the question frame.
Hearth v0.11.0 B3 (ledger R4): ``held{label, title, ms}`` tells the answering TV its answer is held for undo
(``title`` at most 40 chars, ``ms`` the window left); ``held{label: null}`` goes to every TV when the hold ends
(undone, committed or flushed). ``control{undo}`` runs the spoken "undo" (same words, same "too late").
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any, Literal

log = logging.getLogger("dragonos.voice.protocol")


class ProtocolError(ValueError):
    """A frame that does not match the wire protocol."""


REQUIRED: dict[str, tuple[str, ...]] = {
    # client -> server
    "hello": ("device", "mode"),  # token optional: a cookie session needs none
    "utterance": ("text",),
    "audio": ("pcm16_b64", "rate"),
    "choose": ("item_id", "option_id"),
    "control": ("action",),
    "seen_end": ("shown_id", "show_seq"),
    # server -> client
    "question": ("question",),
    "say": ("text", "wav_b64"),
    "screen": ("state",),
    "wipe": (),
    "error": ("reason",),
    "queue": ("items", "current"),
    "notice": ("text",),
    "view": ("zoom",),
    "scroll": ("dir",),
    "config": ("phrase",),
    "help": ("lines",),
    "change": ("kind", "key"),
    "layout": ("name",),
    "details": ("text",),   # Plan 5c B12: the raw text behind the shown card, on "details" only
    "held": ("label",),     # Hearth B3: the undo strip (label null: the hold ended)
}

# Fields whose value must come from a closed set.
ALLOWED: dict[tuple[str, str], frozenset[str]] = {
    ("control", "action"): frozenset({"blank", "later", "zoom", "star", "previous", "next", "goto", "wiped",
                                     "scrolling", "regular", "quiet", "details", "undo"}),
    ("screen", "state"): frozenset({"black", "pending", "talking", "thinking", "mark", "clear"}),
    ("scroll", "dir"): frozenset({"up", "down"}),
    ("layout", "name"): frozenset({"quiet", "regular"}),
    ("hello", "mode"): frozenset({"tv", "phone", "desk"}),
}

# Fields that must be a JSON boolean.
BOOLEAN: frozenset[tuple[str, str]] = frozenset({("view", "zoom")})

SOURCES = frozenset({"laptop", "routine", "conversation"})
ARTIFACT_KINDS = frozenset({"none", "image", "code", "diff"})


@dataclass(frozen=True)
class Option:
    id: str
    label: str
    # Plan 5c B9: on the wire only when true.
    recommended: bool = False


@dataclass(frozen=True)
class Artifact:
    kind: Literal["none", "image", "code", "diff"]
    ref: str = ""
    text: str = ""


@dataclass(frozen=True)
class Question:
    id: str
    source: Literal["laptop", "routine", "conversation"]
    title: str
    body: str
    options: list[Option]
    artifact: Artifact
    item_class: str | None
    voice_approvable: bool
    nonce: str | None = None
    # Laptop questions only (bridge/CONTRACT.md §3.2): permission | continue | ask | relay.
    # Sent on the wire only when set; the TV client ignores unknown fields.
    kind: str | None = None
    # Plan 4: "store" for items polled from the DragonOS desk; server-side only, never on the wire.
    origin: str | None = None
    # Plan 4: the strip/banner word (the store item's KIND); the queue strip carries it (``queue.items[].label``).
    label: str | None = None
    # Plan 5c: the card's why (also on the wire), its details (server-side only, P2: sent only in a
    # ``details`` frame) and the header meta ``{project, kind, source_label, age, series}``.
    why: str = ""
    details: str = ""
    meta: dict | None = None


def _validate(msg: Any) -> dict:
    if not isinstance(msg, dict):
        raise ProtocolError(f"frame must be a JSON object, got {type(msg).__name__}")
    mtype = msg.get("type")
    if mtype not in REQUIRED:
        raise ProtocolError(f"unknown message type: {mtype!r}")
    missing = [f for f in REQUIRED[mtype] if f not in msg]
    if missing:
        raise ProtocolError(f"{mtype}: missing field(s) {', '.join(missing)}")
    for (atype, field), allowed in ALLOWED.items():
        if atype == mtype and not (isinstance(msg[field], str) and msg[field] in allowed):
            raise ProtocolError(f"{mtype}.{field}: invalid value {msg[field]!r}")
    for atype, field in BOOLEAN:
        if atype == mtype and not isinstance(msg[field], bool):
            raise ProtocolError(f"{mtype}.{field}: must be a JSON boolean, got {msg[field]!r}")
    return msg


def encode(msg: dict) -> str:
    """Validate ``msg`` and serialise it to a JSON text frame."""
    return json.dumps(_validate(msg), separators=(",", ":"))


def decode(raw: str) -> dict:
    """Parse a JSON text frame and validate it."""
    try:
        msg = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise ProtocolError(f"frame is not valid JSON: {exc}") from exc
    try:
        return _validate(msg)
    except ProtocolError as exc:
        log.debug("rejected frame: %s", exc)
        raise


def question_to_wire(q: Question) -> dict:
    return {
        "id": q.id,
        "source": q.source,
        "title": q.title,
        "body": q.body,
        "options": [{"id": o.id, "label": o.label, **({"recommended": True} if o.recommended else {})}
                    for o in q.options],
        "artifact": {"kind": q.artifact.kind, "ref": q.artifact.ref, "text": q.artifact.text},
        "item_class": q.item_class,
        "voice_approvable": q.voice_approvable,
        "nonce": q.nonce,
        **({"kind": q.kind} if q.kind is not None else {}),
        "why": q.why,
        "meta": dict(q.meta) if q.meta is not None else None,
    }


def queue_item_to_wire(q: Question) -> dict:
    """One ``queue.items`` entry: enough for the strip and the banner, never the body or artifact."""
    return {"id": q.id, "source": q.source, "title": q.title, **({"kind": q.kind} if q.kind is not None else {})}


def _kind(kind: Any) -> str | None:
    if kind is not None and not isinstance(kind, str):
        raise ProtocolError(f"question.kind: must be a string or null, got {kind!r}")
    return kind


def _why(why: Any) -> str:
    if not isinstance(why, str):
        raise ProtocolError(f"question.why: must be a string, got {why!r}")
    return why


def _meta(meta: Any) -> dict | None:
    if meta is not None and not isinstance(meta, dict):
        raise ProtocolError(f"question.meta: must be an object or null, got {meta!r}")
    return meta


def question_from_wire(d: dict) -> Question:
    try:
        source = d["source"]
        if source not in SOURCES:
            raise ProtocolError(f"question.source: invalid value {source!r}")
        art = d["artifact"]
        kind = art["kind"]
        if kind not in ARTIFACT_KINDS:
            raise ProtocolError(f"question.artifact.kind: invalid value {kind!r}")
        voice_approvable = d["voice_approvable"]
        if not isinstance(voice_approvable, bool):
            raise ProtocolError(
                f"question.voice_approvable: must be a JSON boolean, got {voice_approvable!r}"
            )
        return Question(
            id=d["id"],
            source=source,
            title=d["title"],
            body=d["body"],
            options=[Option(id=o["id"], label=o["label"], recommended=o.get("recommended") is True)
                     for o in d["options"]],
            artifact=Artifact(kind=kind, ref=art.get("ref", ""), text=art.get("text", "")),
            item_class=d["item_class"],
            voice_approvable=voice_approvable,
            nonce=d.get("nonce"),
            kind=_kind(d.get("kind")),
            why=_why(d.get("why", "")),
            meta=_meta(d.get("meta")),
        )
    except (KeyError, TypeError) as exc:
        raise ProtocolError(f"malformed question: {exc!r}") from exc
