"""The outcome rubric of an item (v0.12.0 D3, spec G7): pure parse, validate, grade and summary.

A rubric lives in ``item.extra["rubric"]``: a list of at most ``MAX_CRITERIA`` criteria, each
``{"id": "r1", "text": str (<= TEXT_MAX), "met": None | True | False, "evidence": str (<= EVIDENCE_MAX)}``.
Ids run ``r1..rn`` in order. ``met: true`` always carries evidence (a commit sha, file:line or a command
output line). Nothing here reads or writes the store.
"""
from __future__ import annotations

import re

MAX_CRITERIA = 6
TEXT_MAX = 200
EVIDENCE_MAX = 300
MARKS = {True: "✓", False: "✗", None: "·"}   # met, not met, ungraded

_ID_RE = re.compile(r"r[1-9][0-9]*")


def _collapse(text: str) -> str:
    return " ".join(text.split())


def parse_done_when(text: str) -> list[dict]:
    """``"a; b;"`` -> two ungraded criteria ``r1``, ``r2``: split on ``;``, whitespace collapsed, empty parts
    dropped, at most ``MAX_CRITERIA`` (the first ones), each text cut at ``TEXT_MAX``."""
    parts = [_collapse(p) for p in str(text or "").split(";")]
    parts = [p for p in parts if p][:MAX_CRITERIA]
    return [{"id": f"r{n}", "text": p[:TEXT_MAX], "met": None, "evidence": ""}
            for n, p in enumerate(parts, 1)]


def validate(rubric) -> list[dict]:
    """A clean copy of ``rubric`` (None reads as no rubric, ``[]``); ValueError on a bad shape."""
    if rubric is None:
        return []
    if not isinstance(rubric, list):
        raise ValueError("rubric must be a list")
    if len(rubric) > MAX_CRITERIA:
        raise ValueError(f"rubric has more than {MAX_CRITERIA} criteria")
    out: list[dict] = []
    seen: set[str] = set()
    for c in rubric:
        if not isinstance(c, dict):
            raise ValueError("each criterion must be an object")
        cid, text = c.get("id"), c.get("text")
        met, evidence = c.get("met"), c.get("evidence", "")
        if not isinstance(cid, str) or not _ID_RE.fullmatch(cid) or cid in seen:
            raise ValueError(f"bad criterion id {cid!r}")
        if not isinstance(text, str) or not text.strip() or len(text) > TEXT_MAX:
            raise ValueError(f"criterion {cid}: text must be 1-{TEXT_MAX} characters")
        if met is not None and not isinstance(met, bool):
            raise ValueError(f"criterion {cid}: met must be true, false or null")
        if evidence is None:
            evidence = ""
        if not isinstance(evidence, str) or len(evidence) > EVIDENCE_MAX:
            raise ValueError(f"criterion {cid}: evidence must be text of at most {EVIDENCE_MAX}")
        if met is True and not evidence.strip():
            raise ValueError(f"criterion {cid}: met needs evidence")
        seen.add(cid)
        out.append({"id": cid, "text": text, "met": met, "evidence": evidence})
    return out


def grade(rubric, results) -> list[dict]:
    """``rubric`` with ``results`` (``[{"id", "met": bool, "evidence": str}]``) applied; ValueError on an
    unknown id, a non-boolean ``met`` or ``met: true`` with empty evidence. Evidence is stripped and cut at
    ``EVIDENCE_MAX``. Criteria not named keep their grade."""
    current = validate(rubric)
    if not current:
        raise ValueError("this item has no rubric")
    if not isinstance(results, list) or not results:
        raise ValueError("results must be a non-empty list of {id, met, evidence}")
    by_id = {c["id"]: dict(c) for c in current}
    for r in results:
        if not isinstance(r, dict):
            raise ValueError("each result must be an object {id, met, evidence}")
        cid = r.get("id")
        if cid not in by_id:
            raise ValueError(f"unknown criterion {cid!r}")
        met = r.get("met")
        if not isinstance(met, bool):
            raise ValueError(f"{cid}: met must be true or false")
        evidence = r.get("evidence", "")
        if evidence is None:
            evidence = ""
        if not isinstance(evidence, str):
            raise ValueError(f"{cid}: evidence must be text")
        evidence = evidence.strip()[:EVIDENCE_MAX]
        if met and not evidence:
            raise ValueError(f"{cid}: met needs evidence (a commit sha, file:line or a command output line)")
        by_id[cid].update(met=met, evidence=evidence)
    return [by_id[c["id"]] for c in current]


def of_item(item) -> list[dict]:
    """The item's rubric, validated; ``[]`` when it has none or it is malformed."""
    extra = getattr(item, "extra", None)
    raw = extra.get("rubric") if isinstance(extra, dict) else None
    try:
        return validate(raw)
    except ValueError:
        return []


def open_ids(rubric) -> list[str]:
    """Ids of criteria not met (ungraded or false), in order; ``[]`` for no or a malformed rubric."""
    try:
        return [c["id"] for c in validate(rubric) if c["met"] is not True]
    except ValueError:
        return []


def summary(rubric) -> dict | None:
    """``{"met", "total", "lines": [{"id", "text", "met", "evidence"}]}``; None for no rubric (or a
    malformed one: a card never fails on it)."""
    try:
        lines = validate(rubric)
    except ValueError:
        return None
    if not lines:
        return None
    return {"met": sum(1 for c in lines if c["met"] is True), "total": len(lines), "lines": lines}


def table(rubric) -> str:
    """``"rubric: r1 ✓ <evidence>; r2 · <text>"`` (the done_check note line); "" for no rubric."""
    try:
        lines = validate(rubric)
    except ValueError:
        return ""
    if not lines:
        return ""
    parts = [f"{c['id']} {MARKS[c['met']]} {c['evidence'] if c['met'] is True else c['text']}"
             for c in lines]
    return "rubric: " + "; ".join(parts)
