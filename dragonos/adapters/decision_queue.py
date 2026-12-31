"""Decision-queue adapter: import ``decision-queue.md`` lines as items, project answers back.

File format (one item per line, under ``## Open`` or ``## Resolved``)::

    <PREFIX>-<n>[<letter>] · <ask> · proposed: … · by: … · if silent: … · nonce: … · context: …

The store is authoritative; the file is a projection that other tools keep reading.

Item id scheme: ``<queue_id>@<sha1(source_path as POSIX string)[:8]>``, e.g.
``OPS-1@3f2a9c1b``. The same queue id in two files (a repo and its worktree) gives
two items. The bare queue id is kept in ``extra["queue_id"]``. If one file lists the
same queue id twice, the ``## Open`` line wins, else the first ``## Resolved`` line.
``import_file`` and ``project_file`` canonicalize the path first
(``Path(path).resolve().as_posix()``), so any spelling of one file maps to one item.
Given ``base`` (the project's directory on this host), ``source_path`` is instead
the file's POSIX path relative to it and new ids hash ``<project>/<source_path>``:
the same queue in a clone on another host (the box) maps to the same items. Items
match by ``(project, source_path)``; ones still holding the absolute path match too.

Import never changes an existing item's state or answer, with one exception: an
item that is ``needs-owner`` in the store but whose line now sits under
``## Resolved`` was resolved outside DragonOS (by a routine or the owner). Import
moves it to ``done`` with ``answer={"option_id": "resolved-in-file"}``, records the
line in ``body`` and writes a ledger line.

Queue ids get reused (a routine re-opens ``OPS-1`` with a new ask). Projection only
moves a line for an item the owner closed (``done`` with a non-empty ``option_id``
other than ``resolved-in-file``, or ``dropped``) that has not been projected yet, and
only when the line's ``nonce:`` still equals the one recorded at import. After
writing, the item carries ``extra["projected"] = {"date", "nonce"}``. An owner-closed
item whose line was not found under ``## Open`` at projection time (or was found with a
different nonce) is marked ``projected: {missed: <date>}`` and never auto-resolves a
later line with that id. Import re-opens
a closed item whose id is back under ``## Open`` when it was already projected, when
the nonce differs, or when it was closed in the file rather than by the owner: state
goes to ``needs-owner`` (ledger note ``re-opened in file``), the old answer moves to
``extra["previous_answer"]``, the line is appended to ``body`` as
``[re-opened <date>] <line>`` and the line's fields replace the old ones.

Kind: ``approval`` when the ask (title) or the ``proposed:`` text contains a card
word, else ``ask``. v0.18.0, only while ``waker.proactive.enabled`` (``proactive=True``; off, nothing below changes):
a ``class:`` field (``extra.line_class``, canonical) gates too when it names a class other than ``other`` or a
voice-approvable one, never loosening a keyword class; and a re-import of an open (needs-owner) line refreshes its
title, kind, class and line fields. Status notes are not scanned. Matching is a case-insensitive
substring test; classes are tried in order and the first match wins; ``klass`` is the
class name. The table is config ``card_classes`` (``cfg.surface``, spec G2), which
replaces this generic default:

    listing   listing, submit, publish, go-live
    pricing   price, pricing
    money     refund, payment, "pay ", invoice
    customer  customer
    legal     legal, contract, signature, "sign "
    identity  identity, credential, password
    config    config, connector

While ``waker.proactive.enabled``, ``config.queue_surface`` adds ``release``, more ``money`` words and
``customer-text`` to whichever table is in force (``config.PROACTIVE_CLASS_WORDS``).
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from dragonos.cards import _canonical_class, voice_class_ok
from dragonos.config import DEFAULT_SURFACE, Surface
from dragonos.rubric import parse_done_when
from dragonos.store.items import Item, Option
from dragonos.store.projects import path_key, pure_path
from dragonos.store.store import Store

SOURCE = "decision-queue"
LEDGER_BY = "adapter:decision-queue"

# v0.15.1: one lowercase letter may follow the number (``BIK-014r``, a revised item); it stays part of the id
LINE_RE = re.compile(r"^(?P<id>[A-Z]{2,6}-\d+[a-z]?) · (?P<rest>.+)$")
_SECTION_RE = re.compile(r"^## (Open|Resolved)\b")
_HEADING_RE = re.compile(r"^#{1,6} ")
_SPLIT_RE = re.compile(r" · (?=proposed:|by:|if silent:|nonce:|context:|delivered:|done when:|status|\*\*)")
# v0.18.0, only while waker.proactive is on (``proactive=True``): ``class:`` is a field too
_SPLIT_RE_CLASS = re.compile(r" · (?=proposed:|by:|if silent:|nonce:|context:|delivered:|done when:|class:|status|"
                             r"\*\*)")
_KEYS = {"proposed:": "proposed", "by:": "by", "if silent:": "if_silent",
         "nonce:": "nonce", "context:": "context", "delivered:": "delivered",
         "done when:": "rubric"}   # v0.12.0 D3: "done when: a; b" -> extra.rubric (rubric.parse_done_when)
_KEYS_CLASS = {**_KEYS, "class:": "line_class"}   # v0.18.0: the line's own class, canonical
LINE_FIELDS = ("proposed", "by", "if_silent", "nonce", "context", "delivered", "notes", "rubric", "line_class")
# v0.12.0 (spec G2): the generic default table, kept importable for one release; the owner's table is
# config ``card_classes`` and callers that hold a Config pass ``cfg.surface``.
CARD_CLASSES: tuple[tuple[str, tuple[str, ...]], ...] = DEFAULT_SURFACE.card_classes
_STATE = {"Open": "needs-owner", "Resolved": "done"}


def _open_options() -> list[Option]:
    return [Option("yes", "Approve proposed", True), Option("no", "Reject"), Option("hold", "Hold")]


def card_class(*texts: str, surface: Surface = DEFAULT_SURFACE) -> str | None:
    """The first card class of ``surface.card_classes`` whose words occur in ``texts``, or None."""
    haystack = "\n".join(texts).lower()
    for name, words in surface.card_classes:
        if any(w in haystack for w in words):
            return name
    return None


def repeated_fields(rest: str) -> list[str]:
    """The field names (``class:``, ``if silent:`` ...) a line's text after its id carries more than once."""
    _title, *segments = _SPLIT_RE_CLASS.split(rest)
    seen: dict[str, int] = {}
    for seg in segments:
        for prefix in _KEYS_CLASS:
            if seg.startswith(prefix):
                seen[prefix] = seen.get(prefix, 0) + 1
                break
    return sorted(k for k, n in seen.items() if n > 1)


def line_class(title: str, extra: dict, surface: Surface = DEFAULT_SURFACE) -> str | None:
    """The card class of a line: the keyword class (``card_class``) first; else the line's own ``class:`` field when
    it names anything but ``other`` or a voice-approvable class (v0.18.0: an explicit class can only make a card
    stricter, never looser); else None."""
    card = card_class(title, extra.get("proposed", ""), surface=surface)
    if card:
        return card
    own = extra.get("line_class")
    return own if isinstance(own, str) and own and own != "other" and not voice_class_ok(own) else None


def line_hash(line: str) -> str:
    """A short digest of one queue line (v0.18.0: the waker binds a pinned card to the line it pinned)."""
    return hashlib.sha256(line.rstrip("\r").encode("utf-8")).hexdigest()[:16]


def current_line(item: Item) -> str:
    """The queue line ``item`` holds now: its latest original, re-import or re-open line."""
    return _latest_line(item.body or "")


def _item_id(queue_id: str, source_path: str) -> str:
    digest = hashlib.sha1(Path(source_path).as_posix().encode("utf-8")).hexdigest()[:8]
    return f"{queue_id}@{digest}"


def _sections(lines: list[str]):
    """Yield (index, section, line) for lines inside ``## Open`` / ``## Resolved``.

    ``line`` has any trailing ``\\r`` removed; ``index`` points into ``lines``.
    """
    section = None
    for i, raw in enumerate(lines):
        line = raw.rstrip("\r")
        m = _SECTION_RE.match(line)
        if m:
            section = m.group(1)
            continue
        if _HEADING_RE.match(line):
            section = None
            continue
        if section:
            yield i, section, line


def _fields(rest: str, *, own_class: bool = False) -> tuple[str, dict]:
    title, *segments = (_SPLIT_RE_CLASS if own_class else _SPLIT_RE).split(rest)
    extra: dict = {}
    notes: list[str] = []
    for seg in segments:
        for prefix, key in (_KEYS_CLASS if own_class else _KEYS).items():
            if seg.startswith(prefix):
                value = seg[len(prefix):].strip()
                if key == "rubric":
                    value = parse_done_when(value)
                    if not value:
                        break   # an empty "done when:" gives no rubric
                if key == "line_class":
                    value = _canonical_class(value)
                    if not value:
                        break
                extra[key] = value
                break
        else:
            notes.append(seg)
    extra["notes"] = notes
    return title.strip(), extra


def _parse_line(line: str, section: str, source_path: str,
                project: str | None, id_key: str | None = None,
                surface: Surface = DEFAULT_SURFACE, proactive: bool = False) -> Item | None:
    m = LINE_RE.match(line)
    if not m:
        return None
    queue_id = m.group("id")
    title, extra = _fields(m.group("rest"), own_class=proactive)
    card = line_class(title, extra, surface) if proactive else card_class(title, extra.get("proposed", ""),
                                                                           surface=surface)
    state = _STATE[section]
    return Item(
        id=_item_id(queue_id, source_path if id_key is None else id_key),
        kind="approval" if card else "ask",
        state=state,
        title=title,
        body=line,
        project=project,
        source=SOURCE,
        source_path=source_path,
        klass=card,
        options=_open_options() if state == "needs-owner" else [],
        extra={"queue_id": queue_id, **extra},
    )


def parse(text: str, *, source_path: str, project: str | None = None,
          id_key: str | None = None, surface: Surface = DEFAULT_SURFACE, proactive: bool = False) -> list[Item]:
    """``id_key`` (default ``source_path``) is the string the item ids hash; ``surface`` gives the card
    classes; ``proactive`` (v0.18.0, ``waker.proactive.enabled``) reads the ``class:`` field."""
    found: dict[str, Item] = {}
    for _, section, line in _sections(text.split("\n")):
        item = _parse_line(line, section, source_path, project, id_key, surface, proactive)
        if item is None:
            continue
        qid = item.extra["queue_id"]
        if qid not in found or (section == "Open" and found[qid].state != "needs-owner"):
            found[qid] = item
    return list(found.values())


def _today() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%d")


def _read_raw(path: Path) -> str:
    """Read utf-8 text with line endings untouched (``\\r\\n`` stays ``\\r\\n``)."""
    with open(path, encoding="utf-8", newline="") as f:
        return f.read()


def _write_atomic(path: Path, text: str) -> None:
    fd = tempfile.NamedTemporaryFile("w", encoding="utf-8", newline="", dir=path.parent,
                                     prefix=f".{path.name}.", suffix=".tmp", delete=False)
    try:
        with fd:
            fd.write(text)
        os.replace(fd.name, path)
    except BaseException:
        Path(fd.name).unlink(missing_ok=True)
        raise


def _existing(store: Store, source_path: str, project: str | None = None, *,
              legacy: str | None = None) -> dict[str, Item]:
    """Queue items of one file by queue id. A project-relative ``source_path`` matches
    by ``(project, source_path)``; an absolute one by the path alone. ``legacy`` (the
    file's absolute path) also matches items imported before ``source_path`` became
    relative; a relative match wins over a legacy one."""
    relative = not _is_absolute(source_path)
    found: dict[str, Item] = {}
    old: dict[str, Item] = {}
    for i in store.list_items():
        if i.source != SOURCE:
            continue
        if i.source_path == source_path and (not relative or i.project == project):
            found[i.extra.get("queue_id")] = i
        elif legacy is not None and i.source_path == legacy:
            old[i.extra.get("queue_id")] = i
    return {**old, **found}


_BODY_MARK_RE = re.compile(r"\n\n\[(re-import|re-opened|orchestrator) \d{4}-\d{2}-\d{2}\] ")


def _latest_line(body: str) -> str:
    """The most recent file line recorded in ``body`` (original, re-import or re-open).
    ``[orchestrator <date>]`` notes are not file lines and are skipped."""
    parts = _BODY_MARK_RE.split(body)   # [first, kind, segment, kind, segment, ...]
    for i in range(len(parts) - 2, 0, -2):
        if parts[i] != "orchestrator":
            return parts[i + 1]
    return parts[0]


def _owner_closed(item: Item) -> bool:
    """Closed by the owner (desk or CLI), as opposed to closed in the file.

    ``done`` needs an answer with a real ``option_id``; ``dropped`` always counts
    (only the owner drops). ``resolved-in-file`` answers were made in the file.
    """
    if item.state == "dropped":
        return True
    if item.state != "done":
        return False
    option = (item.answer or {}).get("option_id")
    return isinstance(option, str) and bool(option.strip()) and option != "resolved-in-file"


def _reopens(current: Item, parsed: Item) -> bool:
    """A closed store item whose queue id is back under ``## Open`` as a new ask."""
    if current.state not in ("done", "dropped") or parsed.state != "needs-owner":
        return False
    if current.extra.get("projected"):
        return True  # its line already left ## Open; a line there now is a new ask
    if parsed.extra.get("nonce") != current.extra.get("nonce"):
        return True
    return not _owner_closed(current)  # closed in the file, now open in the file again


def _reopen(store: Store, current: Item, parsed: Item) -> None:
    current.extra["previous_answer"] = current.answer
    current.answer = None
    current.extra.pop("projected", None)
    current.extra.pop("card", None)   # a polished card described the old ask (Plan 5c C1)
    for key in LINE_FIELDS:
        current.extra.pop(key, None)
        if key in parsed.extra:
            current.extra[key] = parsed.extra[key]
    current.title, current.kind, current.klass = parsed.title, parsed.kind, parsed.klass
    current.options = parsed.options
    current.body += f"\n\n[re-opened {_today()}] {parsed.body}"
    store.save(current)
    store.transition(current.id, "needs-owner", by=LEDGER_BY, note="re-opened in file")


def _canonical(path: Path | str) -> str:
    return Path(path).resolve().as_posix()


def _is_absolute(source_path: str) -> bool:
    return pure_path(source_path).is_absolute()


def _relative(path: Path | str, base: Path | str) -> str:
    """``path`` relative to ``base`` (both resolved), POSIX: a project-relative source."""
    return Path(path).resolve().relative_to(Path(base).resolve()).as_posix()


def _project_at(store: Store, base: Path | str) -> str | None:
    """Slug of the store project whose ``path`` or a ``paths`` value is ``base``."""
    key = path_key(base)
    for project in store.list_projects():
        roots = (project.path, *(project.paths or {}).values())
        if any(root and path_key(root) == key for root in roots):
            return project.slug
    return None


def _get(store: Store, item_id: str) -> Item | None:
    try:
        return store.get(item_id)
    except KeyError:
        return None


def owning_project(store: Store, path: Path | str) -> str | None:
    """Slug of the store project whose path is the longest prefix of ``path``."""
    key = path_key(path)
    best: tuple[int, str] | None = None
    for project in store.list_projects():
        root = path_key(project.path)
        if key == root or key.startswith(root.rstrip("/") + "/"):
            if best is None or len(root) > best[0]:
                best = (len(root), project.slug)
    return best[1] if best else None


def import_file(store: Store, path: Path, *, project: str | None = None,
                base: Path | None = None, surface: Surface = DEFAULT_SURFACE,
                proactive: bool = False) -> tuple[int, int]:
    """Import every queue line of one file. Returns ``(new, updated)``.

    ``project`` is the owning project's slug; when omitted it is the store
    project whose path is the longest prefix of the file's path (or None).
    With ``base`` (the project's directory on this host) ``source_path`` is the
    file's path relative to it, items match by ``(project, source_path)`` (and,
    for items imported before, by the absolute path) and new ids hash
    ``<project>/<source_path>``, so the same file in another clone keeps its ids.
    Never changes an existing item's state or answer, except for the
    resolved-in-file and re-opened cases described in the module docstring.
    ``surface`` (``cfg.surface``) gives the card classes of new and re-opened lines. ``proactive`` (v0.18.0,
    ``waker.proactive.enabled``; off = exactly as before) reads the ``class:`` field and makes a re-import of an
    open line refresh its title, kind, class and line fields.
    """
    absolute = _canonical(path)
    if base is None:
        source_path, id_key, legacy = absolute, None, None
        if project is None:
            project = owning_project(store, absolute)
    else:
        source_path, legacy = _relative(path, base), absolute
        if project is None:
            project = _project_at(store, base) or owning_project(store, absolute)
        id_key = f"{project}/{source_path}"
    existing = _existing(store, source_path, project, legacy=legacy)
    new = updated = 0
    for parsed in parse(_read_raw(Path(path)), source_path=source_path, project=project,
                        id_key=id_key, surface=surface, proactive=proactive):
        current = existing.get(parsed.extra["queue_id"]) or _get(store, parsed.id)
        if current is None:
            store.save(parsed)
            new += 1
            continue
        if project is not None and current.project != project:
            current.project = project  # pre-slug imports stored the directory name
            store.save(current)
        if parsed.state == "done":
            if current.state == "needs-owner":
                current.body += f"\n\n[resolved-in-file {_today()}] {parsed.body}"
                store.save(current)
                store.transition(current.id, "done", by=LEDGER_BY, note="resolved in file",
                                 answer={"option_id": "resolved-in-file"})
                updated += 1
            continue  # otherwise the store's copy stands
        if _reopens(current, parsed):
            _reopen(store, current, parsed)
            updated += 1
            continue
        if parsed.body == _latest_line(current.body):
            continue
        if (parsed.title != current.title
                or parsed.extra.get("proposed") != current.extra.get("proposed")):
            current.extra.pop("card", None)   # the ask changed under its polished card (C1)
        current.body += f"\n\n[re-import {_today()}] {parsed.body}"
        current.extra["notes"] = parsed.extra["notes"]
        if proactive and current.state == "needs-owner":
            # v0.18.0: an open card shows the line as it is now: title, kind, class and the line's fields follow the
            # file (the desk's expect_updated and confirm digest refuse an answer to the version before)
            current.title, current.kind, current.klass = parsed.title, parsed.kind, parsed.klass
            for key in ("proposed", "by", "if_silent", "context", "delivered", "line_class"):
                current.extra.pop(key, None)
                if key in parsed.extra:
                    current.extra[key] = parsed.extra[key]
        if "rubric" in parsed.extra and not current.extra.get("rubric"):
            current.extra["rubric"] = parsed.extra["rubric"]   # a rubric is set once; grades stay
        if current.state == "needs-owner":  # not answered yet: follow the file's nonce
            current.extra["nonce"] = parsed.extra.get("nonce")
            if current.extra["nonce"] is None:
                del current.extra["nonce"]
        store.save(current)
        store.transition(current.id, current.state, by=LEDGER_BY, note="re-import")
        updated += 1
    return new, updated


@dataclass
class Projection:
    """What one projection did: queue ids moved, the branch of the repo it wrote in,
    and owner-closed queue ids it could not write (id -> ``"nonce changed"`` or
    ``"not under ## Open"``), marked missed on ``skipped_date``."""
    moved: list[str] = field(default_factory=list)
    branch: str | None = None
    skipped: dict[str, str] = field(default_factory=dict)
    skipped_date: str = ""

    @property
    def count(self) -> int:
        return len(self.moved)


def repo_branch(path: Path | str) -> str | None:
    """Branch checked out in the git working tree holding ``path``.

    Walks up to the nearest ``.git`` (a directory, or a worktree's ``gitdir:``
    file) and reads ``HEAD``. ``detached at <sha7>`` for a detached HEAD; None
    when ``path`` is not in a repo or ``HEAD`` cannot be read.
    """
    start = Path(path).resolve()
    for directory in (start.parent, *start.parent.parents):
        dotgit = directory / ".git"
        try:
            if dotgit.is_dir():
                head = dotgit / "HEAD"
            elif dotgit.is_file():
                text = dotgit.read_text(encoding="utf-8").strip()
                if not text.startswith("gitdir:"):
                    return None
                head = (directory / text[len("gitdir:"):].strip()) / "HEAD"
            else:
                continue
            ref = head.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            return None
        if ref.startswith("ref: refs/heads/"):
            return ref[len("ref: refs/heads/"):]
        if ref.startswith("ref: "):
            return ref[len("ref: "):]
        return f"detached at {ref[:7]}" if ref else None
    return None


def project_file(store: Store, path: Path) -> int:
    """``project_file_detail(store, path).count``: the number of lines moved."""
    return project_file_detail(store, path).count


def project_file_detail(store: Store, path: Path, *, base: Path | None = None,
                        project: str | None = None) -> Projection:
    """Move closed items' lines from ``## Open`` to the top of ``## Resolved``.

    Lines are matched by queue id at line start, never by text. Every other byte of
    the file is kept, including its line endings. The edit lands in the local working
    tree only (nothing is committed or pushed); ``branch`` says which branch that is.
    With ``base`` the file's items are found as ``import_file`` finds them (``project``
    defaults to the store project whose directory is ``base``).
    """
    path = Path(path)
    result = Projection(branch=repo_branch(path))
    if base is None:
        existing = _existing(store, _canonical(path))
    else:
        if project is None:
            project = _project_at(store, base) or owning_project(store, path)
        existing = _existing(store, _relative(path, base), project, legacy=_canonical(path))
    closed = {qid: i for qid, i in existing.items()
              if _owner_closed(i) and not i.extra.get("projected")}
    text = _read_raw(path)
    nl = "\r\n" if "\r\n" in text else "\n"
    # (content, terminator) pairs; only the last pair may have an empty terminator
    pieces = text.split("\n")
    rows = [[p[:-1], "\r\n"] if p.endswith("\r") else [p, "\n"] for p in pieces[:-1]]
    if pieces[-1]:
        rows.append([pieces[-1], ""])
    unterminated = bool(rows) and rows[-1][1] == ""
    moved: list[list[str]] = []
    done: list[tuple[Item, str | None]] = []
    drop: set[int] = set()
    nonce_changed: set[str] = set()
    for idx, section, line in _sections([r[0] for r in rows]):
        m = LINE_RE.match(line)
        if section != "Open" or not m or m.group("id") not in closed:
            continue
        nonce = _fields(m.group("rest"))[1].get("nonce")
        if nonce != closed[m.group("id")].extra.get("nonce"):
            nonce_changed.add(m.group("id"))
            continue  # the line changed since the owner answered; import re-opens it
        item = closed.pop(m.group("id"))
        done.append((item, nonce))
        answer = item.answer or {}
        option = _one_line(answer.get("option_id")
                           or ("dropped" if item.state == "dropped" else ""))
        text_ = _one_line(answer.get("text") or "")
        reply = f"{option} — {text_}" if text_ else option
        moved.append([f"{line} · resolved: {_today()} · answer: {reply} · via: dragonos", nl])
        drop.add(idx)
    if closed:
        result.skipped_date = _today()
        for qid, item in closed.items():
            item.extra["projected"] = {"missed": result.skipped_date}
            store.save(item)
            result.skipped[qid] = "nonce changed" if qid in nonce_changed else "not under ## Open"
    if not moved:
        return result
    rows = [r for i, r in enumerate(rows) if i not in drop]
    heading = next((i for i, (content, _) in enumerate(rows)
                    if (m := _SECTION_RE.match(content)) and m.group(1) == "Resolved"), None)
    if heading is None:
        rows += [["", nl], ["## Resolved", nl], *moved]
    else:
        at = heading + 1
        while at < len(rows) and rows[at][0] == "":
            at += 1  # keep the blank line(s) under the heading above the items
        rows[at:at] = moved
    for row in rows[:-1]:
        if row[1] == "":  # the old unterminated last line is no longer last
            row[1] = nl
    if unterminated and any(rows[-1] is r for r in moved):
        rows[-1][1] = ""  # keep the file's "no final newline" shape
    _write_atomic(path, "".join(c + t for c, t in rows))
    for item, nonce in done:
        item.extra["projected"] = {"date": _today(), "nonce": nonce}
        store.save(item)
        result.moved.append(item.extra["queue_id"])
    return result


def _one_line(value: str) -> str:
    """Make answer text safe to embed in one queue line."""
    return re.sub(r"[\r\n\u2028\u2029\x85]+", " ", str(value)).replace(" · ", " ; ")
