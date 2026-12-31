"""Voice approval gate.

Decides whether a spoken utterance approves a pending question. A wrong
"yes" approves real work, so matching is exact: after normalisation the
utterance must equal the confirmation phrase alone (only when the question
has exactly one option) or the phrase followed by one option's label, where
the label's last word may carry a simple inflection (approve -> approved,
skip -> skipped), because speech-to-text often returns those. The chips on
screen are numbered, so the phrase followed by an option's 1-based number
("ship it 2", "ship it two", "ship it number 2") is the same as its label;
a bare number never approves anything.
Anything else, including the phrase inside a longer sentence, is rejected.

Class check is an allowlist: only a question whose ``item_class``
canonicalises to a slug in ``VOICE_OK`` (and whose ``voice_approvable`` flag
is True) can be approved by voice. Card-only, unknown, missing or
obfuscated classes ("mo<ZWSP>ney", "customer<em-dash>text") never are.
``CARD_ONLY`` is exported for display only.
"""

from __future__ import annotations

import logging
import re
import unicodedata

# VOICE_OK and the class canonicaliser live in dragonos.cards (Plan 5a): the desk's card-only floor and
# the voice gate share one predicate.
from dragonos.cards import VOICE_OK, _canonical_class, _dropped, voice_class_ok  # noqa: F401
from dragonos.voice.protocol import Option, Question

log = logging.getLogger("dragonos.voice.gate")

# Card-only classes, kept for display (e.g. "approve on the card"). The gate
# itself does not consult this set: it approves only classes in VOICE_OK.
CARD_ONLY: frozenset[str] = frozenset({"money", "customer-text", "listing", "pricing", "config"})

_SPACE = re.compile(r"\s+")


def voice_approvable(item_class: str | None) -> bool:
    """True only when ``item_class`` canonicalises to a slug in VOICE_OK.

    Allowlist, so it fails closed: non-strings, empty strings, unknown
    classes and any spelling of a card-only slug are not voice-approvable.
    """
    return voice_class_ok(item_class)


def approvable(q: Question) -> bool:
    """True when ``q`` may be approved by voice.

    File and adapter items need both the flag and an allowlisted class. Store items (Plan 4) trust the flag:
    ``voice.queue.questions_from_items`` already applies the class allowlist to approval and major items.
    """
    return bool(q.voice_approvable) and (q.origin == "store" or voice_approvable(q.item_class))


def normalize(text: str) -> str:
    """Lowercase, strip punctuation, collapse whitespace, strip ends.

    Punctuation is any Unicode category ``P*`` character (so "…", "¡", "«"
    and dashes go too); format characters (category ``Cf``, e.g. zero-width
    space, BOM) are also removed. Removal does not insert a space, so
    "ship-it" becomes "shipit", never "ship it".
    """
    text = "".join(ch for ch in text.lower() if not _dropped(unicodedata.category(ch)))
    return _SPACE.sub(" ", text).strip()


def _norm_label(label: object) -> str:
    return normalize(label) if isinstance(label, str) else ""


_VOWELS = frozenset("aeiou")


def _word_variants(word: str) -> set[str]:
    """Simple English inflections of one label word (explicit, not a stemmer).

    approve -> approved, approves, approving; fix -> fixed, fixes, fixing;
    skip -> skipped, skips, skipping; redraw -> redrawn, redraws, redrawing;
    agree -> agreed, agreeing. Words under three letters get no variants, so
    "No" never matches "nod" and "Go" never matches "god".
    """
    out = {word}
    if len(word) < 3:
        return out
    out.add(word + "s")
    if word.endswith(("s", "x", "z", "ch", "sh")):
        out.add(word + "es")
    cvc = (
        word[-1] not in _VOWELS | {"w", "x", "y"}
        and word[-2] in _VOWELS
        and word[-3] not in _VOWELS
    )
    if word.endswith("e"):
        out.add(word + "d")
        out.add(word + "ing" if word.endswith("ee") else word[:-1] + "ing")
    elif cvc:
        out.add(word + word[-1] + "ed")
        out.add(word + word[-1] + "ing")
    else:
        out.add(word + "ed")
        out.add(word + "ing")
    if word.endswith("w"):
        out.add(word + "n")
    return out


def _label_variants(label: str) -> set[str]:
    """The normalised label plus inflections of its last word."""
    head, _, last = label.rpartition(" ")
    prefix = f"{head} " if head else ""
    return {prefix + v for v in _word_variants(last)}


def is_approval(utterance: str, q: Question, phrase: str) -> Option | None:
    """Return the option ``utterance`` approves, or None."""
    if not approvable(q):
        log.debug("question %s is card-only (class=%r)", q.id, q.item_class)
        return None
    if not isinstance(utterance, str) or not isinstance(phrase, str):
        log.debug("question %s: non-string utterance or phrase", q.id)
        return None
    said = normalize(utterance)
    want = normalize(phrase)
    if not want:
        log.warning("empty confirmation phrase; refusing voice approval")
        return None
    if said == want:
        if len(q.options) == 1:
            return q.options[0]
        log.debug("question %s: phrase alone is ambiguous with %d options", q.id, len(q.options))
        return None
    return _phrase_option(said, want, q)


# Spoken small numbers, as speech-to-text may return them as words.
_NUMBER_WORDS: dict[str, int] = {
    w: i for i, w in enumerate(
        ("one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
         "eleven", "twelve"), start=1)
}
# "item N" is a queue position (nav_command), never a chip number.
_NUMBER = re.compile(r"^(?:(?:number|option) )?(\d{1,2}|[a-z]+)$")


def _number(text: str) -> int | None:
    """``text`` (already normalised) as a 1-based number: "2", "two", "number 2", "option 2"; else None."""
    m = _NUMBER.match(text)
    if not m:
        return None
    tok = m.group(1)
    if tok.isdigit():
        n = int(tok)
    else:
        n = _NUMBER_WORDS.get(tok, 0)
    return n if n >= 1 else None


def _phrase_option(said: str, want: str, q: Question) -> Option | None:
    """The one option whose label (or 1-based chip number) follows the phrase exactly
    ("ship it allow", "ship it 1"), else None.

    If the words match one option by label and a different one by chip number
    (a label "2" on chip 1, "Option 2" or "Two" on another chip), nothing is
    returned: the gate never guesses."""
    if not said.startswith(want + " "):
        return None
    rest = said[len(want) + 1 :]
    matches = [
        o
        for o in q.options
        if (label := _norm_label(o.label)) and rest in _label_variants(label)
    ]
    if len(matches) > 1:
        log.warning("question %s: utterance matches %d option labels", q.id, len(matches))
        return None
    n = _number(rest)
    by_number = q.options[n - 1] if n is not None and n <= len(q.options) else None
    if matches and by_number is not None and by_number is not matches[0]:
        log.warning("question %s: %r is option %s by label but option %s by chip number; refused",
                    q.id, rest, matches[0].id, by_number.id)
        return None
    return matches[0] if matches else by_number


# --- near misses (UX-4 proposal) ----------------------------------------------------------------------
# Speech-to-text often mangles the phrase ("shipped it approve", "chip it 2") or turns a chip number into a
# homophone ("ship it to"). Those used to become a Claude turn and a junk feedback note. ``near_miss`` spots
# them so the server can ask "Did you mean: ship it approve? Say it again." It never approves anything:
# the owner must say the exact words, which the real parsers above then accept.

# Homophones of chip numbers, used ONLY to build the confirm prompt ("ship it to" -> "ship it 2?").
HOMOPHONE_NUMBERS: dict[str, int] = {"won": 1, "to": 2, "too": 2, "tree": 3, "free": 3, "for": 4, "fore": 4,
                                     "ate": 8}
_FILLERS = frozenset({"to", "too"})        # "ship it to approve": a filler before the option words
NEAR_MAX_REST_WORDS = 2                    # phrase + at most this many words that are no chip -> generic prompt


def _edits(a: str, b: str) -> int:
    """Levenshtein distance."""
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _word_close(said: str, want: str) -> bool:
    """One phrase word heard as a near one: an inflection ("shipped"), or one letter off ("chip", "at")."""
    return said == want or said in _word_variants(want) or _edits(said, want) <= 1


def _near_head(words: list[str], want_words: list[str]) -> tuple[int, bool] | None:
    """(number of utterance words the phrase took, exact?) if the utterance starts with the phrase or a near
    spelling of it ("shipped it", "chip it", "shipit"), else None."""
    k = len(want_words)
    if len(words) >= k and words[:k] == want_words:
        return k, True
    if len(words) >= k and all(_word_close(w, p) for w, p in zip(words[:k], want_words)):
        return k, False
    joined = "".join(want_words)
    if words and k > 1 and _edits(words[0], joined) <= 1:
        return 1, False
    return None


def _rest_option(rest_words: list[str], q: Question) -> str | None:
    """The chip the words after the phrase most likely meant, as words to say ("approve" or "2"), or None."""
    if len(rest_words) >= 2 and rest_words[0] in _FILLERS:
        rest_words = rest_words[1:]
    if len(rest_words) >= 2 and rest_words[0] in ("number", "option"):
        rest_words = rest_words[1:]
    rest = " ".join(rest_words)
    if not rest:
        return None
    by_label = [o for o in q.options if (label := _norm_label(o.label)) and rest in _label_variants(label)]
    if len(by_label) == 1:
        return _norm_label(by_label[0].label)
    n = _number(rest) or HOMOPHONE_NUMBERS.get(rest)
    if n is not None and 1 <= n <= len(q.options):
        return str(n)
    close = [o for o in q.options
             if (label := _norm_label(o.label)) and len(label) >= 4 and _edits(rest, label) <= 2]
    if len(close) == 1:
        return _norm_label(close[0].label)
    return None


def near_miss(utterance: object, q: Question | None, phrase: object) -> str | None:
    """If ``utterance`` looks like a mangled approval of ``q``, the exact words to suggest
    ("ship it approve", "ship it 2"); "" when it is the exact phrase plus a word or two that name no chip;
    None when it is not near the phrase or is already exact (the real parsers handle those).

    Fail-closed by construction: this only ever produces a prompt. A near spelling of the phrase counts only
    when the words after it point at one chip; the exact phrase counts with up to NEAR_MAX_REST_WORDS more
    words, so a sentence that starts "ship it, but ..." still goes to the conversation."""
    if q is None or not q.options or not isinstance(utterance, str) or not isinstance(phrase, str):
        return None
    said, want = normalize(utterance), normalize(phrase)
    if not said or not want or said == want or _phrase_option(said, want, q) is not None:
        return None
    words, want_words = said.split(), want.split()
    head = _near_head(words, want_words)
    if head is None:
        return None
    k, exact = head
    rest = words[k:]
    if not rest:
        return None  # "skip it", "chip it": not an approval attempt on its own
    option = _rest_option(rest, q)
    if option is not None:
        return f"{want} {option}"
    if exact and len(rest) <= NEAR_MAX_REST_WORDS:
        return ""
    return None


def _is_voice_ok(q: Question) -> bool:
    return approvable(q)


def _bare_option(said: str, q: Question) -> list[Option]:
    return [o for o in q.options if (label := _norm_label(o.label)) and said in _label_variants(label)]


def card_only_choice(utterance: str, q: Question, phrase: str) -> Option | None:
    """On a question that is NOT voice-approvable, the option the owner tried to approve, or None.

    An attempt is the confirmation phrase followed by one option's label
    ("ship it approve") or one option's label alone ("approved"). It never
    approves anything; the server notes it and points the owner to the card.
    Voice-approvable questions always return None (``is_approval`` handles them).
    """
    if _is_voice_ok(q) or not isinstance(utterance, str) or not isinstance(phrase, str):
        return None
    said, want = normalize(utterance), normalize(phrase)
    if not said:
        return None
    opt = _phrase_option(said, want, q) if want else None
    if opt is not None:
        return opt
    bare = _bare_option(said, q)
    return bare[0] if len(bare) == 1 else None


# Said alone, these move to the next question, like the remote's DOWN key.
NAV_PHRASES: frozenset[str] = frozenset({
    "next", "next item", "next one", "move on", "skip this", "skip this one",
    "later", "not now", "come back to this",
})
# ... and these to the previous one (UP).
PREV_PHRASES: frozenset[str] = frozenset({
    "previous", "previous item", "previous one", "back one", "one back", "go back",
})
ZOOM_PHRASES: frozenset[str] = frozenset({"zoom", "zoom in"})
UNZOOM_PHRASES: frozenset[str] = frozenset({"zoom out", "unzoom"})
SCROLL_DOWN_PHRASES: frozenset[str] = frozenset({"scroll down", "scroll", "scroll down please", "keep scrolling"})
SCROLL_UP_PHRASES: frozenset[str] = frozenset({"scroll up", "scroll up please", "scroll back up"})
BLANK_PHRASES: frozenset[str] = frozenset({
    "blank", "blank the screen", "blank screen", "clear the screen", "clear screen", "screen off",
})
# Plan 5c B12: the raw text behind the card (a ``details`` frame); never a note, never an answer.
DETAILS_PHRASES: frozenset[str] = frozenset({
    "details", "show details", "more details", "show me the details", "show the details",
})
# "item 3", "go to 3", "go to item 3", "show item 3": a queue position. A bare number is not one, and
# neither is "number 3" (that is how the option chips are numbered).
_GOTO = re.compile(r"^(?:go to|show|item)(?: item| number)? (\d{1,2}|[a-z]+)$")

NavCommand = tuple[str, int | None]  # ("next"|"previous"|"zoom"|"unzoom"|"blank"|"scroll_down"|"scroll_up"|
#                                       "details", None) or ("goto", n)


def nav_command(utterance: object, q: Question | None) -> NavCommand | None:
    """The remote-key equivalent the utterance spells out alone, or None.

    Spoken equivalents of the remote: NAV_PHRASES -> ("next", None); PREV_PHRASES
    -> ("previous", None); ZOOM/UNZOOM/BLANK/DETAILS_PHRASES likewise; "item 3" / "go to 3"
    -> ("goto", 3). An utterance that is also one of ``q``'s option labels is not
    a command (the conversation gets it). Anything else, including a bare number
    or the command inside a sentence, is None.
    """
    if not isinstance(utterance, str):
        return None
    said = normalize(utterance)
    if not said or (q is not None and _bare_option(said, q)):
        return None
    for phrases, name in ((NAV_PHRASES, "next"), (PREV_PHRASES, "previous"), (ZOOM_PHRASES, "zoom"),
                          (UNZOOM_PHRASES, "unzoom"), (BLANK_PHRASES, "blank"),
                          (SCROLL_DOWN_PHRASES, "scroll_down"), (SCROLL_UP_PHRASES, "scroll_up"),
                          (DETAILS_PHRASES, "details")):
        if said in phrases:
            return name, None
    m = _GOTO.match(said)
    if m:
        n = _number(m.group(1))
        if n is not None:
            return "goto", n
    return None


# UX-11 (proposal): said alone, these get the spoken command list and the help card (never a note or a turn).
HELP_PHRASES: frozenset[str] = frozenset({
    "help", "help me", "what can i say", "what do i say", "commands", "what are the commands",
    "what can i say here", "what can you do",
})


def is_help(utterance: object) -> bool:
    """True when the utterance alone asks what can be said."""
    return isinstance(utterance, str) and normalize(utterance) in HELP_PHRASES


# UX-8 (proposal): said alone, these take the last TV answer back (within the server's UNDO_S).
UNDO_PHRASES: frozenset[str] = frozenset({
    "undo", "undo that", "undo it", "take that back", "take it back", "i take that back", "not that one",
    "i didnt mean that", "that was wrong",
})


def is_undo(utterance: object) -> bool:
    return isinstance(utterance, str) and normalize(utterance) in UNDO_PHRASES


def is_navigation(utterance: str, q: Question | None) -> bool:
    """True when the utterance alone is a NAV_PHRASES phrase that is not also one of ``q``'s option labels."""
    return nav_command(utterance, q) == ("next", None)


# --- laptop questions (bridge/CONTRACT.md) ------------------------------------------

PERMISSION_KINDS: frozenset[str] = frozenset({"permission", "relay"})
TEXT_KINDS: frozenset[str] = frozenset({"continue", "ask"})
# Saying one of these alone denies a permission prompt. Deny is the safe direction
# (the session just reports the denial), so it needs no confirmation phrase.
DENY_WORDS: frozenset[str] = frozenset({"no", "nope", "deny", "denied", "dont", "do not"})
# Saying one of these alone ends a "what next?" (continue) prompt.
DONE_WORDS: frozenset[str] = frozenset({"done", "thats all", "that is all", "thats all for now",
                                        "that is all for now", "nothing else", "no thats all"})


def laptop_answer(utterance: str, q: Question, phrase: str) -> tuple[str | None, str] | None:
    """Map an owner utterance on a laptop question to ``(option_id, text)``, or None.

    None means "not an answer" (the dragon talks it over instead). Rules:

    * permission / relay: ``allow`` only as the confirmation phrase followed by
      the Allow label ("ship it allow"); ``deny`` by phrase + Deny or a plain
      ``DENY_WORDS`` utterance. Anything else is None, so free text can never
      produce an allow.
    * continue: phrase + the done label, or a plain ``DONE_WORDS`` utterance,
      is ``("done", "")``; any other non-empty utterance is ``(None, text)``.
    * ask: phrase + an option label is that option; anything else is
      ``(None, text)``.
    """
    if q.source != "laptop" or not isinstance(utterance, str) or not isinstance(phrase, str):
        return None
    said, want = normalize(utterance), normalize(phrase)
    if not said:
        return None
    opt = _phrase_option(said, want, q) if want else None
    if q.kind in PERMISSION_KINDS:
        if opt is not None and opt.id in ("allow", "deny"):
            return opt.id, ""
        if said in DENY_WORDS and any(o.id == "deny" for o in q.options):
            return "deny", ""
        return None
    if q.kind in TEXT_KINDS:
        if opt is not None:
            return opt.id, ""
        if q.kind == "continue" and said in DONE_WORDS and any(o.id == "done" for o in q.options):
            return "done", ""
        return None if not utterance.strip() else (None, utterance.strip())
    return None


# --- DragonOS 4b: the TV layout, spoken -----------------------------------------------------------

# Said alone, these switch the TV between the quiet card view and the regular (embedded desk) view.
MODE_PHRASES: dict[str, str] = {"regular mode": "regular", "regular view": "regular", "quiet mode": "quiet",
                                "quiet view": "quiet"}


def layout_command(utterance: object) -> str | None:
    """The layout ("regular" or "quiet") the utterance names alone, or None."""
    if not isinstance(utterance, str):
        return None
    return MODE_PHRASES.get(normalize(utterance))
