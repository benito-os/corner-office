"""Outside links on items (Hubs build Phase 7, off unless config ``mail.enabled`` files items that carry them).

An item may carry ``extra.links = [{label, url}]``. Only two URL forms ever render, both Gmail on exactly
``https://mail.google.com`` (mail-routine ``gmail/brief-schema.md``, Links):

- a thread: ``https://mail.google.com/mail/u/0/#all/<lowercase hex thread id>``
- a search: ``https://mail.google.com/mail/u/0/#search/<query encoded once>``: unreserved characters and
  ``%XX`` escapes only, no control-character escape (``%0A``), no raw space, ``#``, ``?`` or ``/``.

Everything else is dropped: another host or a lookalike, user info, ``http``, ``javascript:``, another
account (``u/1``), a thread id that is not hex. Matching is a full match on the whole string, so nothing can
ride before or after the allowed form. ``card.js`` repeats the same test before it builds an ``<a>`` (the
client allowlist); the TV and push notifications never carry links. Pure: no I/O.
"""
from __future__ import annotations

import re

from dragonos.roles import ROLE_SOURCES

# Sources whose text is a summary of mail written by strangers (mail-routine queue-contract R5, brief-schema "Mail
# text is untrusted"): shown to the owner as plain text, never handed to an agent (the orchestrator's item tools,
# the waker's pre-check and NOW.md, investigate, lanes, the TV's talk) and never on the TV or the Morning brief.
MAIL_SOURCES = frozenset({"gmail-queue", "mail-brief"})
# Hubs build Phase 8: the role cards and notice (``dragonos.roles.ROLE_SOURCES``) carry role agents' text, which is
# untrusted the same way (the agents read ledgers, mail pointers and PR text): every guard below covers them too.
# Hubs build Phase 9: a hub's own cards (source ``hub``, ``dragonos.hubcards``) carry a hub session's text, untrusted the
# same way (the session reads PRs, issues and repo text): never handed to another agent, never on the TV or the brief.
HUB_SOURCE = "hub"
UNTRUSTED_SOURCES = MAIL_SOURCES | ROLE_SOURCES | {HUB_SOURCE}
MAX_LINKS = 4
LABEL_MAX = 40
DEFAULT_LABEL = "Open in Gmail"

# 12-20 hex: the range mail-routine scripts/check_brief.py and check_queue.py accept for a thread id
THREAD_RE = re.compile(r"https://mail\.google\.com/mail/u/0/#all/[0-9a-f]{12,20}")
SEARCH_RE = re.compile(r"https://mail\.google\.com/mail/u/0/#search/(?:[A-Za-z0-9._~-]|%[0-9A-Fa-f]{2}){1,300}")
_CONTROL_ESCAPE_RE = re.compile(r"%(?:[01][0-9A-Fa-f]|7[Ff])")


def is_mail_source(source: object) -> bool:
    """True for an item source whose text is untrusted: mail (``MAIL_SOURCES``) and, Hubs build Phase 8, the role
    cards (``UNTRUSTED_SOURCES``)."""
    return isinstance(source, str) and source in UNTRUSTED_SOURCES


def is_thread_link(url: object) -> bool:
    """True only for the all-mail thread form."""
    return isinstance(url, str) and THREAD_RE.fullmatch(url) is not None


def is_gmail_link(url: object) -> bool:
    """True only for the thread form or the search form; everything else is refused."""
    if not isinstance(url, str):
        return False
    if THREAD_RE.fullmatch(url):
        return True
    return SEARCH_RE.fullmatch(url) is not None and not _CONTROL_ESCAPE_RE.search(url)


def _label(raw: object) -> str:
    text = " ".join(raw.split()) if isinstance(raw, str) else ""
    text = "".join(ch for ch in text if ch.isprintable())
    if len(text) > LABEL_MAX:
        text = text[:LABEL_MAX - 1].rstrip() + "…"
    return text or DEFAULT_LABEL


def safe_links(raw: object, limit: int = MAX_LINKS) -> list[dict]:
    """``[{label, url}]`` from ``raw`` (an item's ``extra.links``): entries whose ``url`` passes ``is_gmail_link``, in
    order, duplicates dropped, at most ``limit``. A label is plain text, one line, at most ``LABEL_MAX`` characters
    (``Open in Gmail`` when empty). Anything that is not such a list gives ``[]``."""
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for entry in raw:
        if len(out) >= limit:
            break
        if not isinstance(entry, dict):
            continue
        url = entry.get("url")
        if not is_gmail_link(url) or url in seen:
            continue
        seen.add(url)
        out.append({"label": _label(entry.get("label")), "url": url})
    return out
