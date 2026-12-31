"""The card class of a session (or lane) prompt, and its confirm text (v0.13.0 spec G7: "a card from a session
is a card like any other: card-only classes still need the confirm sheet and digest").

A prompt's class is ``decision_queue.card_class`` over its tool name, its input and its questions, with the
host's surface (``cfg.surface``); a classed prompt whose class is not on the voice list is card-only
(``cards.card_only_fields``, as an item). The confirm digest is ``cards.payload_digest`` of
``session_confirm_text``: it binds the card (its id), the class, the call and the option. Pure functions; the
desk's reply route, Dragon's ``answer_card`` (Task 10) and the page (Task 18) share them.
"""
from __future__ import annotations

import json
from dataclasses import asdict

from dragonos.adapters.decision_queue import card_class
from dragonos.cards import PAYLOAD_MAX, card_only_fields, trim
from dragonos.config import DEFAULT_SURFACE, Surface
from dragonos.lanes.records import Prompt


def _input_text(prompt: Prompt) -> str:
    return json.dumps(prompt.input or {}, ensure_ascii=False, sort_keys=True, default=str)


def _questions_text(prompt: Prompt) -> str:
    return " / ".join(str(q.get("question", "")) for q in prompt.questions or [] if isinstance(q, dict))


def session_card_class(prompt: Prompt, surface: Surface = DEFAULT_SURFACE) -> str | None:
    """The prompt's card class (the first of ``surface.card_classes`` whose words it names), or None."""
    return card_class(prompt.tool or "", _input_text(prompt), _questions_text(prompt), surface=surface)


def session_card_only(prompt: Prompt, surface: Surface = DEFAULT_SURFACE) -> bool:
    """True when the prompt may be answered only through the confirm step (its class is not voice-ok)."""
    klass = session_card_class(prompt, surface)
    return card_only_fields("ask", klass, False)


def option_key(answers: dict | None, decision: str | None) -> str:
    """The answer the digest binds: a permission's decision, else the question answers as sorted JSON."""
    if decision is not None:
        return decision
    return json.dumps(answers or {}, ensure_ascii=False, sort_keys=True)


def session_payload(prompt: Prompt, option: str) -> str:
    """``<option>: <tool> <input>`` (a question: ``<option>: <questions>``), at most PAYLOAD_MAX characters."""
    action = (f"{prompt.tool} {_input_text(prompt)}" if prompt.kind == "permission"
              else _questions_text(prompt))
    return trim(f"{option}: {action}", PAYLOAD_MAX)[0]


def session_confirm_text(prompt: Prompt, option: str, surface: Surface = DEFAULT_SURFACE) -> str:
    """What the confirm digest covers, one per line: the card (kind and id), its class, the payload."""
    klass = session_card_class(prompt, surface) or ""
    return "\n".join([f"session {prompt.kind} card {prompt.id}", f"class: {klass}",
                      session_payload(prompt, option)])


def card_json(prompt: Prompt, surface: Surface = DEFAULT_SURFACE) -> dict:
    """The prompt as a card row carries it: its fields plus ``card_class`` and ``card_only``."""
    return {**asdict(prompt), "card_class": session_card_class(prompt, surface),
            "card_only": session_card_only(prompt, surface)}
