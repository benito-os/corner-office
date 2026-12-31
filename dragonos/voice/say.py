"""What the TV says and shows: spoken lines, timings, banner words (moved from an earlier version's dragon/server.py).

Every line keeps Dragon's exact text. Relay, launch, adapter and laptop-only lines stay behind; the three
laptop lines ``arrival_notice`` / ``arrival_line`` still name (``SAY_NEW_LAPTOP``, ``SAY_NEW_KEYBOARD``,
``KEYBOARD_DETAIL``) come along so those two stay verbatim. Added in 4b: ``SAY_NOTED`` (free speech on a
card or with nothing shown is saved as a note). Added in 4c: the laptop answer lines (Dragon's text) and
``SAY_LAPTOP_HOW`` / ``SAY_LAPTOP_KEYBOARD``; a lane prompt (source laptop, label LANE) gets
``LANE · <kind detail>`` banners through ``source_label``. 4c Task 6 brings the task lines (new task from
the TV) and ``SAY_BUDGET``, and the help card's "new task" line.
"""
from __future__ import annotations

from dragonos.voice.gate import PERMISSION_KINDS, approvable
from dragonos.voice.protocol import Question

MAX_UTTERANCE_CHARS = 2000
MAX_NOTE_CHARS = 2000
MAX_REMARKS = 20                   # notes kept per item for its answer line
BUSY_SAY_S = 5.0
ARRIVAL_CUE_S = 20.0  # at most one spoken arrival line per connection in this window (banners every time)
NOTICE_TITLE_CHARS = 60

SAY_NEW_LAPTOP = "New from the laptop: {detail}."
# UX-12: a deny-only prompt (risky tool) cannot be allowed here; say so instead of "needs permission".
SAY_NEW_KEYBOARD = "New from the laptop: it needs the keyboard, so I'll hold it."
KEYBOARD_DETAIL = "needs the keyboard"
SAY_NEW_ITEM = "New item: {title}."
SAY_NO_ITEM = "There's no item {n}."
# Banner labels per source (the client's queue strip uses the same words).
SOURCE_LABEL = {"laptop": "LAPTOP", "routine": "OPS", "conversation": "TV"}
KIND_DETAIL = {"permission": "needs permission", "relay": "needs permission", "ask": "has a question",
               "continue": "asks what next"}

# UX-4: a mangled phrase ("shipped it approve", "ship it to") gets a prompt, never a turn or a note.
SAY_DID_YOU_MEAN = "Did you mean: {words}? Say it again."
SAY_PHRASE_AND_CHIP = "Say {phrase} and a chip's number, for example: {phrase} 1."
# UX-8: undo the last TV answer within UNDO_S (routine and adapter items; laptop answers have already gone back).
UNDO_S = 20.0
SAY_UNDONE = "Undone. {title} is back."
SAY_UNDO_LATE = "Too late to undo that one; it went in as {label}."
SAY_NOTHING_TO_UNDO = "There's nothing to undo."
SAY_UNDO_CANT = "I can't take that one back; it has already been passed on."
# UX-10: a spoken recap when the owner session opens with items waiting (at most once per RECAP_S).
SAY_RECAP_ONE = "One waiting: {title}."
SAY_RECAP = "{n} waiting. First: {title}."
RECAP_S = 60.0
SAY_DONE = "Done."
SAY_ALREADY_ANSWERED = "That one has already been answered."  # store: the desk says it no longer needs the owner
SAY_SORRY = "Sorry, that didn't work."
SAY_MISSED = "Sorry, I didn't catch that."
SAY_BUSY = "Still thinking."
SAY_GONE = "That one has already been answered."  # only when it really left the queue
# UX-3: the screen moved between the owner speaking and the server acting (or the client did not say what
# it showed): nothing was answered, and the owner can simply say it again.
SAY_CHANGED = "The screen changed while you were talking. Have a look and say it again."
SAY_CARD_KEPT = "I can't approve this one by voice; it needs the card. I've noted your choice: {option}. It's set aside."
SAY_CARD_UNSAVED = "I can't approve this one by voice, and I couldn't save a note of it, so it stays in the queue."
SAY_ALL_DONE = "That's everything for now."
# The phrase comes from cfg.phrase (the chips show the same one, config{phrase}).
SAY_HELP = "Say {phrase} and a number to approve. Next, previous or item three to move. Ask me anything else."
HELP_LINES = (
    "“{phrase} 2” — choose option 2",
    "“next” · “previous” · “item 3” — move through the queue",
    "“zoom in” · “zoom out” · “scroll down” · “scroll up”",
    "“details” — the full text behind this card",
    "“later” — put it away for now",
    "“blank” — screen off",
    "“new task …” — draft a task and start a lane",
    "anything else — ask me about what’s on screen",
)
# UX-11: OK on a focused chip says the words to say (approval stays spoken, ledger: "ship it <option>").
SAY_CHOOSE = "To choose that, say: {words}."
SAY_CHOOSE_CARD = "This one can't be approved by voice. Say {label} and I'll note that you'd choose it."
SAY_NO_DETAILS = "Nothing on screen to show details for."
SAY_TOO_LONG = "That was too long — try a shorter sentence."
SAY_AGAIN = "Say that again."
WAKE_CUE_S = 30.0  # at most one spoken wake line per connection in this window
BADGE_TITLE_CHARS = 60
SAY_UNREAD = "Read to the end first — it's still scrolling."
SCROLL_ALIVE_MIN_S = 5.0     # control{scrolling} counts at most this often per connection
SCROLL_ALIVE_MAX = 30        # ... and at most this many times per shown card
CARD_NOTE = "owner would choose {option} (needs card)"
# 4b: free speech on a card (a ledger note) or with nothing shown (<store>/notes.md).
SAY_NOTED = "Noted."
# 4c: laptop items and lane prompts (Dragon's exact text; the last two are new).
SAY_WITHDRAWN = "The laptop took that one back."
SAY_SENT = "Sent."
SAY_DENIED = "Denied."
SAY_TOO_SOON = "Take a moment to read it, then say it again."
SAY_UNDO_LAPTOP = "That went to the laptop — I can't take it back."
NOTICE_PUT_AWAY = "LAPTOP · put away · still open at the keyboard"
SAY_LAPTOP_HOW = "Say {phrase} allow, or no."
SAY_LAPTOP_KEYBOARD = "Allowing that needs the keyboard. Say deny to refuse it, or later."
# 4c Task 6: new task from the TV (Dragon's exact text; SAY_BUDGET is new).
SAY_STARTED = "Started in {project}. Its questions will show up here."
SAY_START_FAILED = "Sorry, the task didn't start."
SAY_WHICH_PROJECT = "Which project? {names}."
SAY_NO_BRIEF = "There's no brief yet. Tell me what the task is."
SAY_NO_PROJECTS = "No projects are set up for new tasks."
SAY_CANCELLED = "Cancelled."
SAY_BRIEF_UPDATED = "Here's the brief."
SAY_BUDGET = "Can't start it: {reason}."


# Plan 5c B13: the hint line under the chips, server-owned; ``{phrase}`` is cfg.phrase (P3: formatted at
# frame time by ``hint_for``, never stored on the Question).
HINTS = {
    "approvable": 'say "{phrase}" and the number · "later" puts it away · "help"',
    "card_only": 'needs your card · "later" puts it away',
    "deny_only": 'say "deny" · allow needs the keyboard',
    "allow": 'say "{phrase} {n}" to allow · "deny"',   # {n}: the allow chip's number (R27)
    "continue": 'say "done", or say what next',
    "free_text": 'say your answer · "later" · "help"',
}


def hint_for(q: Question, phrase: str) -> str:
    """The hint line for ``q``: laptop (and lane) permission cards first, then laptop continue/ask, then
    store cards by whether voice may approve them."""
    laptop = q.source == "laptop"
    if laptop and q.kind in PERMISSION_KINDS:
        key = "allow" if q.voice_approvable else "deny_only"
    elif laptop and q.kind == "continue":
        key = "continue"
    elif laptop and q.kind == "ask":
        key = "free_text"
    elif not approvable(q):
        key = "card_only"
    elif q.options:
        key = "approvable"
    else:
        key = "free_text"
    n = next((i for i, o in enumerate(q.options, 1) if o.id == "allow"), 1)
    return HINTS[key].format(phrase=phrase, n=n)


def recap_line(n: int, title: str) -> str:
    """The open-session recap; no added period when the title already ends in . ? or ! (card questions do)."""
    title = title.rstrip()
    text = SAY_RECAP_ONE.format(title=title) if n == 1 else SAY_RECAP.format(n=n, title=title)
    return text[:-1] if title[-1:] in (".", "?", "!") else text


def short(text: str, n: int = NOTICE_TITLE_CHARS) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def source_label(q: Question) -> str:
    """The strip/banner word for ``q``'s source; a set label wins."""
    if q.label:
        return q.label
    return SOURCE_LABEL.get(q.source, q.source.upper())


def deny_only(q: Question) -> bool:
    """A laptop permission prompt that only the keyboard can allow (bridge_api: risky tool)."""
    return q.source == "laptop" and q.kind in PERMISSION_KINDS and not q.voice_approvable


def arrival_notice(q: Question) -> str:
    """Banner text for a question that arrived while something else is on screen."""
    if deny_only(q):
        return f"{source_label(q)} · {KEYBOARD_DETAIL}"
    label = source_label(q)
    title = q.title[len(label) + 3:] if q.title.startswith(f"{label} · ") else q.title  # no "OPS · OPS"
    detail = KIND_DETAIL.get(q.kind or "", "has a question") if q.source == "laptop" else short(title)
    return f"{label} · {detail}"


def arrival_line(q: Question) -> str:
    """The one short spoken line for the same arrival."""
    if deny_only(q):
        return SAY_NEW_KEYBOARD
    if q.source == "laptop":
        return SAY_NEW_LAPTOP.format(detail=KIND_DETAIL.get(q.kind or "", "has a question"))
    title = short(q.title).rstrip(".")
    if title.endswith(("?", "!")):   # R12c: "New item: Call it daily?", not "...?."
        return SAY_NEW_ITEM.removesuffix(".").format(title=title)
    return SAY_NEW_ITEM.format(title=title)
