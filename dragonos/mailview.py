"""The mail brief as the phone and the desk show it (Hubs build Phase 7b). Pure: no I/O, no clock.

``brief_view(data)`` turns one checked brief (mail-routine ``gmail/brief-schema.md``, version 1) into the card's
``mail_brief`` block: five sections in the spec's order (§12: Needs you, News, Offers, Receipts / orders / travel,
Archived unread), each a list of rows ``{id, text, sub, group, links, shown}``. ``id`` is the brief's stable item id
(for the later "lines opened" and "less like this" counts, §12). News and offers fold by the brief's own ``shown``
flags (the first five show); the other sections show every row. News rows carry their ``topic`` as ``group`` and
are ordered by topic (first appearance) inside the shown part and inside the folded part, so the fold stays the
brief's. Every link passes ``maillinks.safe_links`` (Gmail thread or search forms only, at most four per row).

Mail text is untrusted: every string here is collapsed to one line, cut to its schema cap and shown as plain text.
"""
from __future__ import annotations

from dragonos.maillinks import safe_links

SECTIONS = (("needs_you", "Needs you"), ("news", "News"), ("offers", "Offers"),
            ("receipts", "Receipts / orders / travel"), ("archived_unread", "Archived unread"))
TEXT_MAX = 300
SUB_MAX = 300


def _s(value: object, cap: int = TEXT_MAX) -> str:
    text = " ".join(value.split()) if isinstance(value, str) else ""
    text = "".join(ch for ch in text if ch.isprintable())
    return text if len(text) <= cap else text[:cap - 1].rstrip() + "…"


def _n(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _row(item: dict, text: str, sub: str, links: list, *, group: str = "", shown: bool = True) -> dict:
    return {"id": _s(item.get("id"), 12), "text": text, "sub": _s(sub, SUB_MAX), "group": group,
            "links": safe_links(links), "shown": shown}


def _needs_you(it: dict) -> dict:
    sub = " · ".join(p for p in (_s(it.get("from_name"), 80), _s(it.get("why"), 200)) if p)
    qid = _s(it.get("question_id"), 12)
    if qid:
        sub = f"{sub} · question {qid}" if sub else f"question {qid}"
    return _row(it, _s(it.get("title"), 120), sub, [{"label": "Open thread", "url": it.get("thread_url")}])


def _news(it: dict) -> dict:
    sources = it.get("sources") if isinstance(it.get("sources"), list) else []
    links = [{"label": s.get("name"), "url": s.get("thread_url")} for s in sources if isinstance(s, dict)]
    sub = f"{len(links)} newsletters" if len(links) > 4 else ""
    return _row(it, _s(it.get("story"), 300), sub, links, group=_s(it.get("topic"), 60),
                shown=it.get("shown") is True)


def _offers(it: dict) -> dict:
    ends = _s(it.get("ends"), 10)
    parts = [f"ends {ends}" if ends else "no end date"]
    if it.get("prior_purchase") is True:
        parts.append("bought before")
    text = ": ".join(p for p in (_s(it.get("merchant"), 80), _s(it.get("offer"), 200)) if p)
    return _row(it, text, " · ".join(parts), [{"label": "Open", "url": it.get("thread_url")}],
                shown=it.get("shown") is True)


def _receipts(it: dict) -> dict:
    return _row(it, _s(it.get("facts"), 200), _s(it.get("kind"), 10), [{"label": "Open", "url": it.get("thread_url")}])


def _archived(it: dict) -> dict:
    count = _n(it.get("count"))
    return _row(it, _s(it.get("sender"), 254), f"{count} thread{'' if count == 1 else 's'}",
                [{"label": "Search in Gmail", "url": it.get("search_url")}])


_ROWS = {"needs_you": _needs_you, "news": _news, "offers": _offers, "receipts": _receipts,
         "archived_unread": _archived}


def _by_topic(rows: list[dict]) -> list[dict]:
    order: dict[str, int] = {}
    for r in rows:
        order.setdefault(r["group"], len(order))
    return sorted(rows, key=lambda r: order[r["group"]])   # stable


def brief_view(data: object) -> dict | None:
    """The card's ``mail_brief`` block for a brief dict (already checked at import), or None when ``data`` is not
    brief-shaped."""
    if not isinstance(data, dict) or not isinstance(data.get("sections"), dict):
        return None
    counts = data.get("counts") if isinstance(data.get("counts"), dict) else {}
    sections = []
    for key, title in SECTIONS:
        raw = data["sections"].get(key)
        rows = [_ROWS[key](it) for it in raw if isinstance(it, dict)] if isinstance(raw, list) else []
        if key == "news":
            rows = _by_topic([r for r in rows if r["shown"]]) + _by_topic([r for r in rows if not r["shown"]])
        if key in ("news", "offers"):
            rows = [r for r in rows if r["shown"]] + [r for r in rows if not r["shown"]]
        sections.append({"key": key, "title": title, "rows": rows,
                         "folded": sum(1 for r in rows if not r["shown"])})
    return {"date": _s(data.get("date"), 10), "mode": _s(data.get("mode"), 12),
            "summarize": _s(data.get("summarize"), 8),
            "counts": {k: _n(counts.get(k)) for k in ("archived", "restored", "in_inbox", "questions_open")},
            "sections": sections}


def brief_title(view: dict) -> str:
    """``Mail brief 2026-12-01 · 3 need you · 6 stories · 7 offers``."""
    n = {s["key"]: len(s["rows"]) for s in view["sections"]}
    return (f"Mail brief {view['date']} · {n['needs_you']} need you · {n['news']} "
            f"stor{'y' if n['news'] == 1 else 'ies'} · {n['offers']} offer{'' if n['offers'] == 1 else 's'}")


def brief_why(view: dict) -> str:
    """The counts line: ``report-only · archived 9 · in inbox 41 · questions open 6``."""
    c = view["counts"]
    parts = [view["mode"]] if view["mode"] else []
    parts += [f"archived {c['archived']}", f"in inbox {c['in_inbox']}", f"questions open {c['questions_open']}"]
    if c["restored"]:
        parts.append(f"restored {c['restored']}")
    return " · ".join(parts)


def brief_text(view: dict) -> str:
    """The brief as plain text (the card's Details and the item body): headings and one line per row, no links."""
    out = [brief_why(view), ""]
    for s in view["sections"]:
        out.append(f"## {s['title']}")
        out.append("")
        if not s["rows"]:
            out.append("- nothing")
        for r in s["rows"]:
            group = f"[{r['group']}] " if r["group"] else ""
            sub = f" ({r['sub']})" if r["sub"] else ""
            fold = " (folded)" if not r["shown"] else ""
            out.append(f"- {group}{r['text']}{sub}{fold}")
        out.append("")
    return "\n".join(out).rstrip() + "\n"
