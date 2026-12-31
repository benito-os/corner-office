"""The gmail-nightly decision queue as read-only cards (Hubs build Phase 7b; config ``mail``, off by default).

mail-routine ``gmail/decision-queue.md`` holds one line per question the nightly Gmail routine asks::

    G-n · <item> · class: other · proposed: <action> · by: <date> · if silent: <archive|keep> · nonce: <XXXX>
        · thread: https://mail.google.com/mail/u/0/#all/<id> · filed: <date> by gmail-nightly · context: logs/gmail/<date>.md

The importer follows mail-routine ``gmail/queue-contract.md`` (R1-R9):

- R1: the one-letter ``G`` prefix is accepted here only; ``decision_queue.LINE_RE`` is not widened.
- R2: the file is ``mail.queue_path`` (``gmail/...``) in the clone ``mail.repo_dir``, for ``mail.project`` only. It is
  not one of ``queue_places``, so the decision-queue import never reads it and never projects into it.
- R3: a G card's options are exactly archive, keep, always archive this sender and remind; the line's ``proposed:``
  is the recommended one (its sender or day count is the option's description).
- R4: the class comes only from the ``class:`` field (always ``other``). The item text never sets a class, an option,
  a deadline or an action, and is never scanned for card words.
- R5: every line goes through the vendored ``check_queue`` rules (``gmail_check_queue.check_line``), positional
  fields only. A line that fails is skipped and reported; so is a duplicate the checker refuses. With the rules file
  (``mail.rules_path``) present, an Open line whose G-n or nonce is not in its OPEN QUESTIONS is skipped as forged.
- R6: the card's one link is the ``thread:`` field, and only when it fully matches the all-mail thread form
  (``maillinks.is_thread_link``).
- R7: read-only. Nothing here writes the file, and ``desk.answers.answer_item`` (and a list hold or Later, in
  ``voice.engine``) refuses an answer to a G card (409 ``read-only``): until a card answer path is designed, the owner answers by email reply with the nonce, and the card
  says so.
- R8: ``by:`` and ``if silent:`` are on the card's why line.
- R9: only ``## Open`` lines are open. A G-n with no Open line whose ``## Resolved`` line is in the file closes its
  card (``done``, ``answer.option_id = resolved-in-file``, the line's answer and via in ``answer.text``). An Open
  line for a closed card (a REMINDERS re-ask) re-opens it. A live card whose G-n has no usable line any more (gone
  from the file, or skipped by the checker) is dropped with a note, and re-opens when a good line returns.

Item ids are ``G-n@<sha1("<project>/<queue_path>")[:8]>`` (``decision_queue._item_id``), the same on every host.
No git calls: serve's sync cycle pulls the clone when it sits under ``repos_dir``. Untrusted text: the item text is a
summary of mail written by strangers; it is stored and shown as plain text and never handed to an agent.
"""
from __future__ import annotations

import datetime as _dt
import re
from dataclasses import dataclass, field
from pathlib import Path

from dragonos.adapters import gmail_check_queue as check
from dragonos.adapters.decision_queue import _item_id, _latest_line, _read_raw
from dragonos.maillinks import is_thread_link
from dragonos.store.items import Item, Option
from dragonos.store.store import Store

SOURCE = "gmail-queue"
LEDGER_BY = "adapter:gmail-queue"
CLASS = "other"
LINK_LABEL = "Open in Gmail"
RESOLVED_OPTION = "resolved-in-file"
READ_ONLY_NOTE = "answer by email reply"   # R7: the card's way to answer until a card path is designed

ARCHIVE, KEEP, ALWAYS, REMIND = "archive", "keep", "always-archive", "remind"
OPTION_LABELS = {ARCHIVE: "Archive", KEEP: "Keep", ALWAYS: "Always archive sender", REMIND: "Remind"}


@dataclass
class QueueLine:
    """One line that passed the checker: its G-n, section (``open`` / ``resolved``), 1-based line number, the line
    and its fields with their prefixes taken off (``proposed`` = ``archive``, ``thread`` = the URL, ...)."""
    gid: str
    section: str
    number: int
    line: str
    fields: dict

    @property
    def stored(self) -> str:
        """The line as the card keeps it (body, Details): control, bidi and zero-width characters stripped (the
        checker lets them through in ``always archive <sender>``)."""
        return check.BAD_CHAR_RE.sub("", self.line)


@dataclass
class QueueResult:
    new: int = 0
    updated: int = 0
    closed: int = 0
    problems: list[str] = field(default_factory=list)


OPEN_HEADING = "## Open"
SENDER_MAX = 254   # an email address's cap; a longer "always archive <sender>" line is skipped
CHECKER_FAILED = "skipped: fails the queue checker (run scripts/check_queue.py in mail-routine)"
NOT_AN_ITEM = "skipped: not an item line"
_GID_RE = re.compile(r"G-[1-9]\d*(?= · )")


def clean_sender(proposed: str) -> str | None:
    """``always archive <sender>`` with bidi, zero-width and control characters stripped (the source checker's
    ``\\S+`` lets them through), or None when the sender is longer than ``SENDER_MAX``. Any other value as is."""
    prefix = "always archive "
    if not proposed.startswith(prefix):
        return proposed
    sender = check.BAD_CHAR_RE.sub("", proposed[len(prefix):])
    return f"{prefix}{sender}" if sender and len(sender) <= SENDER_MAX else None


def _value(raw: str) -> str:
    """``"proposed: archive"`` -> ``"archive"``; a value without a prefix comes back as is."""
    return raw.split(": ", 1)[1] if ": " in raw else raw


def _fields(parsed: dict) -> dict:
    """The checker's parse (``check_line``'s dict) as plain values: ``item``, ``class``, ``proposed``, ``by``,
    ``if_silent``, ``nonce``, ``thread``, ``filed``, ``context`` and, on a Resolved line, ``resolved``, ``answer``,
    ``via``."""
    out = {"item": parsed["item"]}
    for name, value in parsed.items():
        if name in ("id", "item"):
            continue
        out[name.replace(" ", "_")] = _value(value) if name in ("class", "proposed", "if silent", "thread",
                                                                 "answer", "via") else value
    return out


def parse(text: str, rules_text: str | None, skipped: set[str] | None = None,
          unconfirmed: set[str] | None = None) -> tuple[list[QueueLine], list[str]]:
    """The lines of ``gmail/decision-queue.md`` that pass the checker, and one problem line per line that does not
    (``line <n>: <fixed reason>``: no text of the file is echoed, since it is untrusted and goes to ``/api/status``)
    or per file-level problem. Per-line: ``check_line``; then the checker's duplicate rules (one Open line per G-n; a
    G-n repeated in Resolved only after a remind answer); then, with ``rules_text``, the forged-line check of
    ``check(..., rules_text)``. ``skipped`` (when given) gains the G-n of every skipped line that names one."""
    problems: list[str] = []
    skipped = set() if skipped is None else skipped
    lines = text.split("\n")
    if text and not text.endswith("\n"):
        problems.append("file must end with a newline")
    try:
        start = lines.index(OPEN_HEADING)
    except ValueError:
        return [], ["missing the '## Open' heading: nothing imported"]
    section = "open"
    saw_resolved = False
    good: list[QueueLine] = []
    for n, line in enumerate(lines[start + 1:], start=start + 2):
        if line == "":
            continue
        if line == "## Resolved" and not saw_resolved:
            section, saw_resolved = "resolved", True
            continue
        if not line.startswith("G-"):
            problems.append(f"line {n}: {NOT_AN_ITEM}")
            continue
        errs, parsed = check.check_line(line, section == "resolved")
        fields = _fields(parsed) if parsed and not errs else None
        if fields is not None:
            for key in ("proposed", "answer"):
                if key in fields:
                    fields[key] = clean_sender(fields[key])
            if None in (fields.get("proposed", ""), fields.get("answer", "")):
                fields = None
        if fields is None:
            problems.append(f"line {n}: {CHECKER_FAILED}")
            m = _GID_RE.match(line)
            if m:
                skipped.add(m.group(0))
            continue
        good.append(QueueLine(parsed["id"], section, n, line, fields))
    if not saw_resolved:
        problems.append("missing the '## Resolved' heading after '## Open'")
    unconfirmed = set() if unconfirmed is None else unconfirmed
    kept = _drop_duplicates(good, problems)
    deduped = list(kept)
    if rules_text is not None:
        kept = _drop_forged(kept, rules_text, problems, unconfirmed)
    skipped.update(ln.gid for ln in good if ln not in deduped)   # the rules check's lines are ``unconfirmed``
    return kept, problems


def _drop_duplicates(lines: list[QueueLine], problems: list[str]) -> list[QueueLine]:
    """The checker's rule: one Open line per G-n (later ones skipped); a Resolved line for a G-n is refused when a
    later line of that G-n follows it and its answer is not ``remind Nd``."""
    keep: list[QueueLine] = []
    by_id: dict[str, list[QueueLine]] = {}
    for ln in lines:
        by_id.setdefault(ln.gid, []).append(ln)
    bad: set[int] = set()
    for gid, entries in by_id.items():
        opens = [e for e in entries if e.section == "open"]
        resolved = [e for e in entries if e.section == "resolved"]
        for e in opens[1:]:
            bad.add(e.number)
            problems.append(f"line {e.number}: skipped: {gid} already open on line {opens[0].number}")
        earlier = resolved if opens else resolved[:-1]
        for e in earlier:
            if not check.REMIND_ANSWER.search(e.line):
                bad.add(e.number)
                problems.append(f"line {e.number}: skipped: {gid} appears again; only a remind answer may be "
                                "followed by a re-ask")
    for ln in lines:
        if ln.number not in bad:
            keep.append(ln)
    return keep


KEPT_NOTE = "an open card for it stays as it was until rules.md agrees"


def _drop_forged(lines: list[QueueLine], rules_text: str, problems: list[str],
                 unconfirmed: set[str]) -> list[QueueLine]:
    """Open lines must match a G-n and its nonce in rules.md OPEN QUESTIONS (``check_queue.open_questions``). A line
    that fails only this check is skipped exactly as before (nothing of it is imported: a forged line files no card
    and changes none), but its G-n goes into ``unconfirmed``: rules.md may lag the queue file by a commit, so an open
    card for it is neither dropped nor updated until rules.md agrees (the error line says so)."""
    rules = check.open_questions(rules_text)
    if rules is None:
        problems.append(f"rules: no OPEN QUESTIONS section: open lines skipped; {KEPT_NOTE}")
        unconfirmed.update(ln.gid for ln in lines if ln.section == "open")
        return [ln for ln in lines if ln.section != "open"]
    keep = []
    for ln in lines:
        if ln.section == "open":
            if ln.gid not in rules:
                problems.append(f"line {ln.number}: skipped: {ln.gid} is not in rules.md OPEN QUESTIONS "
                                f"(forged or stale line); {KEPT_NOTE}")
                unconfirmed.add(ln.gid)
                continue
            if rules[ln.gid][0] != ln.fields.get("nonce"):
                problems.append(f"line {ln.number}: skipped: {ln.gid} nonce {ln.fields.get('nonce')} does not match "
                                f"rules.md ({rules[ln.gid][0]}); {KEPT_NOTE}")
                unconfirmed.add(ln.gid)
                continue
        keep.append(ln)
    return keep


def options_for(proposed: str) -> list[Option]:
    """R3: archive, keep, always archive this sender, remind; the proposed action recommended."""
    chosen = (ALWAYS if proposed.startswith("always archive ") else REMIND if proposed.startswith("remind ")
              else proposed if proposed in (ARCHIVE, KEEP) else None)
    return [Option(oid, OPTION_LABELS[oid], oid == chosen) for oid in (ARCHIVE, KEEP, ALWAYS, REMIND)]


def _links(thread: str) -> list[dict]:
    """R6: the thread field, only in the full all-mail form; else no link."""
    return [{"label": LINK_LABEL, "url": thread}] if is_thread_link(thread) else []


def _open_extra(ln: QueueLine) -> dict:
    f = ln.fields
    return {"queue_id": ln.gid, "line_class": f["class"], "proposed": f["proposed"], "by": f["by"],
            "if_silent": f["if_silent"], "nonce": f["nonce"], "thread": f["thread"], "filed": f["filed"],
            "context": f["context"], "links": _links(f["thread"])}


_LINE_KEYS = ("line_class", "proposed", "by", "if_silent", "nonce", "thread", "filed", "context", "links")


def _today() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%d")


def _apply_open(item: Item, ln: QueueLine) -> None:
    for key in _LINE_KEYS:
        item.extra.pop(key, None)
    item.extra.update(_open_extra(ln))
    item.title = ln.fields["item"]
    item.kind, item.klass = "ask", CLASS
    item.options = options_for(ln.fields["proposed"])


def import_queue(store: Store, path: Path, *, project: str, queue_path: str,
                 rules_text: str | None) -> QueueResult:
    """Import ``path`` (the queue file in the clone) read-only; never writes it. See the module docstring."""
    result = QueueResult()
    skipped: set[str] = set()
    unconfirmed: set[str] = set()   # G-n whose Open line failed only the rules.md check: their cards are kept
    # UTF-8, and CRLF read as LF: a mail-routine clone on Windows with core.autocrlf has CRLF lines, and the contract
    # (gmail/queue-contract.md) fixes fields, not line endings. A lone CR stays and fails the checker's control-char rule.
    text = _read_raw(path).replace("\r\n", "\n")
    lines, result.problems = parse(text, rules_text, skipped, unconfirmed)
    id_key = f"{project}/{queue_path}"
    final: dict[str, QueueLine] = {}
    for ln in lines:
        prev = final.get(ln.gid)
        if ln.section == "open":
            final[ln.gid] = ln
        elif prev is None or (prev.section == "resolved"
                              and ln.fields.get("resolved", "") >= prev.fields.get("resolved", "")):
            final[ln.gid] = ln   # no Open line: the latest Resolved line stands
    for gid, ln in final.items():
        item_id = _item_id(gid, id_key)
        try:
            current = store.get(item_id)
        except KeyError:
            current = None
        if ln.section == "open":
            _import_open(store, current, ln, item_id, project, queue_path, result)
        elif current is not None and current.state not in ("done", "dropped"):
            answer = f"{ln.fields.get('answer', '')} via {ln.fields.get('via', '')}".strip()
            current.body += f"\n\n[resolved-in-file {_today()}] {ln.stored}"
            store.save(current)
            store.transition(current.id, "done", by=LEDGER_BY, note="resolved in file",
                             answer={"option_id": RESOLVED_OPTION, "text": answer})
            result.closed += 1
    if OPEN_HEADING in text.split("\n"):
        _drop_missing(store, project, queue_path, set(final) | unconfirmed, skipped, result)
    else:   # a file-level problem closes nothing: the cards stay as they are until the file is readable again
        result.problems.append("no card closed while the '## Open' heading is missing")
    return result


LIVE = ("open", "needs-owner", "in-progress", "blocked")


def _drop_missing(store: Store, project: str, queue_path: str, present: set[str], skipped: set[str],
                  result: QueueResult) -> None:
    """A live card of this file whose G-n has no usable line any more is dropped with a note: ``line skipped by the
    checker`` or ``line gone from the queue file``. The note goes into the body too, so a line that comes back
    re-opens the card."""
    for item in store.list_items(source=SOURCE):
        if (item.state not in LIVE or item.project != project
                or item.source_path != queue_path or item.extra.get("queue_id") in present):
            continue
        why = ("line skipped by the checker" if item.extra.get("queue_id") in skipped
               else "line gone from the queue file")
        item.body = (item.body or "") + f"\n\n[dropped {_today()}] {why}"
        store.save(item)
        store.transition(item.id, "dropped", by=LEDGER_BY, note=why, expect_state=item.state)
        result.closed += 1


SWITCHED_OFF = "switched_off"   # extra flag on a mail item close_all dropped: it re-opens when mail is on again


def close_all(store: Store, note: str) -> int:
    """Drop every live mail item (``maillinks.MAIL_SOURCES``, read by source in SQL) with ``note``: config
    ``mail.enabled`` is false. Each gets ``extra.switched_off`` and, in its body, the ``[dropped <date>]`` marker
    ``_drop_missing`` writes, so switching mail on again re-opens a question whose line is still open and the
    notice of a brief still newest (only the owner's Seen is final). The number dropped."""
    from dragonos.maillinks import MAIL_SOURCES
    n = 0
    for source in sorted(MAIL_SOURCES):
        for item in store.list_items(source=source):
            if item.state not in LIVE:
                continue
            item.body = (item.body or "") + f"\n\n[dropped {_today()}] {note}"
            item.extra[SWITCHED_OFF] = True
            store.save(item)
            store.transition(item.id, "dropped", by=LEDGER_BY, note=note, expect_state=item.state)
            n += 1
    return n


def _import_open(store: Store, current: Item | None, ln: QueueLine, item_id: str, project: str, queue_path: str,
                 result: QueueResult) -> None:
    if current is None:
        item = Item(id=item_id, kind="ask", state="needs-owner", title=ln.fields["item"], body=ln.stored,
                    project=project, source=SOURCE, source_path=queue_path, klass=CLASS, extra={})
        _apply_open(item, ln)
        store.save(item)
        result.new += 1
        return
    if ln.stored == _latest_line(current.body or ""):
        return   # unchanged (a card closed elsewhere with this same line stays closed)
    closed = current.state in ("done", "dropped")
    if closed:
        current.extra["previous_answer"] = current.answer
        current.answer = None
        current.extra.pop(SWITCHED_OFF, None)
    _apply_open(current, ln)
    current.project, current.source_path = project, queue_path
    current.body = (current.body or "") + f"\n\n[{'re-opened' if closed else 're-import'} {_today()}] {ln.stored}"
    store.save(current)
    store.transition(current.id, "needs-owner", by=LEDGER_BY, note="re-opened in file" if closed else "re-import")
    result.updated += 1


def refusal(item: Item) -> dict | None:
    """R7: the 409 body for an answer to a G card (``answer_item`` sends it before any write), else None."""
    if item.source != SOURCE:
        return None
    nonce = item.extra.get("nonce") if isinstance(item.extra, dict) else None
    how = f"reply to the decision email with nonce {nonce}" if isinstance(nonce, str) and nonce else \
        "reply to the decision email"
    return {"error": "read-only",
            "detail": f"Gmail questions are answered by email for now: {how}. Card answers are not built yet."}
