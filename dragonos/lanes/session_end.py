"""The session-end record card (v0.13.0 spec G10, Exercise 12).

When a free session ends (Close; a free session made a task when its task's lane ends it), DragonOS raises at most
one ``record`` card on the session record (``end_cards``): every ``propose_record`` proposal the session queued, and
the memory files it changed (between the record's ``home_base`` and the end push). Before the card, a session with
no proposals that ran at least one owner turn gets one system turn (``RECORD_TURN_TEXT``) in the mode G14 gives it:
``auto`` for an ``auto`` session, ``ask`` for any other (bypass never runs unattended).

The owner answers with ``POST /api/sessions/<sid>/reply {card: "record", option, skip, revert}``: Record all writes
the lines not skipped (items by the orchestrator's ``file_item`` rules, notes and status lines as ledger lines
``via session <sid>``), Record none writes nothing; each path in ``revert`` is restored from ``home_base`` in the
Claude home, committed and pushed (wherever that home is: the session's host). Dragon (pinned) gets no record card;
item lanes are not sessions and never get one.
"""
from __future__ import annotations

import json
import logging
import tempfile
import uuid
from dataclasses import replace
from pathlib import Path

from dragonos.claudehome.sync import SyncError
from dragonos.config import Config
from dragonos.lanes.records import PROPOSAL_KINDS, LaneStore, Session
from dragonos.lanes.storetools import _summary

log = logging.getLogger("dragonos.lanes")

KIND = "record"
RECORD_TURN_TEXT = ("This session is closing. Call propose_record with what the store should keep (new items, "
                    "ledger notes, status lines), or answer 'nothing'.")
TITLE = "Session {name} wants to record: {what}"
OPTIONS = ("record_all", "record_none")
SOURCE = "session"          # an item filed from a record card (as Make it a task's)
ID_PREFIX = "SES"


def _count(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _proposals(session: Session) -> dict:
    return session.proposals if isinstance(session.proposals, dict) else {}


def has_proposals(session: Session) -> bool:
    return any(_proposals(session).get(kind) for kind in PROPOSAL_KINDS)


def needs_record_turn(session: Session) -> bool:
    """Spec G10: a free session (never Dragon) with no proposals yet that ran at least one owner turn."""
    return not session.pinned and not has_proposals(session) and bool(session.last_owner_turn)


def record_turn_mode(session: Session) -> str:
    """G14: the record turn of an ``auto`` session runs in ``auto``; every other one in ``ask`` (never bypass)."""
    return "auto" if session.mode == "auto" else "ask"


def record_card(session: Session, changed_memory: list[str]) -> dict | None:
    """The session's record end card, or None: Dragon, or no proposals and no changed memory file. Each line keeps
    the proposal it stands for (``entry``), so the answer writes exactly what the owner saw."""
    if session.pinned:
        return None
    lines = []
    for kind in PROPOSAL_KINDS:
        for n, entry in enumerate(_proposals(session).get(kind) or []):
            if isinstance(entry, dict):
                lines.append({"id": f"{kind}-{n}", "kind": kind, "text": _summary(kind, entry), "entry": dict(entry)})
    memory = sorted(dict.fromkeys(p for p in changed_memory or [] if isinstance(p, str) and p))
    if not lines and not memory:
        return None
    counts = {kind: sum(1 for line in lines if line["kind"] == kind) for kind in PROPOSAL_KINDS}
    what = [part for part in (counts["items"] and _count(counts["items"], "item", "items"),
                              counts["notes"] and _count(counts["notes"], "note", "notes"),
                              counts["status"] and _count(counts["status"], "status line", "status lines"),
                              memory and _count(len(memory), "memory file", "memory files")) if part]
    return {"id": f"{KIND}-{uuid.uuid4().hex[:12]}", "kind": KIND,
            "title": TITLE.format(name=session.name, what=", ".join(what)),
            "lines": lines, "memory": memory, "options": list(OPTIONS)}


def find_card(session: Session) -> dict | None:
    return next((c for c in session.end_cards or [] if isinstance(c, dict) and c.get("kind") == KIND), None)


def with_card(session: Session, card: dict | None) -> list[dict]:
    """The session's end cards with its record card replaced by ``card`` (dropped when None)."""
    rest = [c for c in session.end_cards or [] if not (isinstance(c, dict) and c.get("kind") == KIND)]
    return rest + ([card] if card is not None else [])


def check_reply(card: dict, reply: dict) -> dict:
    """The owner's answer to ``card``, checked: ``{"option", "skip", "revert"}``; ValueError otherwise. ``skip``
    names line ids of the card, ``revert`` memory paths of the card."""
    if not isinstance(reply, dict):
        raise ValueError("reply must be an object")
    option = reply.get("option")
    if option not in OPTIONS:
        raise ValueError(f"option must be one of {', '.join(OPTIONS)}")
    out = {"option": option}
    for key, known in (("skip", [line.get("id") for line in card.get("lines") or []]),
                       ("revert", list(card.get("memory") or []))):
        value = reply.get(key)
        value = [] if value is None else value
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise ValueError(f"{key} must be a list")
        unknown = [v for v in value if v not in known]
        if unknown:
            raise ValueError(f"not on the card: {unknown[0]}")
        out[key] = list(dict.fromkeys(value))
    return out


def record_lines(store, session: Session, card: dict, answer: dict, *, cfg=None) -> dict:
    """Write the card's lines the answer keeps (``record_all`` minus ``skip``; ``record_none``: none). A line a rule
    refuses (an unknown project, a missing item) is reported in ``errors`` and the others still go in.
    ``{"items": [{"id", "created"}], "notes": n, "status": n, "errors": [...]}``."""
    out: dict = {"items": [], "notes": 0, "status": 0, "errors": []}
    if answer["option"] != "record_all":
        return out
    sid = session.sid
    file_item = None
    for line in card.get("lines") or []:
        if line.get("id") in answer["skip"]:
            continue
        kind, entry = line.get("kind"), line.get("entry") or {}
        try:
            if kind == "items":
                if file_item is None:
                    file_item = _file_item(store, sid, cfg)
                out["items"].append(file_item(entry))
            elif kind == "notes":
                _note(store, sid, entry)
                out["notes"] += 1
            elif kind == "status":
                store.get_project(entry["project"])
                store.ledger_free(entry["project"], by="owner",
                                  note=f"status: {entry['text']} (via session {sid})")
                out["status"] += 1
        except Exception as e:  # noqa: BLE001 - one refused line never stops the others
            out["errors"].append(f"{line.get('id')}: {_reason(e)}")
    return out


def _reason(e: Exception) -> str:
    if isinstance(e, KeyError):
        return f"not found: {e.args[0] if e.args else ''}"
    return str(e) or type(e).__name__


def _file_item(store, sid: str, cfg):
    """The orchestrator's ``file_item`` (a same-title live item or the same pickup line returns the existing one;
    ``major`` needs a pickup line found in the pickup doc), filed for the owner from session ``sid``."""
    # orchestrator.tools imports the desk server (which imports this module's routes): kept lazy
    from dragonos.orchestrator.tools import Changes, _Refuse, plain_handlers

    handlers = plain_handlers(store, LaneStore(store), cfg or Config(store=store.root), Changes(), by="owner",
                              source=SOURCE, id_prefix=ID_PREFIX, name=f"session {sid}")

    def file_item(entry: dict) -> dict:
        args = {k: entry[k] for k in ("kind", "title", "project", "body", "major", "pickup_line") if k in entry}
        try:
            return json.loads(handlers["file_item"](args))
        except _Refuse as e:
            raise ValueError(str(e)) from None
    return file_item


def _note(store, sid: str, entry: dict) -> None:
    """A ledger line on the item ``ref``, else on the project ``ref``."""
    ref, note = entry["ref"], f"{entry['text']} (via session {sid})"
    try:
        store.get(ref)
    except (KeyError, ValueError):
        store.get_project(ref)   # KeyError: neither an item nor a project
        store.ledger_free(ref, by="owner", note=note)
        return
    store.ledger(ref, by="owner", note=note)


def revert_memory(home, base: str, paths: list[str], sid: str):
    """Restore each memory path from ``base`` in the Claude home (one absent at ``base`` is deleted), commit and
    push (the automatic push: nothing before the owner's first push). The push's SyncResult, or None when there is
    nothing to revert. ValueError when ``base`` is not a commit of the clone (nothing is touched: a file is never
    deleted on a base that cannot be read); SyncError/OSError on a failed git call."""
    paths = [p for p in dict.fromkeys(paths or []) if isinstance(p, str) and p.startswith("memory/")]
    if not paths:
        return None
    if not base:
        raise ValueError("no home_base recorded: nothing reverted")
    known = home.run_git(["cat-file", "-e", f"{base}^{{commit}}"], cwd=home.clone, timeout=home.timeout)
    if known.returncode != 0:
        raise ValueError(f"home_base {base[:12]} not found: nothing reverted")
    with tempfile.TemporaryDirectory(prefix="dragonos-revert-") as tmp:
        files: dict[str, Path | None] = {}
        for n, rel in enumerate(paths):
            shown = home.run_git(["show", f"{base}:{rel}"], cwd=home.clone, timeout=home.timeout)
            if shown.returncode != 0:
                files[rel] = None   # new since base: reverting removes it
                continue
            src = Path(tmp) / str(n)
            src.write_bytes(shown.stdout.encode("utf-8"))
            files[rel] = src
        home.commit_files(files, f"{home.host}: revert memory from session {sid}")
    return home.push(f"memory reverted from session {sid}", auto=True)


def apply_record(store, session: Session, reply: dict, home, *, cfg=None) -> dict:
    """The owner's answer to the session's record card, all of it here: the lines (``record_lines``) and, with a
    Claude home, the reverts (``revert_memory``); without one, the paths come back in ``revert`` for the host that
    has it. ValueError: no record card, or a bad answer."""
    card = find_card(session)
    if card is None:
        raise ValueError("no record card on this session")
    answer = check_reply(card, reply)
    out = {"card": card["id"], "option": answer["option"], **record_lines(store, session, card, answer, cfg=cfg),
           "reverted": [], "revert": []}
    if answer["revert"]:
        if home is None:
            out["revert"] = answer["revert"]
        else:
            try:
                res = revert_memory(home, session.home_base, answer["revert"], session.sid)
            except (ValueError, OSError, SyncError) as e:
                out["errors"].append(f"revert: {e}")
                return out
            if res is not None and not res.ok:
                out["errors"].append(f"revert: {res.error}")
            else:
                out["reverted"] = answer["revert"]
    return out


def answered(session: Session, card_id: str) -> Session:
    """The record after its record card ``card_id`` was answered: the card gone, the proposals it listed taken (one
    each, by its line's ``entry``; a proposal made after it, e.g. after a Reopen, stays for the next card) and
    ``home_base`` cleared (the next first turn records a new one)."""
    card = next((c for c in session.end_cards or [] if c.get("id") == card_id), None) or {}
    left = {kind: list(entries) for kind, entries in _proposals(session).items() if isinstance(entries, list)}
    for kind in PROPOSAL_KINDS:
        left.setdefault(kind, [])
    for line in card.get("lines") or []:
        entries = left.get(line.get("kind"))
        if entries is not None and line.get("entry") in entries:
            entries.remove(line["entry"])
    return replace(session, end_cards=[c for c in session.end_cards or [] if c.get("id") != card_id],
                   proposals=left, home_base="")


def summary_line(out: dict) -> str:
    """The transcript line of an answered record card."""
    if out.get("option") == "record_none":
        line = "record card: nothing recorded"
    else:
        made = sum(1 for i in out.get("items") or [] if i.get("created"))
        line = (f"record card: {len(out.get('items') or [])} item(s) ({made} new), {out.get('notes', 0)} note(s), "
                f"{out.get('status', 0)} status line(s)")
    reverts = out.get("reverted") or out.get("revert") or []
    if reverts:
        line += f"; revert {', '.join(reverts)}"
    if out.get("errors"):
        line += f"; not recorded: {'; '.join(out['errors'])}"
    return line
