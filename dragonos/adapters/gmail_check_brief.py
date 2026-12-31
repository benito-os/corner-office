"""A copy of the mail routine's scripts/check_brief.py, for the DragonOS mail import (Hubs build Phase 7b). The rules are
the source's, unchanged; only the command-line ``main`` is left out and ``BAD_CHAR_RE`` is written with
escapes instead of the raw invisible characters (the same set). Copy it again when the source changes.

Source docstring follows.

Check a nightly mail brief against gmail/brief-schema.md. Stdlib only, no network.

Usage:
  python3 scripts/check_brief.py <brief.json> [<brief.json> ...]
  python3 scripts/check_brief.py --set-ids <brief.json>   (fill every item's id in place, then check)

Exit 0 when every file passes, 1 when any file has errors (one per line on stderr),
2 on bad usage or a file that is not JSON. The caps and the fold size below are
PROPOSED (Hubs build Phase 7) and match gmail/brief-schema.md; change both together.
"""
import hashlib
import json
import re
from datetime import date
from pathlib import Path
from urllib.parse import quote

VERSION = 1
MODES = {"live", "dry-run", "hold", "report-only"}
SUMMARIZE = {"less", "normal", "more"}
RECEIPT_KINDS = {"receipt", "order", "travel"}
SHOWN = 5  # proposed: the first five stories and five offers show; the rest fold (global, not per topic)

# Proposed character caps per text field.
CAPS = {
    "title": 120, "from_name": 80, "why": 200,
    "topic": 60, "story": 300, "name": 80,
    "merchant": 80, "offer": 200,
    "facts": 200,
}
ADDRESS_CAP = 254
# Proposed item caps per section.
MAX_ITEMS = {"needs_you": 30, "news": 40, "offers": 40, "receipts": 60, "archived_unread": 60}

SECTION_FIELDS = {
    "needs_you": {"id", "title", "from_name", "from_address", "why", "thread_url", "question_id"},
    "news": {"id", "topic", "story", "sources", "shown"},
    "offers": {"id", "merchant", "offer", "ends", "thread_url", "prior_purchase", "shown"},
    "receipts": {"id", "kind", "facts", "thread_url"},
    "archived_unread": {"id", "sender", "count", "search_url"},
}
TOP_FIELDS = {"version", "date", "generated_at", "mode", "sections", "counts", "summarize"}
COUNT_FIELDS = {"archived", "restored", "in_inbox", "questions_open"}

THREAD_RE = re.compile(r"https://mail\.google\.com/mail/u/0/#all/([0-9a-f]{12,20})")
SEARCH_PREFIX = "https://mail.google.com/mail/u/0/#search/"
HOST_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*)://([^/#?]*)")
DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
STAMP_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z")
QUESTION_RE = re.compile(r"G-\d+")
ID_RE = re.compile(r"[0-9a-f]{12}")
ADDRESS_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+")
# Tags (<b>, </p>, <!--, <?xml) and lowercase named or numeric entities; "a < b" and "AT&T;" pass.
HTML_RE = re.compile(r"<[/!?]?[A-Za-z]|<!--|&(#\d+|#[xX][0-9a-fA-F]+|[a-z][a-z0-9]{1,7});")
# Any scheme://, javascript:/vbscript:/mailto:/intent:, data:<type>/, www., markdown links, bare domains.
LINK_RE = re.compile(
    r"(?i)([a-z][a-z0-9+.-]*://|\b(javascript|vbscript|mailto|intent):|\bdata:[a-z]+/|www\.|\]\(|"
    r"\b(?:[a-z0-9-]+\.)+[a-z]{2,24}\b)"
)
# C0, DEL, C1, U+2028/2029, zero-width, bidi marks, embeddings and isolates, BOM.
BAD_CHAR_RE = re.compile("[\x00-\x1f\x7f-\x9f\u061c\u200b-\u200f\u2028-\u202e\u2060-\u2069\ufeff]")


def item_id(section, key):
    """Stable item id: first 12 hex chars of sha256("<section>:<key>")."""
    return hashlib.sha256(f"{section}:{key}".encode("utf-8")).hexdigest()[:12]


def _thread_id(url):
    m = THREAD_RE.fullmatch(url) if isinstance(url, str) else None
    return m.group(1) if m else None


def expected_id(section, it):
    """Return the id an item must carry, or None when its key fields are invalid."""
    if not isinstance(it, dict):
        return None
    if section == "archived_unread":
        s = it.get("sender")
        return item_id(section, s.lower()) if isinstance(s, str) else None
    if section == "news":
        srcs, story = it.get("sources"), it.get("story")
        if not isinstance(srcs, list) or not srcs or not isinstance(srcs[0], dict) or not isinstance(story, str):
            return None
        tid = _thread_id(srcs[0].get("thread_url"))
        return item_id(section, f"{tid}:{' '.join(story.lower().split())}") if tid else None
    tid = _thread_id(it.get("thread_url"))
    return item_id(section, tid) if tid else None


def _valid_date(s):
    if not isinstance(s, str) or not DATE_RE.fullmatch(s):
        return False
    try:
        date.fromisoformat(s)
    except ValueError:
        return False
    return True


def _is_count(v, minimum=0):
    return isinstance(v, int) and not isinstance(v, bool) and v >= minimum


def _text(errs, where, value, cap):
    if not isinstance(value, str) or not value.strip():
        errs.append(f"{where}: must be non-empty plain text")
        return
    if len(value) > cap:
        errs.append(f"{where}: {len(value)} characters, cap is {cap}")
    if HTML_RE.search(value):
        errs.append(f"{where}: contains HTML (tags or entities); text fields are plain")
    if LINK_RE.search(value):
        errs.append(f"{where}: contains a link or domain; links go only in thread_url/search_url, "
                    "never copied from an email")
    if BAD_CHAR_RE.search(value):
        errs.append(f"{where}: contains a newline, control, bidi or zero-width character; "
                    "text fields are one plain line")


def _address(errs, where, value):
    if not isinstance(value, str) or len(value) > ADDRESS_CAP or not ADDRESS_RE.fullmatch(value):
        errs.append(f"{where}: must be a plain email address (cap {ADDRESS_CAP})")
        return False
    return True


def _host_error(value):
    m = HOST_RE.match(value)
    host = m.group(2) if m else ""
    if not m or m.group(1) != "https" or host != "mail.google.com":
        found = host or value[:20]
        return (f"link host {found!r} not allowed; only https://mail.google.com thread or search links "
                "(never a link copied from inside an email)")
    return None


def _thread(errs, where, value):
    if not isinstance(value, str):
        errs.append(f"{where}: must be a Gmail thread link string")
        return
    err = _host_error(value)
    if err:
        errs.append(f"{where}: {err}")
    elif not THREAD_RE.fullmatch(value):
        errs.append(f"{where}: not the all-mail thread form https://mail.google.com/mail/u/0/#all/<threadId>")


def _search(errs, where, value, sender):
    if not isinstance(value, str):
        errs.append(f"{where}: must be a Gmail search link string")
        return
    err = _host_error(value)
    if err:
        errs.append(f"{where}: {err}")
        return
    if not value.startswith(SEARCH_PREFIX):
        errs.append(f"{where}: not the search form https://mail.google.com/mail/u/0/#search/<urlencoded query>")
        return
    if sender is None:
        return
    want = SEARCH_PREFIX + quote(f"from:{sender}", safe="")
    if value != want:
        errs.append(f"{where}: must search exactly from:<sender>, encoded once ({want})")


def _fields(errs, where, item, expected):
    if not isinstance(item, dict):
        errs.append(f"{where}: must be an object")
        return False
    missing = sorted(expected - item.keys())
    extra = sorted(item.keys() - expected)
    if missing:
        errs.append(f"{where}: missing {', '.join(missing)}")
    if extra:
        errs.append(f"{where}: unknown field {', '.join(extra)}")
    return not missing


def _fold(errs, name, items):
    for i, it in enumerate(items):
        if isinstance(it, dict) and "shown" in it:
            if not isinstance(it["shown"], bool):
                errs.append(f"sections.{name}[{i}].shown: must be true or false")
            elif it["shown"] != (i < SHOWN):
                errs.append(f"sections.{name}[{i}].shown: the first {SHOWN} items show and the rest fold")


def _enum(errs, where, value, allowed):
    if not isinstance(value, str) or value not in allowed:
        errs.append(f"{where}: must be one of {', '.join(sorted(allowed))}")


def check(data, filename=None):
    """Return a list of error strings; empty means the brief passes."""
    errs = []
    if not isinstance(data, dict):
        return ["brief: top level must be an object"]
    missing = sorted(TOP_FIELDS - data.keys())
    extra = sorted(data.keys() - TOP_FIELDS)
    if missing:
        errs.append(f"brief: missing {', '.join(missing)}")
    if extra:
        errs.append(f"brief: unknown field {', '.join(extra)}")

    v = data.get("version")
    if not (isinstance(v, int) and not isinstance(v, bool) and v == VERSION):
        errs.append(f"version: must be the integer {VERSION}")
    if not _valid_date(data.get("date")):
        errs.append("date: must be YYYY-MM-DD")
    elif filename:
        m = re.fullmatch(r"brief-(\d{4}-\d{2}-\d{2})\.json", Path(filename).name)
        if m and m.group(1) != data["date"]:
            errs.append(f"date: {data['date']} does not match file name {Path(filename).name}")
    g = data.get("generated_at")
    if not isinstance(g, str) or not STAMP_RE.fullmatch(g):
        errs.append("generated_at: must be ISO 8601 UTC ending in Z, e.g. 2026-12-01T08:14:03Z")
    _enum(errs, "mode", data.get("mode"), MODES)
    _enum(errs, "summarize", data.get("summarize"), SUMMARIZE)

    counts = data.get("counts")
    if "counts" in data and _fields(errs, "counts", counts, COUNT_FIELDS):
        for k in sorted(COUNT_FIELDS):
            if not _is_count(counts[k]):
                errs.append(f"counts.{k}: must be a whole number >= 0")

    if "sections" not in data:
        return errs
    sections = data["sections"]
    if not isinstance(sections, dict):
        errs.append("sections: must be an object")
        return errs
    for name in SECTION_FIELDS:
        if name not in sections:
            errs.append(f"sections.{name}: missing (write an empty list when there is nothing)")
        elif not isinstance(sections[name], list):
            errs.append(f"sections.{name}: must be a list")
    for name in sorted(sections.keys() - SECTION_FIELDS.keys()):
        errs.append(f"sections.{name}: unknown section")

    ids = {}

    def items(name):
        v = sections.get(name)
        if not isinstance(v, list):
            return []
        if len(v) > MAX_ITEMS[name]:
            errs.append(f"sections.{name}: {len(v)} items, cap is {MAX_ITEMS[name]}")
        return v

    def check_id(name, i, it):
        w = f"sections.{name}[{i}].id"
        got = it.get("id")
        if not isinstance(got, str) or not ID_RE.fullmatch(got):
            errs.append(f"{w}: must be 12 lowercase hex characters (run --set-ids)")
            return
        want = expected_id(name, it)
        if want and got != want:
            errs.append(f"{w}: expected {want} from the item's key (run --set-ids)")
        if got in ids:
            errs.append(f"{w}: same id as {ids[got]}; every item is listed once")
        ids.setdefault(got, f"{name}[{i}]")

    seen_threads = {}
    for i, it in enumerate(items("needs_you")):
        w = f"sections.needs_you[{i}]"
        if not _fields(errs, w, it, SECTION_FIELDS["needs_you"]):
            continue
        for f in ("title", "from_name", "why"):
            _text(errs, f"{w}.{f}", it[f], CAPS[f])
        _address(errs, f"{w}.from_address", it["from_address"])
        _thread(errs, f"{w}.thread_url", it["thread_url"])
        if isinstance(it["thread_url"], str):
            if it["thread_url"] in seen_threads:
                errs.append(f"{w}: same thread as needs_you[{seen_threads[it['thread_url']]}]; one item per thread")
            seen_threads.setdefault(it["thread_url"], i)
        q = it["question_id"]
        if q is not None and (not isinstance(q, str) or not QUESTION_RE.fullmatch(q)):
            errs.append(f"{w}.question_id: must be G-<n> or null")
        check_id("needs_you", i, it)

    news = items("news")
    seen_stories = {}
    for i, it in enumerate(news):
        w = f"sections.news[{i}]"
        if not _fields(errs, w, it, SECTION_FIELDS["news"]):
            continue
        _text(errs, f"{w}.topic", it["topic"], CAPS["topic"])
        _text(errs, f"{w}.story", it["story"], CAPS["story"])
        if isinstance(it["story"], str):
            key = " ".join(it["story"].lower().split())
            if key in seen_stories:
                errs.append(f"{w}.story: same story as news[{seen_stories[key]}]; list it once with every source")
            seen_stories.setdefault(key, i)
        srcs = it["sources"]
        if not isinstance(srcs, list) or not srcs:
            errs.append(f"{w}.sources: must list at least one newsletter")
            continue
        urls = set()
        for j, s in enumerate(srcs):
            ws = f"{w}.sources[{j}]"
            if not _fields(errs, ws, s, {"name", "thread_url"}):
                continue
            _text(errs, f"{ws}.name", s["name"], CAPS["name"])
            _thread(errs, f"{ws}.thread_url", s["thread_url"])
            if isinstance(s["thread_url"], str):
                if s["thread_url"] in urls:
                    errs.append(f"{ws}.thread_url: source listed twice")
                urls.add(s["thread_url"])
        check_id("news", i, it)
    _fold(errs, "news", news)

    offers = items("offers")
    keys = []
    for i, it in enumerate(offers):
        w = f"sections.offers[{i}]"
        if not _fields(errs, w, it, SECTION_FIELDS["offers"]):
            keys.append(None)
            continue
        _text(errs, f"{w}.merchant", it["merchant"], CAPS["merchant"])
        _text(errs, f"{w}.offer", it["offer"], CAPS["offer"])
        _thread(errs, f"{w}.thread_url", it["thread_url"])
        ends, prior = it["ends"], it["prior_purchase"]
        ok = True
        if ends is not None and not _valid_date(ends):
            errs.append(f"{w}.ends: must be YYYY-MM-DD or null")
            ok = False
        if not isinstance(prior, bool):
            errs.append(f"{w}.prior_purchase: must be true or false")
            ok = False
        keys.append((0 if prior else 1, ends or "9999-12-31") if ok else None)
        check_id("offers", i, it)
    for i in range(1, len(keys)):
        if keys[i - 1] is not None and keys[i] is not None and keys[i] < keys[i - 1]:
            errs.append(f"sections.offers[{i}]: out of order; prior-purchase shops first, "
                        "then soonest end date, no end date last")
    _fold(errs, "offers", offers)

    for i, it in enumerate(items("receipts")):
        w = f"sections.receipts[{i}]"
        if not _fields(errs, w, it, SECTION_FIELDS["receipts"]):
            continue
        _enum(errs, f"{w}.kind", it["kind"], RECEIPT_KINDS)
        _text(errs, f"{w}.facts", it["facts"], CAPS["facts"])
        _thread(errs, f"{w}.thread_url", it["thread_url"])
        check_id("receipts", i, it)

    total = 0
    senders = set()
    for i, it in enumerate(items("archived_unread")):
        w = f"sections.archived_unread[{i}]"
        if not _fields(errs, w, it, SECTION_FIELDS["archived_unread"]):
            continue
        ok = _address(errs, f"{w}.sender", it["sender"])
        if not _is_count(it["count"], 1):
            errs.append(f"{w}.count: must be a whole number of threads >= 1")
        else:
            total += it["count"]
        _search(errs, f"{w}.search_url", it["search_url"], it["sender"] if ok else None)
        if ok:
            if it["sender"].lower() in senders:
                errs.append(f"{w}.sender: listed twice; one line per sender")
            senders.add(it["sender"].lower())
        check_id("archived_unread", i, it)
    if isinstance(counts, dict) and _is_count(counts.get("archived")) and total > counts["archived"]:
        errs.append(f"sections.archived_unread: counts add to {total}, more than counts.archived ({counts['archived']})")
    return errs


def set_ids(data):
    """Fill every item's id from its key fields, in place. Items whose key is invalid are left alone."""
    sections = data.get("sections") if isinstance(data, dict) else None
    if not isinstance(sections, dict):
        return data
    for name in SECTION_FIELDS:
        for it in sections.get(name) or []:
            want = expected_id(name, it)
            if want:
                it["id"] = want
    return data
