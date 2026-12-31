"""Markdown projections of ``store.db`` (storage design §4.4).

``items/<id>.md`` (``dumps`` of the row, byte-identical to the file engine's output),
``ledger.md`` (one appended line per ledger row, in ``seq`` order, watermark
``meta.projected_seq`` with ``meta.projected_size`` = the bytes of ledger.md it covers)
and ``counters.yml``. The store calls these after COMMIT, outside the write transaction.
They never raise: a failed write (an editor holding the file on Windows) goes into
``store.errors`` and leaves the row dirty or the watermark behind, and ``catch_up``
retries it (on open, and after a later write once the path's 30 s backoff has passed).

The rows are the truth. The only projection bytes read back are ledger.md past
``projected_size`` (lines appended before a crash could advance the watermark) and
counters.yml (to skip a rewrite that would change nothing). ``sweep_edits`` reads item
files only to import the owner's edits (§4.4 edit rules); ``project_item`` reads one only
to protect the owner's bytes before it would overwrite them (a file it never wrote goes to
a ``.conflict-*`` copy; a file only touched since its projection is not an edit).
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import logging
import os
import sys
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path

import yaml

from dragonos.store.items import Item, ItemParseError, dumps, loads
from dragonos.store.store import (RESERVED_ITEM_IDS, ROW_ONLY_SOURCES, SWEEP_REFUSED_SOURCES, _ITEM_ID_RE, Store, _now,
                                  _row_item, _retry, file_sha, replace_with_retry)

GITIGNORE_LINES = ("store.db", "store.db-wal", "store.db-shm", "backups/", "lanes/",
                   "projection.lock", "sessions/")
LOCK_NAME = "projection.lock"
_LOCK_WAIT = 10.0
RETRY_BACKOFF = 30.0   # seconds before an after-commit catch-up retries a failed path
# items/<id>.md.conflict-<YYYYMMDDTHHMMSSZ>: the owner's version kept after a conflict.
# Never deleted by DragonOS; read only to avoid writing a second copy of the same bytes.
CONFLICT_SUFFIX = ".conflict-"
log = logging.getLogger("dragonos.store")


def _monotonic() -> float:
    return time.monotonic()


# -- locking ------------------------------------------------------------------
@contextmanager
def _os_lock(path: Path):
    """An exclusive lock on ``path`` across processes; OSError after 10 s of waiting."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        if sys.platform == "win32":
            import msvcrt

            def take():
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

            def release():
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            def take():
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

            def release():
                fcntl.flock(fd, fcntl.LOCK_UN)
        deadline = time.monotonic() + _LOCK_WAIT
        while True:
            try:
                take()
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)
        try:
            yield
        finally:
            release()
    finally:
        os.close(fd)


@contextmanager
def _projection_lock(store: Store):
    """Serialise projections across threads (RLock) and processes (``projection.lock``),
    so the last file written is always the latest row and ledger lines land once, in
    order. Never taken while holding the SQLite write lock."""
    with store._projection_rlock:
        store._projection_depth += 1
        try:
            if store._projection_depth == 1:
                with _os_lock(store.root / LOCK_NAME):
                    yield
            else:
                yield
        finally:
            store._projection_depth -= 1


# -- errors and backoff -------------------------------------------------------
def _failed(store: Store, path: Path, reason: str) -> None:
    with store._projection_rlock:
        store._projection_errors[path] = f"projection failed: {reason}"
        store._projection_not_before[path] = _monotonic() + RETRY_BACKOFF
        store.errors = [e for e in store.errors if e[0] != path]
        store.errors.append((path, store._projection_errors[path]))


def _ok(store: Store, path: Path) -> None:
    with store._projection_rlock:
        store._projection_not_before.pop(path, None)
        if store._projection_errors.pop(path, None) is not None:
            store.errors = [e for e in store.errors if e[0] != path]


def _due(store: Store, path: Path, force: bool) -> bool:
    if force:
        return True
    return _monotonic() >= store._projection_not_before.get(path, 0.0)


def _write_atomic(path: Path, text: str) -> None:
    fd = tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", newline="\n", dir=path.parent, suffix=".tmp", delete=False)
    try:
        with fd:
            fd.write(text)
        replace_with_retry(fd.name, path)
    except BaseException:
        Path(fd.name).unlink(missing_ok=True)
        raise


# -- projections --------------------------------------------------------------
def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _recorded_digest(row) -> str | None:
    """The sha256 recorded with the row's (mtime, size) pair, or None when there is none
    or it belongs to another pair (a writer that did not keep ``file_sha`` up to date)."""
    stamp = row["file_sha"]
    if not stamp or row["file_mtime_ns"] is None:
        return None
    mtime, size, digest = stamp.split(":", 2)
    if (int(mtime), int(size)) != (row["file_mtime_ns"], row["file_size"]):
        return None
    return digest


def _read_stable(path: Path) -> tuple[os.stat_result, bytes]:
    """The file's bytes and the stat they belong to (re-read when a save lands between)."""
    for _ in range(3):
        st = os.stat(path)
        data = _retry(path.read_bytes)
        after = os.stat(path)
        if (st.st_mtime_ns, st.st_size) == (after.st_mtime_ns, after.st_size):
            return after, data
    return after, data


def _record(conn, item_id: str, st: os.stat_result, data: bytes, *,
            projected: bool) -> None:
    """Record the (mtime, size, sha) of item file bytes the store has dealt with: bytes it
    projected (``projected_at`` set), or bytes it handled (imported, or kept as a
    ``.conflict-*`` copy) without projecting yet (``projected_at`` untouched, so a dirty
    row stays dirty for ``catch_up``)."""
    stamp = file_sha(st.st_mtime_ns, st.st_size, data)
    if projected:
        conn.execute("UPDATE items SET file_mtime_ns = ?, file_size = ?, file_sha = ?, "
                     "projected_at = ? WHERE id = ?",
                     (st.st_mtime_ns, st.st_size, stamp, _now(), item_id))
    else:
        conn.execute("UPDATE items SET file_mtime_ns = ?, file_size = ?, file_sha = ? "
                     "WHERE id = ?", (st.st_mtime_ns, st.st_size, stamp, item_id))


def _owner_edited(path: Path, row) -> bool:
    """The file's (mtime, size) differs from the pair recorded at its last projection and
    its bytes differ from the ones recorded with that pair: the owner saved it since. A
    touch (same bytes, new mtime) is not an edit. A row never projected has no pair."""
    if row["file_mtime_ns"] is None:
        return False
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return False
    if (st.st_mtime_ns, st.st_size) == (row["file_mtime_ns"], row["file_size"]):
        return False
    digest = _recorded_digest(row)
    if digest is None:
        return True
    try:
        return _digest(_retry(path.read_bytes)) != digest
    except OSError:
        return True


def _existing_copy(path: Path, raw: bytes) -> Path | None:
    """A ``.conflict-*`` copy of ``path`` already holding exactly ``raw`` (an earlier
    attempt made the copy, then failed before its ledger note committed)."""
    prefix = path.name + CONFLICT_SUFFIX
    for other in sorted(path.parent.iterdir()):
        if not other.name.startswith(prefix):
            continue
        try:
            if other.stat().st_size == len(raw) and other.read_bytes() == raw:
                return other
        except OSError:
            continue
    return None


def _keep_conflict(store: Store, path: Path, raw: bytes, st: os.stat_result,
                   item_id: str) -> Path:
    """Keep the owner's bytes as ``<id>.md.conflict-<stamp>`` (once), then ledger the
    conflict and record the handled file's stat in one transaction, so a later sweep sees
    the file as dealt with even when the re-projection that follows fails."""
    copy = _existing_copy(path, raw)
    while copy is None:
        candidate = _conflict_path(path)
        try:
            with open(candidate, "xb") as f:
                f.write(raw)
        except FileExistsError:
            continue
        copy = candidate
    with store.write() as conn:
        store.ledger(item_id, by="dragonos", note=f"edit conflict: {copy.name}")
        _record(conn, item_id, st, raw, projected=False)
    with store._projection_rlock:
        store._sweep_errors[copy] = _conflict_reason(copy)
        store.errors = [e for e in store.errors if e[0] != copy]
        store.errors.append((copy, store._sweep_errors[copy]))
    return copy


def project_item(store: Store, item: Item | str, *, overwrite: bool = False) -> bool:
    """Write ``items/<id>.md`` and record its mtime, size, sha and ``projected_at``.

    Only the id of ``item`` is used: the row is re-read by id under the projection lock
    and the **row** is projected, never the ``Item`` passed in, so a stale caller cannot
    overwrite a newer projection. A file the owner edited since its last projection is
    left alone (the row stays dirty) for ``sweep_edits`` to import or keep as a conflict;
    only the sweep passes ``overwrite=True``. A row never projected that meets a file it
    did not write (the owner's, at an id the row now takes) keeps that file as a
    ``.conflict-*`` copy, ledgered, before writing. False (and a ``store.errors`` entry)
    on failure; never raises.
    """
    item_id = item if isinstance(item, str) else item.id
    path = store.items_dir / f"{item_id}.md"
    try:
        with _projection_lock(store):
            row = store.conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
            if row is None or row["source"] in ROW_ONLY_SOURCES:
                return True     # row-only (laptop) items never get a file
            text = dumps(_row_item(row))
            data = text.encode("utf-8")
            same = False
            if row["file_mtime_ns"] is None:
                try:
                    st, raw = _read_stable(path)
                except FileNotFoundError:
                    pass
                else:
                    if raw != data:
                        _keep_conflict(store, path, raw, st, item_id)
                    else:
                        same = True       # already these bytes: only record the stat
            elif not overwrite and _owner_edited(path, row):
                return True
            if not same:
                _write_atomic(path, text)
            st = path.stat()
            with store.write() as conn:
                now = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
                # Changed since the read: that writer projects it next, leave it dirty.
                if now is not None and dumps(_row_item(now)) == text:
                    _record(conn, item_id, st, data, projected=True)
    except Exception as e:   # noqa: BLE001 - a projection never fails the write
        _failed(store, path, str(e))
        return False
    _ok(store, path)
    return True


def _meta_int(store: Store, key: str) -> int | None:
    row = store.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return None if row is None else int(row[0])


def _set_watermark(store: Store, seq: int, size: int) -> None:
    with store.write() as conn:
        for key, value in (("projected_seq", seq), ("projected_size", size)):
            conn.execute("INSERT INTO meta (key, value) VALUES (?, ?) "
                         "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                         (key, str(value)))


def project_ledger(store: Store) -> int:
    """Append every ledger row above the watermark to ``ledger.md`` and advance
    ``projected_seq`` and ``projected_size`` together. Returns the rows appended now
    (0 on failure; the watermark stays behind).

    Bytes past ``projected_size`` may have been appended by an earlier run that did not
    get to advance the watermark. Only complete lines equal, in order, to the ``line`` of
    the next rows above the watermark count as those rows; a trailing partial line that is
    the start of the next row's line (a crash mid-append) is cut off. Anything else is
    foreign (the owner's text, an editor's CRLF re-save): it stays, uncounted, and the
    rows are appended after it.
    """
    path = store.ledger_path
    try:
        with _projection_lock(store):
            mark = _meta_int(store, "projected_seq") or 0
            covered = _meta_int(store, "projected_size")
            size = path.stat().st_size if path.exists() else 0
            if covered is None or covered > size:
                covered = size     # no record, or the file shrank: trust what is there
            recovered = 0
            if size > covered:
                with open(path, "rb") as f:
                    f.seek(covered)
                    tail = f.read()
                # Tradeoff: exact matching never counts a foreign line as a row (which
                # would drop that row from ledger.md for good), at the cost that a foreign
                # tail stays in ledger.md, where `migrate --check` reports it. A foreign
                # line counts only if it equals the row's line byte for byte, timestamp
                # included.
                expected = store.conn.execute(
                    "SELECT seq, line FROM ledger WHERE seq > ? ORDER BY seq LIMIT ?",
                    (mark, tail.count(b"\n") + 1)).fetchall()
                pos = 0
                for r in expected:
                    line = r["line"].encode("utf-8") + b"\n"
                    if not tail.startswith(line, pos):
                        break
                    pos += len(line)
                    recovered += 1
                    mark = r["seq"]
                rest = tail[pos:]
                if rest and b"\n" not in rest and recovered < len(expected) and \
                        (expected[recovered]["line"].encode("utf-8") + b"\n").startswith(rest):
                    with open(path, "r+b") as f:       # a crash cut this line short
                        f.truncate(covered + pos)
                    covered += pos
                else:
                    covered = size if rest else covered + pos   # foreign bytes stay
            rows = store.conn.execute("SELECT seq, line FROM ledger WHERE seq > ? "
                                      "ORDER BY seq", (mark,)).fetchall()
            if rows:
                lead = ""
                if covered > 0:
                    with open(path, "rb") as f:
                        f.seek(covered - 1)
                        if f.read(1) != b"\n":
                            lead = "\n"   # a hand-written last line without a newline
                with open(path, "a", encoding="utf-8", newline="\n") as f:
                    f.write(lead + "".join(r["line"] + "\n" for r in rows))
                mark = rows[-1]["seq"]
            if rows or recovered or covered != _meta_int(store, "projected_size"):
                _set_watermark(store, mark, path.stat().st_size)
    except Exception as e:   # noqa: BLE001
        _failed(store, path, str(e))
        return 0
    _ok(store, path)
    return len(rows)


def project_counters(store: Store) -> None:
    """Rewrite ``counters.yml`` from the counters table when its bytes would change
    (not created while the table is empty)."""
    path = store.counters_path
    try:
        with _projection_lock(store):
            counters = {r["prefix"]: r["n"] for r in
                        store.conn.execute("SELECT prefix, n FROM counters ORDER BY prefix")}
            if counters:
                text = yaml.safe_dump(counters, sort_keys=True)
                try:
                    same = path.read_bytes() == text.encode("utf-8")
                except OSError:
                    same = False
                if not same:
                    _write_atomic(path, text)
    except Exception as e:   # noqa: BLE001
        _failed(store, path, str(e))
        return
    _ok(store, path)


def _dirty_items(store: Store) -> list[str]:
    return [r[0] for r in store.conn.execute(
        "SELECT id, source FROM items WHERE projected_at IS NULL ORDER BY id")
        if r[1] not in ROW_ONLY_SOURCES]


def is_row_only_file(path: Path) -> bool:
    """An item file whose front matter names a row-only source (``source: laptop``)."""
    try:
        text = _retry(path.read_bytes).decode("utf-8").replace("\r\n", "\n")
        return loads(text, path=str(path)).source in ROW_ONLY_SOURCES
    except (OSError, UnicodeDecodeError, ItemParseError):
        return False


ROW_ONLY_FLAG = "ignored: laptop items are row-only"


def _ignore_row_only(store: Store, path: Path, found: dict[Path, str]) -> None:
    """A stray file for a row-only item: never imported, edited, conflicted or restored.
    Flagged in ``store.errors`` (via the sweep's ``found``) while the file is there."""
    found[path] = ROW_ONLY_FLAG
    if path not in store._row_only_warned:
        store._row_only_warned.add(path)
        log.warning("store: %s ignored: its source is row-only (no item file)", path.name)


def catch_up(store: Store, *, force: bool = False) -> None:
    """Crash recovery: the ledger above the watermark, every dirty item (``projected_at``
    NULL: changed since its last projection, or never projected), and the counters. Paths that
    failed less than ``RETRY_BACKOFF`` ago are skipped unless ``force``. Never raises."""
    try:
        if _due(store, store.ledger_path, force):
            project_ledger(store)
        for item_id in _dirty_items(store):
            if _due(store, store.items_dir / f"{item_id}.md", force):
                project_item(store, item_id)
        if _due(store, store.counters_path, force):
            project_counters(store)
    except Exception as e:   # noqa: BLE001 - runs after a successful COMMIT
        _failed(store, store.db_path, f"catch-up: {e}")
        return
    _ok(store, store.db_path)


def write_gitignore(root: Path) -> None:
    """Write ``root/.gitignore`` when it is missing. An existing file is never rewritten: the only change is
    ``sessions/`` appended when it has no such line (v0.13.0)."""
    path = Path(root) / ".gitignore"
    if not path.exists():
        _write_atomic(path, "".join(ln + "\n" for ln in GITIGNORE_LINES))
        return
    raw = path.read_bytes()
    if "sessions/" in (ln.strip() for ln in raw.decode("utf-8", "replace").splitlines()):
        return
    with open(path, "ab") as f:
        f.write((b"" if raw.endswith(b"\n") or not raw else b"\n") + b"sessions/\n")


# -- the sweep: owner edits of items/*.md (§4.4 edit rules) -------------------
@dataclass
class SweepResult:
    imported: list[str] = field(default_factory=list)     # edited files taken into rows
    inserted: list[str] = field(default_factory=list)     # new files that became rows
    conflicts: list[str] = field(default_factory=list)    # edited files kept as .conflict-*
    reprojected: list[str] = field(default_factory=list)  # missing (or only touched) files
    errors: list[tuple[str, str]] = field(default_factory=list)   # (file name, reason)


# The owner-authored fields an edited file replaces. id, created, updated, source and
# source_path stay the row's; state moves by transition, answer is stored by save.
_OWNER_FIELDS = ("title", "body", "project", "kind", "klass", "major", "options",
                 "deliverables", "extra")
EDITED_NOTE = "edited in file"
CREATED_NOTE = "created in file"
RESTORED_NOTE = "file restored"
CARD_STAMP = ("by", "at")   # extra.card keys the sweep stamps (Plan 5c B3)


def _card_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


def _card_content(card: object) -> object:
    return {k: v for k, v in card.items() if k not in CARD_STAMP} if isinstance(card, dict) else card


def _merge_card(current_extra: dict, file_extra: dict, now: str) -> dict:
    """``file_extra`` with its ``card`` stamped (Plan 5c B3). A file card whose content (all
    but ``by``/``at``) differs from the row's is the owner's: ``by: owner``, ``at: now``. An
    equal one keeps the row's ``by``/``at`` (an edit of another field never re-stamps it). No
    card in the file: none. A card that is not a mapping passes through for ``card_for`` to
    report. Pure: neither input is changed; ``updated`` is not touched here."""
    out = dict(file_extra)
    if not isinstance(out.get("card"), dict):
        return out
    file_card = out["card"]
    row_card = (current_extra or {}).get("card")
    if isinstance(row_card, dict) and _card_content(row_card) == _card_content(file_card):
        stamp = {k: row_card[k] for k in CARD_STAMP if k in row_card}
    else:
        stamp = {"by": "owner", "at": now}
    out["card"] = {**_card_content(file_card), **stamp}
    return out


def _without_card(item: Item) -> Item:
    """``item`` with ``extra.card`` left out, to tell a card-only edit from any other."""
    extra = item.extra if isinstance(item.extra, dict) else {}
    return replace(item, extra={k: v for k, v in extra.items() if k != "card"})


def _changed_since_projection(row) -> bool:
    """``save``/``transition`` clear ``projected_at``; ``project_item`` sets it."""
    return row["projected_at"] is None


def _conflict_path(path: Path) -> Path:
    stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    candidate = path.with_name(f"{path.name}{CONFLICT_SUFFIX}{stamp}")
    n = 2
    while candidate.exists():
        candidate = path.with_name(f"{path.name}{CONFLICT_SUFFIX}{stamp}-{n}")
        n += 1
    return candidate


def _conflict_reason(copy: Path) -> str:
    return f"edit conflict: the row was kept; the edited file is saved as {copy.name}"


def _counter_prefix(store: Store, item_id: str) -> str | None:
    """The id's prefix when ``next_id`` hands out ids with it (``ORC`` for ``ORC-9``)."""
    prefix, sep, n = item_id.rpartition("-")
    if not (sep and n.isdigit()):
        return None
    row = store.conn.execute("SELECT 1 FROM counters WHERE prefix = ?", (prefix,)).fetchone()
    return prefix if row is not None else None


def _sweep_file(store: Store, entry: os.DirEntry, item_id: str, recorded,
                result: SweepResult, found: dict[Path, str],
                conflicts: dict[Path, str]) -> None:
    path = Path(entry.path)
    if recorded is not None and recorded["source"] in ROW_ONLY_SOURCES:
        _ignore_row_only(store, path, found)
        return
    if recorded is not None:
        if recorded["file_mtime_ns"] is None:
            return     # never projected: catch_up's project_item keeps this file (C1)
        pair = (recorded["file_mtime_ns"], recorded["file_size"])
        st = entry.stat()
        if (st.st_mtime_ns, st.st_size) == pair:
            return
        st = os.stat(path)    # a directory entry can lag behind the file on Windows
        if (st.st_mtime_ns, st.st_size) == pair:
            return
    elif not _ITEM_ID_RE.fullmatch(item_id) or item_id in RESERVED_ITEM_IDS:
        found[path] = f"invalid item id: {item_id!r}"
        return
    st, raw = _read_stable(path)
    if recorded is not None and _recorded_digest(recorded) == _digest(raw):
        _touched(store, item_id, st, raw)
        result.reprojected.append(item_id)
        return
    try:
        item = loads(raw.decode("utf-8"), path=str(path))
    except ItemParseError as e:
        found[path] = e.reason
        return
    except UnicodeDecodeError as e:
        found[path] = str(e)
        return
    if item.id != item_id:
        found[path] = f"id {item.id!r} does not match the file name"
        return
    if recorded is None:
        if item.source in ROW_ONLY_SOURCES:
            _ignore_row_only(store, path, found)
            return
        if item.source in SWEEP_REFUSED_SOURCES:   # Hubs Phase 6: only DragonOS files these sources
            found[path] = f"source {item.source} is filed by DragonOS only; a new item file cannot claim it"
            return
        _insert(store, path, item, st, raw, result, found)
    else:
        _import(store, path, raw, st, item, result, found, conflicts)


def _touched(store: Store, item_id: str, st: os.stat_result, raw: bytes) -> None:
    """The file holds the bytes recorded for it under a new mtime (antivirus, sync, a git
    checkout): not an edit. Record the new stat; a dirty row is projected by catch_up."""
    with store.write() as conn:
        row = conn.execute("SELECT file_mtime_ns, file_size, file_sha FROM items "
                           "WHERE id = ?", (item_id,)).fetchone()
        if row is not None and _recorded_digest(row) == _digest(raw):
            _record(conn, item_id, st, raw, projected=False)


def _insert(store: Store, path: Path, item: Item, st: os.stat_result, raw: bytes,
            result: SweepResult, found: dict[Path, str]) -> None:
    prefix = _counter_prefix(store, item.id)
    if prefix is not None:
        found[path] = f"id prefix {prefix!r} belongs to the id counter; pick another id"
        return
    item.created = item.updated = ""     # stamped by save
    with store.write() as conn:
        if conn.execute("SELECT 1 FROM items WHERE id = ?", (item.id,)).fetchone():
            return       # another process inserted it meanwhile: the next sweep decides
        store.save(item)
        store.ledger(item.id, by="owner", note=CREATED_NOTE)
        # The file is handled: a failed re-projection must not make it look new again.
        _record(conn, item.id, st, raw, projected=False)
    project_item(store, item.id, overwrite=True)
    result.inserted.append(item.id)


def _import(store: Store, path: Path, raw: bytes, st: os.stat_result, item: Item,
            result: SweepResult, found: dict[Path, str],
            conflicts: dict[Path, str]) -> None:
    item_id = item.id
    outcome = "imported"
    try:
        with store.write() as conn:      # decide and write under one write lock
            row = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
            if row is None:
                return
            if _changed_since_projection(row):
                if raw == dumps(_row_item(row)).encode("utf-8"):
                    # Already the row's bytes (written, then its stat was not recorded).
                    _record(conn, item_id, st, raw, projected=True)
                    outcome = "same"
                else:
                    outcome = "conflict"
            else:
                current = _row_item(row)
                item.extra = _merge_card(current.extra, item.extra, _card_now())
                merged = replace(current, answer=item.answer,
                                 **{f: getattr(item, f) for f in _OWNER_FIELDS})
                if merged == current and item.state == current.state:
                    # Saved without a change: normalise only. Nothing is recorded, so when
                    # the normalising projection fails (a held file) the next sweep sees
                    # the file as changed again and retries; no ledger line either way.
                    outcome = "touched"
                else:
                    # Only extra.card changed: a card is not a decision change, so the
                    # row's updated stays (R8b; desk expect_updated / TV nonce stay valid).
                    card_only = (item.state == current.state
                                 and _without_card(merged) == _without_card(current))
                    store.save(merged, touch=not card_only)
                    if item.state != current.state:
                        store.transition(item_id, item.state, by="owner", note=EDITED_NOTE)
                    else:
                        store.ledger(item_id, by="owner", note=EDITED_NOTE)
                    # Handled in this transaction: when the re-projection below fails (a
                    # held file), later sweeps see this file as dealt with until the owner
                    # saves it again; projected_at stays NULL, so catch_up projects.
                    _record(conn, item_id, st, raw, projected=False)
    except ValueError as e:    # refused under the desk's rules: rolled back, the row wins
        found[path] = f"edit refused: {e}"
        project_item(store, item_id, overwrite=True)
        return
    if outcome == "same":
        result.reprojected.append(item_id)
        return
    if outcome == "conflict":
        copy = _keep_conflict(store, path, raw, st, item_id)
        conflicts[copy] = _conflict_reason(copy)
        project_item(store, item_id, overwrite=True)
        result.conflicts.append(item_id)
        return
    project_item(store, item_id, overwrite=True)
    (result.imported if outcome == "imported" else result.reprojected).append(item_id)


def _restore(store: Store, item_id: str, result: SweepResult) -> None:
    path = store.items_dir / f"{item_id}.md"
    if project_item(store, item_id, overwrite=True) and path.exists():
        store.ledger(item_id, by="dragonos", note=RESTORED_NOTE)
        result.reprojected.append(item_id)


def sweep_edits(store: Store) -> SweepResult:
    """Import the owner's edits of ``items/*.md`` (storage design §4.4), then catch up
    every projection without backoff (the sweep is an explicit pass). Never raises.

    One ``os.scandir``. A file whose (mtime, size) differs from the pair recorded at its
    last projection is parsed with ``loads``:

    - unchanged row: **import** the owner fields; a new state goes through
      ``transition(by="owner")``. Each item is its own transaction, re-projected after it.
    - row changed since its last projection: **conflict**; the row wins and the file is
      kept as ``<id>.md.conflict-<stamp>``.
    - no row: **insert**. A row whose file is gone: **re-project** it.

    Parse errors and refusals go to ``store.errors`` and leave the file alone (a refused
    transition re-projects the row). ``.conflict-*`` files are never read or deleted;
    each one present is listed in ``store.errors`` until the owner removes it.
    Never call it inside a ``store.write()``.
    """
    result = SweepResult()
    found: dict[Path, str] = {}
    conflicts: dict[Path, str] = {}
    try:
        with _projection_lock(store):
            recorded = {r["id"]: r for r in store.conn.execute(
                "SELECT id, source, file_mtime_ns, file_size, file_sha FROM items")}
            seen: set[str] = set()
            with os.scandir(store.items_dir) as entries:
                for entry in entries:
                    name = entry.name
                    if CONFLICT_SUFFIX in name:
                        conflicts[Path(entry.path)] = _conflict_reason(Path(entry.path))
                        continue
                    if not name.endswith(".md") or not entry.is_file():
                        continue
                    item_id = name[:-3]
                    seen.add(item_id)
                    try:
                        _sweep_file(store, entry, item_id, recorded.get(item_id), result,
                                    found, conflicts)
                    except Exception as e:   # noqa: BLE001 - one file never stops the sweep
                        found[Path(entry.path)] = f"sweep failed: {e}"
            for item_id in sorted(recorded.keys() - seen):
                if (recorded[item_id]["file_mtime_ns"] is None
                        or recorded[item_id]["source"] in ROW_ONLY_SOURCES):
                    continue       # never projected (catch_up writes it) or row-only: no restore
                try:
                    _restore(store, item_id, result)
                except Exception as e:   # noqa: BLE001
                    found[store.items_dir / f"{item_id}.md"] = f"sweep failed: {e}"
    except Exception as e:   # noqa: BLE001 - the lock or the scan itself
        found[store.items_dir] = f"sweep failed: {e}"
    result.errors = [(p.name, reason) for p, reason in found.items()]
    with store._projection_rlock:
        store._sweep_errors = {**found, **conflicts}
        # The sweep reports item files now; the first-open build's reports of them retire.
        store._file_errors = [e for e in store._file_errors
                              if e[0].parent != store.items_dir]
        store.errors = (list(store._file_errors) + list(store._projection_errors.items())
                        + list(store._sweep_errors.items()))
    catch_up(store, force=True)
    return result
