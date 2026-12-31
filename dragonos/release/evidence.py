"""The evidence file ``docs/releases/<tag>.md`` (design section 2, Test evidence and review): front matter plus
four evidence sections and one review section, written by the hub and merged by PR before the card is asked for.
DragonOS checks form and freshness, never truth. Pure.

The review section is ``## Review`` (any one word before "review" is accepted too) with ``### Read`` and
``### Would hold back``. Each section is clipped (800 characters; the review 1,200), stripped of control and bidi
characters and passed through the existing redaction (``waker.cards.redact``)."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

import yaml

from dragonos.release.model import EVIDENCE_MAX, MAX_IMAGES, REVIEW_MAX, SHA_RE, TAG_RE
from dragonos.waker.cards import clip, redact

SECTIONS = (("environment", "Environment"), ("exercised", "Exercised"), ("results", "Results"),
            ("not_tested", "Not tested"))
REVIEW_HEAD = re.compile(r"^(?:\S+ )?review$", re.IGNORECASE)
MISSING = "MISSING"
FRONT_RE = re.compile(r"\A---\n(.*?)\n---\n?(.*)\Z", re.DOTALL)
NOTHING_RE = re.compile(r"^(nothing|none|no|n/a|-)\.?$", re.IGNORECASE)


def clean(text: object, limit: int) -> str:
    """Control, bidi and other format characters removed (line breaks kept as spaces), whitespace collapsed,
    secrets redacted, clipped to ``limit``."""
    out = []
    for ch in text if isinstance(text, str) else "":
        cat = unicodedata.category(ch)
        if cat in ("Cc", "Zl", "Zp"):
            out.append(" ")
        elif cat not in ("Cf", "Cs", "Co", "Cn"):
            out.append(ch)
    return clip(redact(" ".join("".join(out).split())), limit)


@dataclass
class Evidence:
    front: dict = field(default_factory=dict)
    sections: dict = field(default_factory=dict)   # environment, exercised, results, not_tested, read, hold_back
    missing: list = field(default_factory=list)    # names of missing parts, in file order
    problems: list = field(default_factory=list)   # front matter that is not well formed
    images: list = field(default_factory=list)     # [{file, role, caption, alt}]


def _split(body: str) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """``## heading`` -> lines, and inside the review section ``### heading`` -> lines."""
    top: dict[str, list[str]] = {}
    sub: dict[str, list[str]] = {}
    current, inner = None, None
    for line in body.split("\n"):
        if line.startswith("## "):
            current, inner = " ".join(line[3:].split()), None
            top.setdefault(current, [])
            continue
        if line.startswith("### ") and current is not None and REVIEW_HEAD.fullmatch(current):
            inner = " ".join(line[4:].split())
            sub.setdefault(inner.casefold(), [])
            continue
        if inner is not None:
            sub[inner.casefold()].append(line)
        elif current is not None:
            top[current].append(line)
    return top, sub


def _text(lines: list[str] | None) -> str:
    return "\n".join(lines or []).strip()


def parse(text: str | None, *, tag: str | None = None, from_tag: str | None = None) -> Evidence:
    """The file's parts, each cleaned; ``missing`` names every absent or empty part (``file`` when there is none)."""
    ev = Evidence()
    if not isinstance(text, str):
        ev.missing.append("file")
        return ev
    m = FRONT_RE.match(text.replace("\r\n", "\n"))
    if not m:
        ev.missing.append("front matter")
        body = text
    else:
        body = m.group(2)
        try:
            front = yaml.safe_load(m.group(1))
        except yaml.YAMLError:
            front = None
        if not isinstance(front, dict):
            ev.problems.append("front matter is not a mapping")
            front = {}
        ev.front = front
        _check_front(ev, tag, from_tag)
    top, sub = _split(body)
    for key, head in SECTIONS:
        value = _text(top.get(head))
        if not value:
            ev.missing.append(head)
        ev.sections[key] = clean(value, EVIDENCE_MAX) if value else MISSING
    review_head = next((h for h in top if REVIEW_HEAD.fullmatch(h)), None)
    if review_head is None:
        ev.missing.append("Review")
    for key, head in (("read", "read"), ("hold_back", "would hold back")):
        value = _text(sub.get(head))
        if review_head is not None and not value:
            ev.missing.append(f"Review: {head.capitalize()}")
        ev.sections[key] = clean(value, REVIEW_MAX) if value else MISSING
    return ev


def _check_front(ev: Evidence, tag: str | None, from_tag: str | None) -> None:
    f = ev.front
    release = str(f.get("release") or "")
    if not TAG_RE.fullmatch(release):
        ev.problems.append("release: is not vX.Y.Z")
    elif tag and release != tag:
        ev.problems.append(f"release: says {release}, the card is {tag}")
    if from_tag and str(f.get("from") or "") != from_tag:
        ev.problems.append(f"from: says {clean(f.get('from'), 40) or 'nothing'}, the card starts at {from_tag}")
    if not SHA_RE.fullmatch(str(f.get("reviewed_sha") or "")):
        ev.problems.append("reviewed_sha: is not a 40-hex commit")
    if not clean(f.get("reviewer"), 80):
        ev.problems.append("reviewer: is missing")
    if f.get("verdict") not in ("publish", "hold"):
        ev.problems.append("verdict: is not publish or hold")
    images = f.get("images") or []
    if not isinstance(images, list) or len(images) > MAX_IMAGES:
        ev.problems.append(f"images: at most {MAX_IMAGES} entries")
        images = []
    for entry in images:
        if not isinstance(entry, dict) or not isinstance(entry.get("file"), str):
            ev.problems.append("images: each entry needs file")
            continue
        ev.images.append({"file": entry["file"], "role": str(entry.get("role") or ""),
                          "caption": clean(entry.get("caption"), 200), "alt": clean(entry.get("alt"), 200)})


def holds_back(ev: Evidence) -> bool:
    """The review names something it would hold back (anything but "nothing" / "none")."""
    text = ev.sections.get("hold_back") or MISSING
    return text == MISSING or not NOTHING_RE.fullmatch(text.strip())


def fresh(review: dict | None, evidence_dir: str) -> tuple[bool, int]:
    """(fresh, files changed after the review): the reviewed commit is an ancestor of the to-commit and every file
    changed between them lies under ``evidence_dir`` (``docs/releases/``). Unknown facts are not fresh: -1 when the
    reviewed commit is not an ancestor, -2 when the list of changed files was capped."""
    if not isinstance(review, dict) or review.get("ancestor") is not True:
        return False, -1
    if review.get("complete") is False:   # the file list was capped: what changed is not fully known
        return False, -2
    changed = [p for p in review.get("changed") or [] if isinstance(p, str)]
    outside = [p for p in changed if not p.startswith(evidence_dir)]
    return not outside, len(outside)
