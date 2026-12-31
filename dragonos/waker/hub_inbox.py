"""The per-hub event inbox (v0.18.0, hubs spec §6.2 and §5.2 "Hub wakes when"): a file-drop INTERFACE only.

``deliver_hub_event(hub, event)`` writes one new file, ``<inbox_dir>/<hub>/<ts>-<seq6>-<kind>.json``, ``<ts>`` the
write time and ``seq6`` a zero-padded per-hub sequence (one past the highest in the folder), so name order is write
order, a retried event included: one line of JSON with
``kind``, ``item``, ``title``, ``url``, ``ts`` and nothing else. The title is clipped, redacted and stripped of
control, bidi and zero-width characters; no PR body, mail text or other free text ever goes in (the reader fences
what it reads as data). A file is created ``O_CREAT|O_EXCL|O_NOFOLLOW`` at 0640 under a temporary name, then linked
to its final name (``link`` fails rather than replace an existing file) and the temporary name removed: it appears
whole, and is never edited.

``ring_hub(hub)`` writes ``<inbox_dir>/<hub>/.ring`` (the ring time). The waker rings only within a hub's caps; over
them it still writes the event (the hub reads it at its next prompt) but does not ring. What watches ``.ring`` (a
path unit, planned) and how a Remote Control hub then starts a turn is NOT built and NOT verified: this module never
starts a session, never types into a terminal and never calls a model.

Layout (the hub wake design): your setup script (root) creates the root, by default ``/var/lib/dragonos-hubs/inbox``
(outside the dragonos home the hub units hide), as ``root:dragonos-hubs 2750``, and each ``<root>/<hub>`` as
``dragonos:dragonos-hubs 2750``; ``dragonos-sessions`` reads them. This module NEVER creates or chmods a folder: a
missing root, or a hub folder that is missing or a symlink, is ``HubFolderUnusable`` and the caller logs it and skips
that hub's event. Nothing here deletes an event file except ``prune`` (retention): the reader's cursor is not visible
from here, so ``prune`` goes by age only.
"""
from __future__ import annotations

import json
import os
import re
import stat
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dragonos.waker.cards import clip, redact, redact_paths

DEFAULT_INBOX = Path("/var/lib/dragonos-hubs/inbox")
RING = ".ring"
# card-answered: the owner answered (or closed) a card of the hub's project; card-auto-answered: dragonos answered
# one at expiry (dragonos.waker.proactive); pr-opened: a PR's first head; pr-updated: a new head on a PR already
# known, pushed by someone DragonOS cannot name; ci-failed: checks "failure" on a head; worker-pushed (Hubs Phase 9): a
# new head on a ``worker/<hub>/<slug>`` branch of the hub's repo (the name is no identity: anyone who can push to the
# repo can make one; the text is built by code). Reserved, never produced yet: mail-pointer (routed mail, hubs spec
# §5.3).
# release-confirmed (Hubs Phase 6): the owner confirmed Publish on a release card of the hub's repo (needs-owner to
# in-progress, which card-answered does not count).
KINDS = ("card-answered", "card-auto-answered", "pr-opened", "pr-updated", "ci-failed", "worker-pushed",
         "mail-pointer", "release-confirmed")
RESERVED = ("mail-pointer",)
FIELDS = ("kind", "item", "title", "url", "ts")
TITLE_MAX = 120
FILE_MODE = 0o640
HUB_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
ITEM_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9@._#/-]{0,199}")
URL_RE = re.compile(r"https://[A-Za-z0-9.-]+(?::\d{1,5})?/[A-Za-z0-9._~/#%-]*")
EVENT_FILE_RE = re.compile(r"\d{8}T\d{6}Z-(?P<seq>\d{6})-[a-z-]+\.json")
SEQ_MAX = 999999
TMP_FILE_RE = re.compile(r"\.[^/]+\.\d+\.\d+\.tmp")   # _tmp_name's names
TMP_HOURS = 1
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


class HubFolderUnusable(Exception):
    """A hub's inbox folder is missing or a symlink (or the root is missing): an owner set-up step; never created or
    repaired here."""


class InboxMissing(HubFolderUnusable):
    """The inbox root does not exist."""


def clean_title(text: object) -> str:
    """A title from an untrusted source: C0/C1 controls and line or paragraph separators become a space; format
    characters (bidi controls, zero-width, BOM) are dropped; whitespace runs collapse; secrets and absolute paths are
    redacted; at most ``TITLE_MAX`` characters."""
    out = []
    for ch in text if isinstance(text, str) else "":
        cat = unicodedata.category(ch)
        if cat in ("Cc", "Zl", "Zp"):
            out.append(" ")
        elif cat not in ("Cf", "Cs", "Co", "Cn"):
            out.append(ch)
    return clip(redact_paths(redact(" ".join("".join(out).split()))), TITLE_MAX)


def make_event(kind: str, item: str, title: object, url: object, ts: str) -> dict:
    """The one event shape; ``ValueError`` for an unknown kind or a malformed item id."""
    if kind not in KINDS:
        raise ValueError(f"hub event: unknown kind {kind!r}")
    if not isinstance(item, str) or not ITEM_RE.fullmatch(item):
        raise ValueError(f"hub event: bad item id {item!r}")
    url = url if isinstance(url, str) and URL_RE.fullmatch(url) else ""
    return {"kind": kind, "item": item, "title": clean_title(title), "url": url, "ts": ts}


def _stamp(ts: str) -> str:
    """``2026-11-27T06:30:00Z`` -> ``20261127T063000Z`` (file-name safe)."""
    return re.sub(r"[^0-9TZ]", "", ts) or "0"


def hub_dir(inbox_dir: Path, hub: str) -> Path:
    """``inbox_dir/hub``, which must already exist as a real folder this process can list: ``InboxMissing`` without
    the root, ``HubFolderUnusable`` when the hub folder is missing, a symlink, not a folder or not readable (any
    ``OSError``, a ``PermissionError`` on a 000 folder included), ``ValueError`` for a bad slug. Never creates or
    changes anything."""
    if not isinstance(hub, str) or not HUB_RE.fullmatch(hub):
        raise ValueError(f"hub event: bad hub slug {hub!r}")
    root = Path(inbox_dir)
    folder = root / hub
    try:
        if not root.is_dir():
            raise InboxMissing(f"hub inbox root {root} does not exist (your setup script creates it)")
        try:
            st = os.lstat(folder)
        except FileNotFoundError:
            raise HubFolderUnusable(f"hub inbox {folder} does not exist (your setup script creates it)") from None
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise HubFolderUnusable(f"hub inbox {folder} is a symlink or not a folder; refused")
        with os.scandir(folder):   # listable (and so searchable) by this process
            pass
    except OSError as e:
        raise HubFolderUnusable(f"hub inbox {folder} is not usable: {type(e).__name__}: {e}") from None
    return folder


def _next_seq(folder: Path) -> int:
    top = 0
    for entry in os.scandir(folder):
        m = EVENT_FILE_RE.fullmatch(entry.name)
        if m:
            top = max(top, int(m.group("seq")))
    return top % SEQ_MAX + 1


def _write_new(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, FILE_MODE)
    try:
        try:
            os.fchmod(fd, FILE_MODE)
        except (AttributeError, OSError):
            pass
        os.write(fd, data)
    finally:
        os.close(fd)


def _tmp_name(folder: Path, name: str) -> Path:
    return folder / f".{name}.{os.getpid()}.{time.monotonic_ns()}.tmp"


def deliver_hub_event(hub: str, event: dict, *, inbox_dir: Path = DEFAULT_INBOX,
                      now: datetime | None = None) -> Path:
    """Write ``event`` into ``hub``'s inbox as a new file (never overwriting one); its path. The name's ``<ts>`` is
    the write time (``now``), not the event's: an event written late (a retry) still sorts after every file written
    before it. A ``PermissionError`` on the folder is ``HubFolderUnusable``."""
    ev = make_event(event.get("kind"), event.get("item"), event.get("title"), event.get("url"),
                    str(event.get("ts") or ""))
    folder = hub_dir(inbox_dir, hub)
    stamp = _stamp(iso_z(now or datetime.now(timezone.utc)))
    data = (json.dumps({k: ev[k] for k in FIELDS}, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    try:
        tmp = _tmp_name(folder, ev["kind"])
        _write_new(tmp, data)
        try:
            seq = _next_seq(folder)
            while True:
                path = folder / f"{stamp}-{seq:06d}-{ev['kind']}.json"
                try:
                    os.link(tmp, path)
                    return path
                except FileExistsError:   # another writer took this number
                    seq = seq % SEQ_MAX + 1
        finally:
            tmp.unlink(missing_ok=True)
    except PermissionError as e:
        raise HubFolderUnusable(f"hub inbox {folder} is not writable: {e}") from None


def iso_z(when: datetime) -> str:
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ring_hub(hub: str, *, inbox_dir: Path = DEFAULT_INBOX, now: datetime | None = None) -> Path:
    """Write ``hub``'s ``.ring`` marker (its text: the ring time), replacing the last one."""
    folder = hub_dir(inbox_dir, hub)
    when = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    tmp = _tmp_name(folder, RING)
    _write_new(tmp, (when + "\n").encode("utf-8"))
    os.replace(tmp, folder / RING)
    return folder / RING


def prune(inbox_dir: Path, hubs, *, days: int, now: datetime | None = None) -> int:
    """Remove event files older than ``days`` (by modification time), and temporary files older than ``TMP_HOURS``,
    from each hub folder; the count. Only names this module writes; never through a symlinked folder; a missing or
    unusable folder is nothing to do."""
    if days <= 0 or not Path(inbox_dir).is_dir():
        return 0
    now = now or datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=days)).timestamp()
    tmp_cutoff = (now - timedelta(hours=TMP_HOURS)).timestamp()
    n = 0
    for hub in hubs:
        try:
            folder = hub_dir(inbox_dir, hub)
        except (ValueError, HubFolderUnusable):
            continue
        for entry in os.scandir(folder):
            if not entry.is_file(follow_symlinks=False):
                continue
            if EVENT_FILE_RE.fullmatch(entry.name):
                limit = cutoff
            elif TMP_FILE_RE.fullmatch(entry.name):
                limit = tmp_cutoff   # a writer that died between create and link leaves one
            else:
                continue
            if entry.stat(follow_symlinks=False).st_mtime < limit:
                try:
                    os.unlink(entry.path)
                    n += 1
                except OSError:
                    pass
    return n


class FileDrop:
    """The default inbox: ``deliver_hub_event``, ``ring`` and ``prune`` bound to one ``inbox_dir``. Anything with the
    same methods can stand in (tests, a later delivery path)."""

    def __init__(self, inbox_dir: Path = DEFAULT_INBOX):
        self.inbox_dir = Path(inbox_dir)

    def deliver_hub_event(self, hub: str, event: dict, now: datetime | None = None) -> Path:
        return deliver_hub_event(hub, event, inbox_dir=self.inbox_dir, now=now)

    def ring(self, hub: str, now: datetime | None = None) -> Path:
        return ring_hub(hub, inbox_dir=self.inbox_dir, now=now)

    def prune(self, hubs, days: int, now: datetime | None = None) -> int:
        return prune(self.inbox_dir, hubs, days=days, now=now)
