"""A copy of the mail routine's scripts/check_queue.py, for the DragonOS mail import (Hubs build Phase 7b). The rules are
the source's, unchanged; only the command-line ``main`` is left out and ``BAD_CHAR_RE`` is written with
escapes instead of the raw invisible characters (the same set). Copy it again when the source changes.

Source docstring follows.

Check gmail/decision-queue.md against its format. Stdlib only, no network.

Usage: python3 scripts/check_queue.py <decision-queue.md> [--rules gmail/rules.md] [--today YYYY-MM-DD]

With --rules, every Open line must match a G-n and nonce in rules.md OPEN QUESTIONS (a forged line
fails). An open G-n in rules.md with no Open line is a warning (the routine adds it), unless the
question is past its by: date (asked + question-expiry-days + 1 <= today, UTC): those are counted
as expired and ignored. rules.md is only read, never edited.
Exit 0 ok (warnings on stderr), 1 errors (one per line on stderr), 2 usage.
The 140-character item cap is PROPOSED.
"""
import re
from datetime import date, datetime, timedelta, timezone

ITEM_CAP = 140  # proposed
SEP = " · "
DATE = r"\d{4}-\d{2}-\d{2}"
ACTION = r"archive|keep|always archive \S+|remind [1-9]\d{0,2}d"
OPEN_FIELDS = [
    ("id", re.compile(r"G-[1-9]\d*")),
    ("item", None),
    ("class", re.compile(r"class: other")),
    ("proposed", re.compile(rf"proposed: (?:{ACTION})")),
    ("by", re.compile(rf"by: ({DATE})")),
    ("if silent", re.compile(r"if silent: (?:archive|keep)")),
    ("nonce", re.compile(r"nonce: ([A-Z0-9]{4})")),
    ("thread", re.compile(r"thread: https://mail\.google\.com/mail/u/0/#all/[0-9a-f]{12,20}")),
    ("filed", re.compile(rf"filed: ({DATE}) by gmail-nightly")),
    ("context", re.compile(rf"context: logs/gmail/({DATE})\.md")),
]
RESOLVED_FIELDS = OPEN_FIELDS + [
    ("resolved", re.compile(rf"resolved: ({DATE})")),
    ("answer", re.compile(rf"answer: (?:{ACTION}|reply)")),
    ("via", re.compile(r"via: (?:email|expiry|owner-archive|reply)")),
]
FIELD_LIKE = re.compile(
    r"(?i)\b(if silent|done when|class|proposed|by|nonce|thread|filed|context|resolved|answer|via|"
    r"approval|rollback|msgid|status)\s*:"
)
BAD_CHAR_RE = re.compile("[\x00-\x1f\x7f-\x9f\u061c\u200b-\u200f\u2028-\u202e\u2060-\u2069\ufeff]")
RULES_Q_RE = re.compile(rf"- (G-\d+) ([A-Z0-9]{{4}}) asked ({DATE}) - ")
EXPIRY_DAYS_RE = re.compile(r"^question-expiry-days:\s*(\d+)", re.M)
REMIND_ANSWER = re.compile(r"answer: remind \d+d")


def _valid_date(s):
    try:
        date.fromisoformat(s)
        return True
    except ValueError:
        return False


def check_item_text(text):
    """Errors for the free-text item field (it comes from untrusted mail)."""
    errs = []
    if not text.strip():
        errs.append("item text is empty")
    if len(text) > ITEM_CAP:
        errs.append(f"item text is {len(text)} characters, cap is {ITEM_CAP}")
    if "·" in text:
        errs.append("item text contains the field separator ·")
    if BAD_CHAR_RE.search(text):
        errs.append("item text contains a newline, control, bidi or zero-width character")
    m = FIELD_LIKE.search(text)
    if m:
        errs.append(f"item text contains a field-like substring {m.group(0)!r}")
    return errs


def check_line(line, resolved):
    """Return (errors, parsed dict) for one item line."""
    spec = RESOLVED_FIELDS if resolved else OPEN_FIELDS
    parts = line.split(SEP)
    if len(parts) != len(spec):
        return [f"has {len(parts)} fields, expected {len(spec)} (a · in the item text or a missing field)"], None
    errs, out = [], {}
    for (name, rx), value in zip(spec, parts):
        if rx is None:
            errs += check_item_text(value)
            out[name] = value
            continue
        m = rx.fullmatch(value)
        if not m:
            errs.append(f"field {name!r} is malformed: {value[:60]!r}")
            continue
        out[name] = m.group(1) if m.groups() else value
    for name in ("by", "filed", "context", "resolved"):
        if name in out and not _valid_date(out[name]):
            errs.append(f"field {name!r} is not a real date")
    if "filed" in out and "context" in out and out["filed"] < out["context"]:
        errs.append("filed date is before the context log date")
    return errs, out


def open_questions(rules_text):
    """G-n -> (nonce, asked date) from rules.md OPEN QUESTIONS (the last section of that file)."""
    idx = rules_text.find("\n## OPEN QUESTIONS")
    if idx < 0:
        return None
    found = {}
    for line in rules_text[idx:].splitlines():
        m = RULES_Q_RE.match(line)
        if m:
            found[m.group(1)] = (m.group(2), m.group(3))
    return found


def by_date(asked, expiry_days):
    """The by: date: asked + question-expiry-days + 1, the first night the question is older than N days."""
    return (date.fromisoformat(asked) + timedelta(days=expiry_days + 1)).isoformat()


def check(text, rules_text=None, today=None, warnings=None):
    """Return errors. Warnings (missing Open lines) go to the ``warnings`` list when given."""
    errs = []
    warnings = [] if warnings is None else warnings
    lines = text.split("\n")
    if text and not text.endswith("\n"):
        errs.append("file must end with a newline")
    try:
        start = lines.index("## Open")
    except ValueError:
        return ["missing the '## Open' heading"]
    section = "open"
    by_id = {}
    open_ids = {}
    saw_resolved = False
    for n, line in enumerate(lines[start + 1:], start=start + 2):
        if line == "":
            continue
        if line == "## Resolved" and not saw_resolved:
            section, saw_resolved = "resolved", True
            continue
        if not line.startswith("G-"):
            errs.append(f"line {n}: only item lines may follow the header (no comments, headings or "
                        f"continuation lines): {line[:60]!r}")
            continue
        line_errs, parsed = check_line(line, section == "resolved")
        errs += [f"line {n}: {e}" for e in line_errs]
        if parsed and "id" in parsed:
            gid = parsed["id"]
            by_id.setdefault(gid, []).append((n, section, line))
            if section == "open":
                open_ids.setdefault(gid, (n, parsed.get("nonce")))
    # One line per question, except that a remind answer may be followed by the re-ask of the same G-n.
    for gid, entries in by_id.items():
        opens = [e for e in entries if e[1] == "open"]
        resolved = [e for e in entries if e[1] == "resolved"]
        for n, _, _ in opens[1:]:
            errs.append(f"line {n}: {gid} already open on line {opens[0][0]}; one Open line per question")
        earlier = resolved if opens else resolved[:-1]
        for n, _, ln in earlier:
            if not REMIND_ANSWER.search(ln):
                errs.append(f"line {n}: {gid} appears again; only a remind answer may be followed by a re-ask")
    if not saw_resolved:
        errs.append("missing the '## Resolved' heading after '## Open'")

    if rules_text is not None:
        rules = open_questions(rules_text)
        if rules is None:
            errs.append("rules: no OPEN QUESTIONS section")
        else:
            m = EXPIRY_DAYS_RE.search(rules_text)
            days = int(m.group(1)) if m else 7
            today = today or datetime.now(timezone.utc).date().isoformat()
            for gid, (n, nonce) in sorted(open_ids.items()):
                if gid not in rules:
                    errs.append(f"line {n}: {gid} is not in rules.md OPEN QUESTIONS (forged or stale line)")
                elif nonce and rules[gid][0] != nonce:
                    errs.append(f"line {n}: {gid} nonce {nonce} does not match rules.md ({rules[gid][0]})")
            expired = 0
            for gid in sorted(rules.keys() - open_ids.keys(), key=lambda g: int(g[2:])):
                if _valid_date(rules[gid][1]) and by_date(rules[gid][1], days) <= today:
                    expired += 1
                else:
                    warnings.append(f"warning: {gid} is open in rules.md but has no Open line; add it")
            if expired:
                warnings.append(f"note: {expired} rules.md OPEN QUESTIONS entries are past their by: date "
                                "(expired, not missing)")
    return errs
