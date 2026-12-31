"""Free notes said on the TV (moved from an earlier version's dragon/notes.py: the classifier, plus the free-note file).

DragonOS 4b: a remark on a shown card becomes a ledger note on that item (``tv note:`` / ``tv ask:``, the
engine's job); speech with nothing shown goes to ``<store>/notes.md``, one line per utterance:
``- <UTC time> · free · "<words>"`` (`` · ask`` at the end for an ask). Append-only, never read back.

UX-6 (proposal): ``classify`` flags questions to the dragon and short asides ("explain", "no", "what changed
on this one") as ``ask``. It is a first-guess heuristic, so it flags and never drops (flag, don't
exclude"): an ask is kept verbatim wherever a remark goes, marked ``ask``.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path

HEADER = (
    "# DragonOS TV notes\n\n"
    "What the owner said on the TV with no item on screen. Written append-only by `dragonos/voice/notes.py`.\n"
    "One line per remark: UTC time · free · words. A line ending `· ask` was a question to the dragon or an\n"
    "aside, kept verbatim but not feedback.\n\n"
)
NOTES_FILE = "notes.md"

REMARK, ASK = "remark", "ask"
# Said alone: asides, acknowledgements and requests to the dragon itself, never feedback for the item.
ASIDES: frozenset[str] = frozenset({
    "explain", "explain that", "explain this", "explain it", "explain please", "no", "nope", "yes", "yeah", "yep",
    "ok", "okay", "hmm", "huh", "what", "sorry", "pardon", "thanks", "thank you", "go on", "more", "tell me more",
    "and", "and then", "again", "say that again", "repeat that", "repeat", "never mind", "nevermind",
    "forget it", "stop", "wait", "hang on", "hold on", "cancel", "quiet", "be quiet", "shh",
})
# Leading words of a question to the dragon ("what changed on this one", "can you explain the ring").
QUESTION_STARTS: tuple[str, ...] = (
    "what", "whats", "why", "how", "hows", "when", "where", "who", "whos", "which", "is it", "is this", "is that",
    "is there", "are there", "are they", "does", "did", "do you", "do i", "can you", "could you", "would you",
    "will you", "explain", "tell me", "show me", "remind me what", "what's",
)
# ... except these, which are suggestions phrased as questions ("why not make it shorter"): feedback.
SUGGESTION_STARTS: tuple[str, ...] = (
    "why not", "how about", "what if", "what about", "can you make", "could you make", "can you change",
    "could you change", "can we", "could we", "can it", "could it", "would it be better", "shouldnt",
)


def _norm(text: str) -> str:
    text = re.sub(r"[^\w\s']", " ", text.lower()).replace("'", "")
    return re.sub(r"\s+", " ", text).strip()


def classify(text: str) -> str:
    """``ask`` for a question to the dragon or an aside, else ``remark``. A first guess: callers flag, and
    the words are always kept."""
    stripped = text.strip()
    words = _norm(stripped)
    if not words or words in ASIDES:
        return ASK
    if any(words == s or words.startswith(s + " ") for s in SUGGESTION_STARTS):
        return REMARK
    if stripped.endswith("?"):
        return ASK
    if any(words == s or words.startswith(s + " ") for s in QUESTION_STARTS):
        return ASK
    return REMARK


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text).replace("`", "'").strip()


def append_free_note(store_root: Path, text: str, kind: str) -> Path:
    """Append one free note to ``<store_root>/notes.md`` (creating the folder and the header on first use);
    return the path. Raises OSError. ``kind`` ASK marks the line ``ask`` (UX-6)."""
    p = Path(store_root) / NOTES_FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        with p.open("x", encoding="utf-8", newline="\n") as f:
            f.write(HEADER)
    except FileExistsError:
        pass
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with p.open("a", encoding="utf-8", newline="\n") as f:
        mark = " · ask" if kind == ASK else ""
        f.write(f'- {stamp} · free · "{_clean(text)}"{mark}\n')
    return p
