"""What a gate decider returns, and the gate's fixed copy (plan Global Constraints)."""
from __future__ import annotations

from dataclasses import dataclass

# "gh-create" is denied in every mode without a card (D1); every other rule cards in auto/ask, denies in bypass.
RULES = frozenset({"gh", "gh-create", "git-config", "git-runner", "git-path", "git-push", "git-remote"})

PENDING_TEXT = "card pending: answer it on the phone, then run the command again"
NO_GATE_TEXT = "no gate: run this from the session's shell"
UNREACHABLE_TEXT = "gate unreachable; retry in a minute"


@dataclass(frozen=True)
class Effect:
    """A listed effect: ``rule`` (one of ``RULES``) and ``text``, the line the card shows (no rule-word prefix)."""
    rule: str
    text: str

    def __post_init__(self) -> None:
        if self.rule not in RULES:
            raise ValueError(f"unknown gate rule: {self.rule!r}")
