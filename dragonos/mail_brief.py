"""The nightly mail brief as a notice (Hubs build Phase 7b, spec §12; config ``mail``, off by default).

gmail-nightly writes ``logs/gmail/brief-<date>.json`` in mail-routine each night (``gmail/brief-schema.md``). Each
import reads the clone ``mail.repo_dir``: the files matching ``mail.brief_glob`` whose name is exactly
``brief-YYYY-MM-DD.json`` (an ``.invalid.json`` never counts), newest first, from the newest one already filed on.
Each brief goes through the vendored ``check_brief`` rules (``gmail_check_brief.check``); one that fails is skipped
and reported as an import error line (``error: mail: ...``, on ``/api/status`` and in ``dragonos import``). The
newest brief that passes becomes one notice beside the Morning brief: a ``flag`` with one recommended ``Seen``
option (``notices.is_notice``: never pushed, never counted, never on the TV), source ``mail-brief``, id ``MAIL-<date>``,
``extra.mail_brief_date`` and the brief itself in ``extra.mail_brief``. The card shows it through
``mailview.brief_view`` (sections, the brief's fold, Gmail links per row). A newer brief closes the older live notice
(``done``, by ``adapter:mail-brief``), as the Morning brief card does; a notice the owner closed is never re-filed,
and a brief re-written the same day refreshes its live notice. Briefs older than the newest filed one are never
filed (enabling the import on a clone with a long history files one notice, not one per night).

Not here (later): counting the rows the owner opens and a "less like this" control (§12) need a click route; the
rows keep the brief's stable ids for that. "Summarize less / more" buttons are not built either.
"""
from __future__ import annotations

import datetime as _dt
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from dragonos import clock
from dragonos.adapters import gmail_check_brief as check
from dragonos.adapters.gmail_queue import SWITCHED_OFF
from dragonos.mailview import brief_text, brief_title, brief_view
from dragonos.store.items import Item, Option
from dragonos.store.store import Conflict, Store

SOURCE = "mail-brief"
PREFIX = "MAIL"   # the notice of one brief date is MAIL-<date>: one key, so two importers never file two
BY = "adapter:mail-brief"
DATE_KEY = "mail_brief_date"
DATA_KEY = "mail_brief"
LIVE = ("open", "needs-owner", "in-progress", "blocked")
SEEN = Option("seen", "Seen", recommended=True)
NAME_RE = re.compile(r"brief-(\d{4}-\d{2}-\d{2})\.json")


@dataclass
class BriefResult:
    new: int = 0
    updated: int = 0
    closed: int = 0
    problems: list[str] = field(default_factory=list)


def inside(path: Path, root: Path) -> bool:
    """``path`` is a regular file that is no symlink and, resolved, still lies inside ``root`` (a symlinked folder
    on the way out of the clone does not count)."""
    try:
        return (not path.is_symlink() and path.is_file()
                and path.resolve().is_relative_to(root.resolve()))
    except OSError:
        return False


def brief_files(repo_dir: Path, pattern: str) -> list[tuple[str, Path]]:
    """``(date, path)`` of every canonical brief file under ``repo_dir`` matching ``pattern``, oldest first; a
    symlink, or a file reached through one out of the clone, never counts."""
    found = []
    for path in repo_dir.glob(pattern):
        m = NAME_RE.fullmatch(path.name)
        if m and inside(path, repo_dir):
            found.append((m.group(1), path))
    return sorted(found)


def _today() -> str:
    """The local today (``clock``: config ``timezone``)."""
    return clock.local_today()


def notices(store: Store) -> list[Item]:
    return [it for it in store.items_with_extra(DATE_KEY) if it.source == SOURCE]


def _load(path: Path) -> tuple[dict | None, list[str]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return None, [f"cannot read JSON: {e}"]
    errs = check.check(data, path.name)
    return (data, []) if not errs else (None, errs)


def notice_id(date: str) -> str:
    return f"{PREFIX}-{date}"


def _file(store: Store, date: str, data: dict, rel: str, result: BriefResult) -> None:
    view = brief_view(data)
    title, body = brief_title(view), brief_text(view)
    for it in notices(store):
        if it.extra.get(DATE_KEY) != date and it.state in LIVE and str(it.extra.get(DATE_KEY, "")) < date:
            try:
                store.transition(it.id, "done", by=BY, note=f"replaced by the {date} mail brief",
                                 expect_state=it.state)
                result.closed += 1
            except (Conflict, KeyError):
                pass
    with store.write():   # one write transaction: a second importer (dragonos import beside serve) waits, then sees it
        try:
            today = store.get(notice_id(date))
        except KeyError:
            today = None
        if today is not None:
            if today.state == "dropped" and today.extra.get(SWITCHED_OFF):
                # dropped when mail was switched off (not the owner's Seen): it comes back with mail on again
                today.title, today.body = title, body
                today.extra[DATA_KEY] = data
                today.extra["source_file"] = rel
                today.extra.pop(SWITCHED_OFF, None)
                store.save(today)
                store.transition(today.id, "needs-owner", by=BY, note="mail import is on again",
                                 expect_state="dropped")
                result.updated += 1
                return
            if today.state in LIVE and (today.extra.get(DATA_KEY) != data or today.title != title
                                        or today.body != body):
                today.title, today.body = title, body
                today.extra[DATA_KEY] = data
                today.extra["source_file"] = rel
                store.save(today)
                result.updated += 1
            return   # a notice the owner closed (Seen) is never filed again
        item = Item(id=notice_id(date), kind="flag", state="needs-owner", title=title, body=body, source=SOURCE,
                    options=[SEEN], extra={DATE_KEY: date, "source_file": rel, DATA_KEY: data})
        store.save(item)
        result.new += 1


def import_briefs(store: Store, repo_dir: Path, pattern: str) -> BriefResult:
    """File or refresh the notice for the newest brief that passes the checker (see the module docstring). A brief
    dated more than one day after the local today is skipped with an error line (one day of slack: the brief may be
    stamped in UTC). Error lines never echo the brief's text (they reach
    ``/api/status``): the file and a fixed reason."""
    result = BriefResult()
    filed = [str(it.extra.get(DATE_KEY, "")) for it in notices(store)]
    since = max(filed) if filed else ""
    today = _today()
    # one day of slack: the brief may be stamped in UTC, a day ahead of the box's local date for a few hours
    latest = (_dt.date.fromisoformat(today) + _dt.timedelta(days=1)).isoformat()
    for date, path in reversed(brief_files(repo_dir, pattern)):
        if date < since:
            break
        rel = path.relative_to(repo_dir).as_posix()
        if date > latest:
            result.problems.append(f"{rel}: skipped, dated more than a day after today ({today})")
            continue
        data, errs = _load(path)
        if data is None:
            result.problems.append(f"{rel}: skipped, fails the brief checker ({len(errs)} problem"
                                   f"{'' if len(errs) == 1 else 's'}; run scripts/check_brief.py in mail-routine)")
            continue
        _file(store, date, data, rel, result)
        break
    return result
