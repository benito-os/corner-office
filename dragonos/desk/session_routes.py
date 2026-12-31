"""Session routes of the desk server (v0.13.0 spec G6, G13), composed into ``DeskHandler`` as a mixin: the
sessions list and its Needs-you rows, a new session, a thread's read, and the owner's actions on a session
(send, reply, stop, close, reopen, mode, ring). Not ``desk/sessions.py``: that is the desk's cookie sessions.

Where a session runs decides the path. A session whose host is this runner's own role runs here, on the
runner (``SessionMixin``). Any other (serve is role ``vps``, so every ``box`` and ``laptop`` session in
production) belongs to its host: serve writes the record and queues a ``delivery`` entry in its transcript
(``start``, ``send``, ``reply``, ``interrupt``, ``close``, ``mode``), which the host reads as work
(``SessionMixin.session_work``, ``GET /api/host/work?sessions=1``) and acknowledges with ``delivered``.

An owner message to the pinned Dragon session opens a turn window (Task 10, ``_owner_send``); Dragon's store
routes are ``dragon_routes``.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import threading
import uuid
from dataclasses import asdict
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from urllib.parse import parse_qs, urlsplit

from dragonos.cards import payload_digest
from dragonos.claudehome import pending as home_pending
from dragonos.desk.access import allowed
from dragonos.desk.plumbing import _Reply
from dragonos.lanes.gate import reply_entry
from dragonos.config import DEFAULT_SURFACE
from dragonos.desk.devices import role_of
from dragonos.lanes.dragon import (
    DRAGON_ELSEWHERE,
    DRAGON_HOST,
    LEASE_REFUSED,
    NOT_DRAGON,
    ledger_line,
)
from dragonos.lanes.dragon import LEDGER_KEY as DRAGON_LEDGER_KEY
from dragonos.lanes.hosts import display_host, memory_line
from dragonos.lanes.lanestate import _age_s
from dragonos.lanes.errors import IDLE_DENY_NOTE, LANE_ENDED_DENY_NOTE, LAPTOP_ROOT_UNSET
from dragonos.lanes.records import (
    DELIVERY_KINDS,
    ORCHESTRATOR_ID,
    OWNER_COMMAND,
    SESSION_HOSTS,
    SESSION_MODES,
    SESSION_STATES,
    LaneStore,
    Session,
    _delivery_key,
    add_withdrawn,
    serve_clock,
    session_from_dict,
)
from dragonos.lanes.remote import MAX_MIRROR_ENTRIES, MAX_MIRROR_ENTRY_BYTES
from dragonos.lanes import session_end
from dragonos.lanes.runner import LaneError
from dragonos.lanes.sessions import ATTACHED_CLOSE, NOT_A_TASK
from dragonos.lanes.storetools import ProposalCap, cap_proposals, check_batch
from dragonos.lanes.session_cards import (
    card_json,
    option_key,
    session_card_only,
    session_confirm_text,
    session_payload,
)
from dragonos.store.projects import host_dir
from dragonos.store.store import _now

log = logging.getLogger("dragonos.desk")

SESSION_ACTIONS = ("send", "reply", "stop", "close", "reopen", "mode", "ring", "task")
SESSION_PROPOSALS = "proposals"   # POST /api/sessions/<sid>/proposals: a host token's read-tool proposal (Task 9)
THREAD_PAGE = 200          # GET /api/sessions/<sid>: entries per read
MAX_SEND = 8000            # characters in one owner message (as a lane's)
MAX_NAME = 80              # characters in a session's name
MAX_FOLDER = 1024          # characters in a folder path
GIT_URL_TIMEOUT_S = 10     # `git remote get-url` on serve's copy of a store project (F-1)
TAIL_BYTES = 32 * 1024     # a list row's last line: read from the transcript's tail only
ACCEPTED_DIR = "claude-home"         # hook v3 I-1: <store>/claude-home/accepted.jsonl, the accepted home changes
ACCEPTED_FILE = "accepted.jsonl"
LAST_LINE_MAX = 160        # characters of a row's last line
LAST_LINE_KINDS = ("text", "owner", "note")
NEW_FOLDER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
CONFIRM_RE = re.compile(r"[0-9a-fA-F]{64}")
DRAGON_CLOSE = "Dragon does not close"
BYPASS_BOX_ONLY = "bypass is box only"
# A lane record's state, as the sessions list says it (G1, G6).
LANE_ROW_STATE = {"requested": "starting", "running": "working", "idle": "idle",
                  "stop_requested": "working"}

# Serve's own writes to a remote session's record (read, change, save): one at a time per process. A local
# session's record is the runner's, written on its loop.
_REMOTE_LOCK = threading.Lock()
# H4 (S-4): the delivery types whose ack is a ``pending`` ``delivered`` frame (an owner send or reply)
PENDING_DELIVERIES = ("send", "reply")
# Task 13 (G2): the row's line of a laptop session while the laptop's last poll is older than 90 s.
WAITING_HOST_LINE = "waiting for the laptop"
LAPTOP_HIDDEN = "laptop session"   # H-R11: a laptop session's thread is not the sessions token's to read
# Task 13 (B-28): the fields of a remote session's record serve writes itself; a host's record never overwrites
# them (Close, Mode, Ring anyway, the owner's turn, Dragon's pin, the read tools' proposals).
SERVE_FIELDS = ("mode", "ring_anyway", "last_owner_turn", "pinned", "proposals", "name", "created", "withdrawn",
                "item_id",   # harden H2 (S-13): a host never attaches its session to an item
                "home_seen",   # R-S1: the home-change cards serve has seen (``merge_host_record`` writes it)
                "kind")        # hook v3 H-R1: an owner-command record is serve's to name
# Hook v3 H-R1 (Task 17): the owner-command card. Laptop only in 0.13.2 ; a phone or desk cookie
# makes it (``access.SESSION_ROUTES``: never a host token, never Dragon); card-only (the 0.9.0 digest floor).
OWNER_COMMAND_PATH = "owner-command"   # POST /api/sessions/owner-command
OWNER_COMMAND_HOST = "laptop"
OWNER_COMMAND_SHELL = "PowerShell 7, as you"   # V-8: the confirm sheet says it
OWNER_COMMAND_TITLE = "Run a command"
OWNER_COMMAND_NO_ACTIONS = "an owner command takes no messages: it runs once"
OWNER_COMMAND_LOCAL = "owner commands run through the laptop lane host"
OWNER_COMMAND_HIDDEN = "owner command"   # fix r1: a token other than the laptop's never reads one
# The fields of an owner-command card a host PUT may set (serve keeps the command, folder and id it confirmed).
OWNER_CARD_HOST_FIELDS = ("state", "code", "line", "started", "ended")
OWNER_CARD_STATES = ("queued", "running", "closed")
# Harden H2 (S-12): a host PUT's card fields (over → 413).
HOST_PUT_MAX_QUESTIONS = 8   # questions on the pending card
HOST_PUT_MAX_END_CARDS = 8   # end cards
HOST_PUT_MAX_STRING = 8000   # characters of any one string in the pending card or the end cards
# A home-change card's file diff is cut by its own maker (``claudehome.pending.MAX_DIFF`` plus the cut line).
HOST_PUT_MAX_DIFF = home_pending.MAX_DIFF + len(home_pending.DIFF_CUT)
# A host's transcript note that ends an attached session's card: the item's ledger line serve writes for it.
DRAGON_ADOPTED = "dragon-host"   # H-R6: the marker beside Dragon's record once the Dragon host adopted it
DRAGON_ADOPTED_NOTE = "Dragon moved to its own host: a new conversation starts (memory carries over)"
_DENY_LEDGER = {LANE_ENDED_DENY_NOTE: "lane permission denied: lane ended",
                IDLE_DENY_NOTE: "lane permission denied: idle stop"}


def merge_host_record(cur: Session, theirs: Session) -> Session:
    """Serve's record of a remote session after its host's copy (``PUT /api/sessions/<sid>``): the host's run
    state (state, card, end cards, folder, Claude session id, turns, cost), with serve's own fields kept
    (``SERVE_FIELDS``, ``item_id`` among them, and ``closed``); the host's ``last_activity`` never past serve's
    now (harden S-13). Closed on serve stays closed
    (its card withdrawn); a host's ``closed`` is taken only for a start (``starting``/``waiting-host``: the
    start failed), never over serve's Reopen. A card whose prompt id serve withdrew (``cur.withdrawn``: its sweep
    denied it, G13, B-45) never comes back: no card, and ``asks`` reads ``idle``. Nor does an end card serve
    answered (its id in ``withdrawn``, Task 16) before the host's own record dropped it."""
    merged = Session(**{**asdict(theirs), "sid": cur.sid, "host": cur.host})
    merged.pending = theirs.pending
    merged.end_cards = [c for c in merged.end_cards if not (isinstance(c, dict) and c.get("id") in cur.withdrawn)]
    merged.end_cards, home_seen = _frozen_home_cards(cur, merged.end_cards)
    if merged.pending is not None and merged.pending.id in cur.withdrawn:
        merged.pending = None
        if merged.state == "asks":
            merged.state = "idle"
    for name in SERVE_FIELDS:
        setattr(merged, name, getattr(cur, name))
    merged.home_seen = home_seen
    if not _host_folder_due(cur, theirs):   # harden H2 (S-2): serve is the source of folder once it is real
        merged.folder = cur.folder
    merged.closed = cur.closed
    if cur.kind == OWNER_COMMAND:   # H-R1: serve's card with the host's run fields; the host's close is taken
        merged.end_cards, merged.pending = owner_cards(cur.end_cards, theirs.end_cards), None
        merged.claude_session_id = None
    if cur.state == "closed":
        merged.state, merged.pending = "closed", None
    elif theirs.state == "closed" and cur.kind == OWNER_COMMAND:
        merged.closed = theirs.closed or _now()
    elif theirs.state == "closed":
        if cur.state in ("starting", "waiting-host"):
            merged.closed = theirs.closed or _now()
        else:
            merged.state = cur.state
    merged.last_activity = max(cur.last_activity or "", min(theirs.last_activity or "", _now()))
    return merged


def owner_cards(ours: list, theirs: list) -> list:
    """Hook v3 H-R1: serve's owner-command card(s) with a host PUT's run fields (``OWNER_CARD_HOST_FIELDS``,
    each checked) for the same id; the command, folder and id stay serve's, and a host card serve never made is
    dropped."""
    host = {c.get("id"): c for c in theirs if isinstance(c, dict) and isinstance(c.get("id"), str)}
    out = []
    for card in ours:
        h = host.get(card.get("id")) if isinstance(card, dict) and card.get("kind") == OWNER_COMMAND else None
        if isinstance(h, dict):
            card = dict(card)
            if h.get("state") in OWNER_CARD_STATES:
                card["state"] = h["state"]
            code = h.get("code")
            if "code" in h and (code is None or (isinstance(code, int) and not isinstance(code, bool))):
                card["code"] = code
            for name in ("line", "started", "ended"):
                if isinstance(h.get(name), str):
                    card[name] = h[name]
        out.append(card)
    return out


def owner_command_text(command: str, folder: str) -> str:
    """What the owner-command card's confirm digest binds (``cards.payload_digest``): where and as whom it runs,
    the folder, then the exact command text."""
    return "\n".join([f"{OWNER_COMMAND_TITLE} on the {OWNER_COMMAND_HOST} ({OWNER_COMMAND_SHELL})",
                      f"in: {folder}", command])


def laptop_folder(root, folder: str) -> str:
    """``folder`` (absolute, or relative to ``root``) as a POSIX-style path under the laptop root ``root``, read
    lexically (serve cannot see the laptop's disk; the lane host checks it again, realpath'd). Windows paths when
    the root has a drive letter (compared without case). ValueError when it is not under ``root``."""
    text = root.as_posix() if isinstance(root, PurePath) else str(root)
    cls = PureWindowsPath if PureWindowsPath(text).drive else PurePosixPath
    base, path = cls(text), cls(folder)
    if path.drive and not path.is_absolute() or (cls is PureWindowsPath and path.root and not path.drive):
        raise ValueError("folder must be absolute or relative to laptop_root")
    if not path.is_absolute():
        path = base / path
    if ".." in path.parts or not path.is_relative_to(base):
        raise ValueError("folder outside laptop_root")
    return path.as_posix()


def home_digest(card: dict) -> str:
    """R-S2: the digest of a home-change card's files (the page's reply carries it; sessions.js mirrors it): sha256
    of the sorted ``files[*].sha256`` joined by ``\\n`` (a deleted file's sha256 is "")."""
    files = card.get("files") if isinstance(card, dict) else None
    shas = sorted(str(f.get("sha256") or "") for f in (files if isinstance(files, list) else [])
                  if isinstance(f, dict))
    return hashlib.sha256("\n".join(shas).encode("utf-8")).hexdigest()


def _frozen_home_cards(cur: Session, cards: list) -> tuple[list, dict]:
    """A host PUT's end cards with serve's home-change cards frozen, and serve's ``home_seen`` after it.

    Harden H5 (S-8, H-R16) and R-S1: once serve has seen a home-change card id (``cur.home_seen``, or a card on
    serve's record from before ``home_seen``), a PUT carrying that id gets serve's stored card whatever its kind or
    files; a seen id that is no longer on serve's record (dropped by an earlier PUT) or comes under another kind is
    dropped and logged. A new id (the next card) is taken and noted in ``home_seen``. R-S2: one home-change card
    per session: a PUT that would leave two (a new one beside the open one, or two new) is 409
    ``pending.OPEN_LINE`` (the host retries at its next push)."""
    stored = {c.get("id"): c for c in cur.end_cards if isinstance(c, dict) and c.get("kind") == home_pending.KIND}
    seen = dict(cur.home_seen) if isinstance(cur.home_seen, dict) else {}
    for cid, c in stored.items():   # cards serve held before home_seen existed (it starts empty)
        seen.setdefault(cid, {"files": home_digest(c), "first_seen": _now()})
    out, new = [], []
    for c in cards:
        if not isinstance(c, dict):
            out.append(c)
            continue
        cid = c.get("id")
        if isinstance(cid, str) and cid in seen:
            if c.get("kind") != home_pending.KIND:
                log.warning("sessions: %s: card %s is a seen home-change card; under kind %r it is dropped",
                            cur.sid, cid, str(c.get("kind"))[:40])
            elif cid not in stored:
                log.warning("sessions: %s: home-change card %s came back after it left; dropped", cur.sid, cid)
            else:
                out.append(stored[cid])
            continue
        if c.get("kind") == home_pending.KIND:
            new.append(c)
        out.append(c)
    if new and sum(1 for c in out if isinstance(c, dict) and c.get("kind") == home_pending.KIND) > 1:
        raise _Reply(409, {"error": home_pending.OPEN_LINE})
    for c in new:
        if isinstance(c.get("id"), str):
            seen[c["id"]] = {"files": home_digest(c), "first_seen": _now()}
    return out, seen


def _absolute(folder) -> bool:
    """A POSIX or Windows absolute path (a laptop's ``C:/...`` read on the box too)."""
    return isinstance(folder, str) and bool(folder) and (PurePosixPath(folder).is_absolute()
                                                          or PureWindowsPath(folder).is_absolute())


def _host_folder_due(cur: Session, theirs: Session) -> bool:
    """Whether a host PUT sets serve's ``folder`` (fix r2, S-2): only an absolute host folder (the host's real
    path) over a serve folder that is not yet absolute (``_new/<name>``, a bare repo name, Dragon's ``projects``).
    Gated on serve's folder alone, never on a host-sent state; once serve holds an absolute folder no PUT moves
    it, and a PUT without one (or a relative one) keeps serve's."""
    return _absolute(theirs.folder) and not _absolute(cur.folder)


def check_host_put(body: dict) -> None:
    """Harden H2 (S-12): a host PUT's ``pending`` card has at most HOST_PUT_MAX_QUESTIONS questions, its
    ``end_cards`` at most HOST_PUT_MAX_END_CARDS cards, and no string in either is over HOST_PUT_MAX_STRING
    characters (a home-change card's file diffs: HOST_PUT_MAX_DIFF, as their maker cuts them). 413 otherwise."""
    pending, cards = body.get("pending"), body.get("end_cards")
    if isinstance(pending, dict) and isinstance(pending.get("questions"), list) \
            and len(pending["questions"]) > HOST_PUT_MAX_QUESTIONS:
        raise _Reply(413, {"error": f"at most {HOST_PUT_MAX_QUESTIONS} questions on a card"})
    if isinstance(cards, list) and len(cards) > HOST_PUT_MAX_END_CARDS:
        raise _Reply(413, {"error": f"at most {HOST_PUT_MAX_END_CARDS} end cards"})
    _check_strings(pending)
    for card in cards if isinstance(cards, list) else []:
        if isinstance(card, dict) and card.get("kind") == home_pending.KIND and isinstance(card.get("files"), list):
            for f in card["files"]:
                diff = f.get("diff") if isinstance(f, dict) else None
                if isinstance(diff, str) and len(diff) > HOST_PUT_MAX_DIFF:
                    raise _Reply(413, {"error": f"a diff is over {HOST_PUT_MAX_DIFF} characters"})
                _check_strings({k: v for k, v in f.items() if k != "diff"} if isinstance(f, dict) else f)
            _check_strings({k: v for k, v in card.items() if k != "files"})
        else:
            _check_strings(card)


def _check_strings(value) -> None:
    if isinstance(value, str):
        if len(value) > HOST_PUT_MAX_STRING:
            raise _Reply(413, {"error": f"a string is over {HOST_PUT_MAX_STRING} characters"})
    elif isinstance(value, dict):
        for k, v in value.items():
            _check_strings(k)
            _check_strings(v)
    elif isinstance(value, list):
        for v in value:
            _check_strings(v)


def _tail_entries(path: Path, max_bytes: int = TAIL_BYTES) -> list[dict]:
    """The whole JSON lines in the last ``max_bytes`` of ``path``, oldest first ([] when none)."""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            data = f.read()
    except OSError:
        return []
    lines = data.split(b"\n")
    if size > max_bytes:
        lines = lines[1:]   # the first one is cut
    out = []
    for line in lines:
        try:
            entry = json.loads(line.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            continue
        if isinstance(entry, dict):
            out.append(entry)
    return out


def _last_line(entries: list[dict]) -> str | None:
    """The last line of the newest text, owner message or note, cut to LAST_LINE_MAX."""
    for entry in reversed(entries):
        text = entry.get("text")
        if entry.get("kind") in LAST_LINE_KINDS and isinstance(text, str) and text.strip():
            line = [ln for ln in text.strip().splitlines() if ln.strip()][-1].strip()
            return line[:LAST_LINE_MAX]
    return None


def _age(stamp: str) -> int | None:
    age = _age_s(stamp) if isinstance(stamp, str) and stamp else None
    return None if age is None else max(0, int(age))


def _folder_name(folder: str) -> str:
    """The last segment of a POSIX or Windows path ('' when none)."""
    for cls in (PureWindowsPath, PurePosixPath):
        name = cls(folder).name
        if name:
            return name
    return ""


class SessionRoutesMixin:
    """The sessions API (phone and desk kinds)."""

    # -- helpers ----------------------------------------------------------
    def _session_local(self, host: str) -> bool:
        """True when a session on ``host`` runs on this server's own runner."""
        return self.runner is not None and host == self.runner.cfg.host_role

    def _session_body(self) -> dict:
        """The JSON body, or {} when there is none (stop, close, reopen need none)."""
        if (self.headers.get("Content-Length") or "0").strip() in ("", "0"):
            return {}
        return self._read_json()

    def _session_lanes(self) -> LaneStore:
        return self.runner.lanes if self.runner is not None else LaneStore(self.store)

    def _session_append(self, sid: str, entry: dict) -> dict | None:
        """One transcript line of a remote session; a rotated file the store deleted gets its ledger line."""
        stored = self.session_records.append(sid, entry)
        for name in self.session_records.pop_deleted():
            note = f"session transcript deleted: {name}"
            try:
                self.store.ledger_free(name.split("/", 1)[0], by="dragonos", note=note)
            except Exception as e:  # noqa: BLE001 - the line is in; only the ledger record is lost
                log.warning("sessions: %s (ledger line failed: %s)", note, e)
        return stored

    # -- harden H3 (D2, S-3): Dragon's session is the Dragon host's alone ----------------------------------------
    def _dragon_principal(self) -> bool:
        """The caller is the Dragon host's token (kind host, role box, the ``dragon`` flag)."""
        p = self.principal
        return (p is not None and p.session is None and bool(getattr(p, "dragon", False))
                and role_of(p) == DRAGON_HOST)

    def _plain_box(self) -> bool:
        """The caller is a box host token without the dragon flag (the sessions uid's)."""
        p = self.principal
        return p is not None and p.session is None and role_of(p) == DRAGON_HOST and not getattr(p, "dragon", False)

    def _host_not_dragon(self) -> bool:
        """Hook v3 R-S4: the caller is a host token (any kind, any role) that is not the Dragon host's."""
        p = self.principal
        return p is not None and p.session is None and not self._dragon_principal()

    def _hidden_from_caller(self, rec: Session) -> bool:
        """H3 / H-R11: the laptop's sessions are not the plain box token's to read (thread, cards); hook v3 R-S4:
        Dragon's is no host token's but the Dragon host's."""
        return (rec.pinned and self._host_not_dragon()) or (self._plain_box() and rec.host == "laptop") \
            or self._owner_hidden(rec)

    def _owner_hidden(self, rec: Session, *, laptop_reads: bool = True) -> bool:
        """Hook v3 H-R1 fix r1: an owner-command record (its command and output) is the owner's: hidden from every
        token caller (Dragon, any box host token) but the laptop's own (its lane host reads serve's card before it
        runs; ``laptop_reads`` False hides it from that one too, as in the sessions list). Cookies see it."""
        p = self.principal
        if rec.kind != OWNER_COMMAND or p is None or p.session is not None:
            return False
        laptop = role_of(p) == OWNER_COMMAND_HOST and not getattr(p, "dragon", False)
        return not (laptop and laptop_reads)

    def _dragon_ledger(self, note: str) -> None:
        try:
            self.store.ledger_free(DRAGON_LEDGER_KEY, by="dragonos", note=note)
        except Exception as e:  # noqa: BLE001 - the reply still goes; only the ledger record is lost
            log.warning("sessions: %s (ledger line failed: %s)", note, e)

    def _dragon_gate(self, rec: Session, *, write: bool, refused: str | None = None) -> None:
        """A host's call on session ``rec`` (H3, hook v3 R-S4/R-S5): a host token that is not the Dragon host's
        (any role, the laptop's included) never reads or writes Dragon's session (403); the Dragon token writes
        only Dragon's (403 for any other), and reads any session (its ``dragon_read`` tools), each call only with
        the poll lease's holder (403 ``lease``; ``refused``, when given, is written as a ledger line). Cookie
        sessions pass (their own rules hold)."""
        p = self.principal
        if p is None or p.session is not None:
            return
        if not self._dragon_principal():
            if rec.pinned:   # serve's own record: pinned is serve's field (SERVE_FIELDS)
                raise _Reply(403, {"error": DRAGON_ELSEWHERE})
            return
        if write and not rec.pinned:
            raise _Reply(403, {"error": NOT_DRAGON})
        self._dragon_lease_seen(refused)

    def _dragon_adopt(self, sid: str) -> None:
        """H-R6: the Dragon host's first read of Dragon's record starts a fresh Claude session (its
        ``claude_session_id`` cleared, once: a marker beside the record). Memory carries over (the Claude home)."""
        marker = self.session_records.dir(sid) / DRAGON_ADOPTED
        if marker.exists():
            return
        with _REMOTE_LOCK:
            if marker.exists():
                return
            rec = self._thread_session(sid)
            had = rec.claude_session_id
            rec.claude_session_id = None
            if rec.state == "parked":
                rec.state = "idle"   # nothing to resume: a new conversation starts at the next message
            self.session_records.save(rec)
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(_now() + "\n", encoding="utf-8")
            if had:
                self._session_append(sid, {"kind": "note", "text": DRAGON_ADOPTED_NOTE})

    def _remote_save(self, rec: Session) -> None:
        """Save a remote session's record and tell the pages (a ``state`` frame: lists reload)."""
        self.session_records.save(rec)
        self.threads.on_frame(rec.sid, {"type": "state", "state": rec.state})

    def _remote_deliver(self, sid: str, fields: dict) -> dict:
        """Queue ``fields`` (a ``type`` of ``lanes.sessions.WORK_ACTIONS``) for the session's host."""
        entry = {"kind": "delivery", "id": uuid.uuid4().hex, **fields}
        self._session_append(sid, entry)
        if self.runner is not None:
            self.runner.hosts.notify()
        return entry

    def _pending_frame(self, sid: str, stage: str) -> None:
        """H4 (S-4): serve's ``pending`` thread frame, ``queued`` (an owner send or reply waits for the remote host)
        or ``delivered`` (the host acked it). Hosts cannot post it (``threads.SERVE_ONLY_KINDS``)."""
        self.threads.on_frame(sid, {"type": "pending", "stage": stage})

    def _remote_cancel(self, sid: str) -> None:
        """Acknowledge every waiting delivery as cancelled (a closed session takes no more work)."""
        for entry in self.session_records.undelivered(sid):
            ref = entry.get("id") or entry.get("t")
            self._session_append(sid, {"kind": "delivered", "ref": ref, "send_id": ref, "error": "cancelled"})

    # -- a host's record and transcript (Task 13, B-27/B-28) -----------------
    def _mirror_session(self, role: str, sid: str, body) -> Session:
        """``PUT /api/sessions/<sid>``: host ``role``'s copy of its session record, merged into serve's
        (``merge_host_record``) under the remote lock. 404 an unknown sid; 403 another host's session; 400 a bad
        record; 413 cards over ``check_host_put``'s limits. A session-backed lane follows its session (``Runner.mirror_session_lane``)."""
        if not isinstance(body, dict):
            raise _Reply(400, {"error": "session must be an object"})
        if body.get("sid", sid) != sid:
            raise _Reply(400, {"error": "sid does not match the path"})
        check_host_put(body)
        try:
            # A PUT without a folder keeps serve's (fix r2): "" is never taken (``_host_folder_due``).
            theirs = session_from_dict({"folder": "", **body, "sid": sid})
        except (TypeError, ValueError) as e:
            raise _Reply(400, {"error": f"bad session record: {e}"}) from None
        if theirs.state not in SESSION_STATES:   # the host's mode is never taken (serve's own field)
            raise _Reply(400, {"error": "bad session record: state"})
        with _REMOTE_LOCK:
            cur = self._thread_session(sid)
            self._dragon_gate(cur, write=True)   # H3: Dragon's record is the Dragon host's (with its lease)
            if cur.host != role or theirs.host != role:
                raise _Reply(403, {"error": f"session {sid} is not on {role}"})
            merged = merge_host_record(cur, theirs)
            self.session_records.save(merged)
            if self.session_pusher is not None:
                self.session_pusher.end_cards(sid, cur)   # Task 17: a host's new end card rings
            if merged.state != cur.state or merged.item_id != cur.item_id:
                self.threads.on_frame(sid, {"type": "state", "state": merged.state})
            if merged.item_id and self.runner is not None:
                try:
                    self.runner.mirror_session_lane(role, cur, merged)
                except Exception as e:  # noqa: BLE001 - the record is in; the lane catches up on the next PUT
                    log.warning("sessions: %s: lane of %s not mirrored: %s", sid, merged.item_id, e)
        return merged

    def _mirror_session_entries(self, role: str, sid: str, entries) -> tuple[int, dict]:
        """``POST /api/sessions/<sid>/transcript {entries}``: host ``role``'s transcript entries, renumbered here
        (serve's ``n``). Deliveries are serve's own (dropped); a ``delivered`` ack is kept only for a delivery
        still waiting (one answer each: serve's cancel, or a repeat, wins), and it retires that work; a
        ``(run, seq)`` stored already is dropped (D9). A lane-card deny note of an attached session writes the
        item's ledger line (the host has no item ledger). ``(appended, last_seq)``."""
        if not isinstance(entries, list):
            raise _Reply(400, {"error": "entries must be a list"})
        if len(entries) > MAX_MIRROR_ENTRIES:
            raise _Reply(400, {"error": f"at most {MAX_MIRROR_ENTRIES} entries per call"})
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("kind"), str):
                raise _Reply(400, {"error": "each entry must be an object with a kind"})
            if len(json.dumps(entry, ensure_ascii=False, default=str).encode("utf-8")) > MAX_MIRROR_ENTRY_BYTES:
                raise _Reply(400, {"error": f"an entry is over {MAX_MIRROR_ENTRY_BYTES} bytes"})
        appended = 0
        acks = [str(e.get("ref") or "") for e in entries if e["kind"] == "delivered"]
        with _REMOTE_LOCK:
            rec = self._thread_session(sid)
            # H3: a ``delivered`` ack of Dragon's work carries the poll lease (refused: 403 and a ledger line)
            self._dragon_gate(rec, write=True, refused=ledger_line("ack", " ".join(acks), LEASE_REFUSED)
                              if acks else None)
            if rec.host != role:
                raise _Reply(403, {"error": f"session {sid} is not on {role}"})
            waiting = None   # ref -> type of the deliveries still waiting (read once, only when needed)
            for entry in entries:
                kind = entry["kind"]
                if kind in DELIVERY_KINDS:
                    continue
                acked = None
                if kind == "delivered":
                    if waiting is None:
                        waiting = {_delivery_key(e): e.get("type") for e in self.session_records.undelivered(sid)}
                    if entry.get("ref") not in waiting:
                        continue
                    acked = waiting.pop(entry.get("ref"))
                host_n = entry.get("n")
                # L7-4: serve's t, the host's as host_t; serve numbers its own lines (no host ``n``).
                stored = self._session_append(sid, serve_clock({k: v for k, v in entry.items() if k != "n"}))
                if stored is None:
                    continue
                appended += 1
                if acked in PENDING_DELIVERIES:
                    self._pending_frame(sid, "delivered")   # H4: the host took the owner's send or reply
                if isinstance(host_n, int) and not isinstance(host_n, bool):
                    self.threads.host_entry(sid, host_n)
                ledger = _DENY_LEDGER.get(entry.get("text")) if kind == "note" and rec.item_id else None
                if ledger is not None:
                    try:
                        self.store.ledger(rec.item_id, by="dragonos", note=f"{ledger} ({role})")
                    except Exception as e:  # noqa: BLE001 - the line is in; only the ledger record is lost
                        log.warning("sessions: %s: %s not ledgered: %s", sid, ledger, e)
            last_seq = self.session_records.last_seq(sid)
        if appended and self.runner is not None:
            self.runner.hosts.notify()   # a retired delivery: an open work poll looks again
        return appended, last_seq

    def _surface(self):
        return self.cfg.surface if self.cfg is not None else DEFAULT_SURFACE

    def _host_connected(self, role: str) -> bool:
        return self.runner is not None and self.runner.hosts.connected(role)

    # -- reads --------------------------------------------------------------
    def _sessions_list(self) -> None:
        """``GET /api/sessions``: ``{pinned, live, recent, more, memory_line}``; ``?needs=owner``: the open
        cards of sessions and item lanes (``_sessions_needs``)."""
        q = {k: v[-1] for k, v in parse_qs(urlsplit(self.path).query).items() if v}
        if "needs" in q:
            if q["needs"] != "owner":
                raise _Reply(400, {"error": "needs must be owner"})
            self._json(200, self._sessions_needs())
            return
        recent_days = self.cfg.sessions.recent_days if self.cfg is not None else 14
        pinned, live, recent, more = None, [], [], 0
        for rec in self.session_records.list():
            if self._owner_hidden(rec, laptop_reads=False):
                continue   # H-R1 fix r1: an owner command's row (its name is the command) is no token's
            row = self._session_row(rec)
            if self._hidden_from_caller(rec):
                row["waits_on_owner"] = None   # Task 14 minor: a row hidden from this token says nothing of its cards
            if rec.pinned and pinned is None:
                pinned = row
                if self._host_not_dragon():
                    # H3 fix r1, hook v3 R-S4: no host token but the Dragon host's reads Dragon's thread
                    row["last_line"] = None
            elif rec.state in ("parked", "closed"):
                age = _age_s(rec.closed or rec.last_activity)
                if age is not None and age > recent_days * 86400:
                    more += 1
                else:
                    recent.append(row)
            else:
                live.append(row)
        live.extend(self._lane_rows())
        live.sort(key=lambda r: r["_t"], reverse=True)
        recent.sort(key=lambda r: r["_t"], reverse=True)
        clean = [{k: v for k, v in r.items() if k != "_t"} for r in live]
        self._json(200, {"pinned": {k: v for k, v in pinned.items() if k != "_t"} if pinned else None,
                         "live": clean, "recent": [{k: v for k, v in r.items() if k != "_t"} for r in recent],
                         "more": more, "memory_line": memory_line(self.runner)})   # Task 14 (G10)

    def _session_row(self, rec: Session) -> dict:
        tail = _tail_entries(self.session_records.dir(rec.sid) / "transcript.jsonl")
        return {"sid": rec.sid, "name": rec.name, "host": display_host(rec.host), "folder": rec.folder,
                "mode": rec.mode, "state": rec.state, "item_id": rec.item_id or None,
                "last_line": WAITING_HOST_LINE if rec.state == "waiting-host" or (
                    rec.host == "laptop" and self._laptop_away(rec)) else _last_line(tail),
                "age": _age(rec.last_activity),
                "waits_on_owner": rec.pending is not None or (bool(rec.end_cards) and rec.kind != OWNER_COMMAND),
                "_t": rec.last_activity or ""}

    def _laptop_away(self, rec: Session) -> bool:
        """G2: a laptop session row says ``waiting for the laptop`` while it is ``waiting-host`` (``_session_row``),
        or open while the laptop's last poll is older than 90 s (its messages queue as deliveries)."""
        return rec.state not in ("parked", "closed") and not self._session_local(rec.host) \
            and not self._host_connected(rec.host)

    def _lane_title(self, item_id: str) -> str:
        try:
            return self.store.get(item_id).title or item_id
        except (KeyError, ValueError):
            return item_id

    def _item_lanes(self):
        """The item lanes the sessions list shows: not the orchestrator, not a lane that points at a free
        session (that session's own row stands for it)."""
        try:
            lanes = self._session_lanes().list()
        except Exception as e:  # noqa: BLE001 - the session rows still go out
            log.warning("sessions: lanes unreadable: %s", e)
            return []
        return [lane for lane in lanes if lane.item_id != ORCHESTRATOR_ID and not lane.session]

    def _lane_rows(self) -> list[dict]:
        """Spec G1/G6: one list of sessions, built from ``sessions/`` and ``lanes/``: each live item lane."""
        rows = []
        records = self._session_lanes()
        for lane in self._item_lanes():
            state = LANE_ROW_STATE.get(lane.state)
            if state is None:   # stopped: the item card keeps it
                continue
            if lane.pending is not None and state in ("working", "idle"):
                state = "asks"
            tail = _tail_entries(records.dir(lane.item_id) / "transcript.jsonl")
            rows.append({"sid": None, "name": self._lane_title(lane.item_id), "host": display_host(lane.host),
                         "folder": lane.cwd, "mode": lane.mode, "state": state, "item_id": lane.item_id,
                         "last_line": _last_line(tail), "age": _age(lane.last_activity),
                         "waits_on_owner": lane.pending is not None, "_t": lane.last_activity or ""})
        return rows

    def _sessions_needs(self) -> list[dict]:
        """``?needs=owner``: one row per open card, ``{ref, sid | item_id, name, card}``: a session's pending
        prompt and each of its end cards, and an item lane's pending prompt. Session cards are never store
        items: nothing here writes ``store.db``. The plain box token gets Dragon's and laptop sessions' rows with
        ``card`` null (H-R11: listed, not readable)."""
        rows = []
        for rec in self.session_records.list():
            hidden = self._hidden_from_caller(rec)
            if rec.pending is not None:
                rows.append({"ref": rec.sid, "sid": rec.sid, "name": rec.name,
                             "card": None if hidden else card_json(rec.pending, self._surface())})
            for card in rec.end_cards:
                if rec.kind == OWNER_COMMAND:
                    continue   # H-R1: the laptop's work, not the owner's: its thread shows it
                rows.append({"ref": rec.sid, "sid": rec.sid, "name": rec.name, "card": None if hidden else card})
        for lane in self._item_lanes():
            if lane.pending is not None:
                rows.append({"ref": lane.item_id, "item_id": lane.item_id,
                             "name": self._lane_title(lane.item_id),
                             "card": card_json(lane.pending, self._surface())})
        return rows

    def _thread_get(self, sid: str) -> None:
        """``GET /api/sessions/<sid>?after=<n>&before=<n>``: ``{session, entries, partial}``, the transcript
        entries strictly after / before those session-wide ``n`` (B-8), at most THREAD_PAGE (the first ones
        after ``after``, else the last ones: ``before`` pages backwards), and the text of the assistant block
        in flight (null between blocks). A page reads this on open, reconnect or a missed ``n``, then goes on
        live frames (a frame with ``n`` at or below the last entry's is a duplicate).

        A host token (kinds ``host`` and ``laptop``, Task 9) reads it for the read tools' ``read_session``;
        ``limit`` (1 to THREAD_PAGE) keeps fewer entries."""
        rec = self._thread_session(sid)
        self._dragon_gate(rec, write=False)   # H3: a plain box token never reads Dragon's thread
        if rec.host == "laptop" and self._plain_box():
            raise _Reply(403, {"error": LAPTOP_HIDDEN})   # H-R11: listed, not readable by the sessions token
        if self._owner_hidden(rec):
            raise _Reply(403, {"error": OWNER_COMMAND_HIDDEN})   # H-R1 fix r1: no token but the laptop's
        if rec.pinned and self._dragon_principal():
            self._dragon_adopt(sid)   # H-R6: the Dragon host's first read starts a new conversation (once)
            rec = self._thread_session(sid)
        q = {k: v[-1] for k, v in parse_qs(urlsplit(self.path).query).items() if v and v[-1]}
        bounds = {}
        for name in ("after", "before", "limit"):
            if name in q:
                try:
                    bounds[name] = int(q[name])
                except ValueError:
                    raise _Reply(400, {"error": f"{name} must be a number"}) from None
        limit = max(1, min(bounds.pop("limit", THREAD_PAGE), THREAD_PAGE))
        entries = self.session_records.transcript(sid, limit=limit, **bounds)
        session = asdict(rec)
        if rec.pending is not None:   # the card's class, so the page opens the confirm sheet (G7)
            session["pending"] = card_json(rec.pending, self._surface())
        self._json(200, {"session": session, "entries": entries, "partial": self.threads.partial(sid)})

    def _session_proposals(self, sid: str) -> None:
        """``POST /api/sessions/<sid>/proposals {items?, notes?, status?}`` (a host token, Task 9): one
        ``propose_record`` call into the session's ``proposals``, every entry checked again here, then all saved
        at once (all or none); only the session's own host may add to it. Each entry names the calling device
        (``from``, harden S-12; serve's, never the host's). 200 ``{sid, proposals}``; 400 a bad entry (nothing
        saved); 403 another host's session; 404 an unknown sid; 409 ``proposal cap`` past PROPOSALS_MAX entries of
        a kind on the session."""
        body = self._read_json()
        rec = self._thread_session(sid)
        self._dragon_gate(rec, write=True)   # H3: no plain box token on Dragon's, no Dragon token on another's
        if rec.host != self._host_role():
            raise _Reply(403, {"error": "not this host's session"})
        if rec.kind == OWNER_COMMAND:
            raise _Reply(403, {"error": OWNER_COMMAND_HIDDEN})   # H-R1 fix r1: no model proposes on it
        try:
            batch = check_batch(body)
        except ValueError as e:
            raise _Reply(400, {"error": str(e)}) from None
        source = self.principal.name if self.principal is not None else ""
        if self._session_local(rec.host):   # the runner caps it (ProposalCap: 409) in the same loop step
            rec = self._host_call(lambda: self.runner.session_propose(sid, batch, source=source))
        else:
            with _REMOTE_LOCK:
                rec = self._thread_session(sid)
                try:
                    cap_proposals(rec.proposals, batch)
                except ProposalCap as e:
                    raise _Reply(409, {"error": str(e)}) from None
                proposals = rec.proposals if isinstance(rec.proposals, dict) else {}
                for kind, entry in batch:
                    proposals.setdefault(kind, []).append({**entry, "from": source})
                rec.proposals = proposals
                self.session_records.save(rec)
        self._json(200, {"sid": rec.sid, "proposals": rec.proposals})

    # -- a new session ------------------------------------------------------
    def _session_new(self) -> None:
        """``POST /api/sessions {host, folder, name, mode, new_folder?}``: 201 ``{sid, state}``. Here
        (``host`` is this runner's role): ``idle``, no process until the first message. Elsewhere: a
        ``start`` delivery for the host; a laptop that is not polling makes it ``waiting-host``."""
        rec = self._session_start(self._read_json())
        self._json(201, {"sid": rec.sid, "state": rec.state})

    def _session_start(self, body: dict) -> Session:
        """A new session from ``{host, folder, name, mode, new_folder?}`` (checked; 400/409 as the route)."""
        host, mode, folder = body.get("host"), body.get("mode"), body.get("folder")
        new_folder, name = body.get("new_folder", False), body.get("name")
        if host not in SESSION_HOSTS:
            raise _Reply(400, {"error": f"host must be one of {', '.join(SESSION_HOSTS)}"})
        if mode not in SESSION_MODES:
            raise _Reply(400, {"error": f"mode must be one of {', '.join(SESSION_MODES)}"})
        if mode == "bypass" and host != "box":
            raise _Reply(400, {"error": BYPASS_BOX_ONLY})
        if not isinstance(new_folder, bool):
            raise _Reply(400, {"error": "new_folder must be true or false"})
        if not isinstance(folder, str) or not folder.strip() or len(folder) > MAX_FOLDER or "\x00" in folder:
            raise _Reply(400, {"error": f"folder must be 1-{MAX_FOLDER} characters"})
        folder = folder.strip()
        if new_folder and not NEW_FOLDER_RE.fullmatch(folder):
            raise _Reply(400, {"error": "a new folder is one name: letters, digits, '.', '_', '-'"})
        if name is None or (isinstance(name, str) and not name.strip()):
            name = _folder_name(folder) or folder
        if not isinstance(name, str) or len(name.strip()) > MAX_NAME:
            raise _Reply(400, {"error": f"name must be 1-{MAX_NAME} characters"})
        name = name.strip()
        if self._session_local(host):
            if new_folder and host == "laptop":
                folder = self._laptop_new_folder(folder)
            elif new_folder:
                raise _Reply(409, {"error": "new folders are made by the session host"})
            if not Path(folder).is_dir():
                raise _Reply(400, {"error": "folder not found"})
            return self._host_call(lambda: self.runner.session_create(
                name=name, host=host, folder=folder, mode=mode))
        return self._remote_create(host, folder, name, mode, new_folder)

    def _laptop_new_folder(self, name: str) -> str:
        """A laptop new folder on a laptop serve: ``<laptop_root>/_new/<name>`` (R16: 400 without laptop_root). A
        laptop lane host makes it itself (``LaneHost._session_folder``)."""
        root = self.cfg.sessions.laptop_root if self.cfg is not None else None
        if root is None:
            raise _Reply(400, {"error": LAPTOP_ROOT_UNSET})
        target = Path(root) / "_new" / name
        target.mkdir(parents=True, exist_ok=True)
        return target.as_posix()

    def _remote_create(self, host: str, folder: str, name: str, mode: str, new_folder: bool) -> Session:
        state = "waiting-host" if host == "laptop" and not self._host_connected(host) else "starting"
        start = {"type": "start", "folder": folder, "new_folder": new_folder, "name": name, "mode": mode}
        repo = self._project_repo(folder) if host == "box" and not new_folder else None
        if repo is not None:   # F-1: the box clones a store project it lacks into projects/<repo>
            start["repo"], start["folder"] = repo
            folder = start["folder"]
        now = _now()
        with _REMOTE_LOCK:
            rec = Session(sid=self.session_records.new_sid(), name=name, host=host,
                          folder=f"_new/{folder}" if new_folder else folder, mode=mode, state=state,
                          created=now, last_activity=now)
            self._remote_save(rec)
            self._remote_deliver(rec.sid, start)
        return rec

    # -- the owner-command card (hook v3 H-R1, Task 17) ------------------------
    def _owner_command_view(self) -> dict | None:
        """``/api/status`` ``owner_command``: ``{"laptop_root"}`` for a phone or desk cookie (never a tv) when this serve has a
        laptop lane host and ``sessions.laptop_root`` (the "Run a command" sheet's folder base), else None. Tokens
        never see the path."""
        root = self.cfg.sessions.laptop_root if self.cfg is not None else None
        if (root is None or OWNER_COMMAND_HOST not in self.cfg.remote_lane_hosts
                or self._session_local(OWNER_COMMAND_HOST)
                or self.principal is None or self.principal.session is None or self._dragon_principal()
                or not allowed(self.principal.kind, "POST", "/api/sessions/owner-command")):   # never a tv (M-4)
            return None
        return {"laptop_root": root.as_posix()}

    def _owner_command(self) -> None:
        """``POST /api/sessions/owner-command {command, folder, confirm}``: a phone or desk cookie only (a host
        token or Dragon is 403: ``access`` and here). ``folder`` must be under ``sessions.laptop_root`` (400). The
        card is card-only: without the right ``confirm`` it is 409 ``card-only`` with ``payload_text`` (what the
        sheet shows) and ``payload_digest``; with it, 201 ``{sid, state, card_id}``: an owner-only session record
        on the laptop (``kind`` owner-command, no model) whose one card is the command, and its ``owner-command``
        work for the laptop lane host (``ownercmd``)."""
        session = self.principal.session if self.principal is not None else None
        if session is None or self._dragon_principal():
            raise _Reply(403, {"error": "an owner command is the owner's alone"})
        body = self._read_json()
        command, folder, confirm = body.get("command"), body.get("folder"), body.get("confirm")
        if not isinstance(command, str) or not command.strip() or len(command) > MAX_SEND or "\x00" in command:
            raise _Reply(400, {"error": f"command must be 1-{MAX_SEND} characters"})
        if not isinstance(folder, str) or not folder.strip() or len(folder) > MAX_FOLDER or "\x00" in folder:
            raise _Reply(400, {"error": f"folder must be 1-{MAX_FOLDER} characters"})
        root = self.cfg.sessions.laptop_root if self.cfg is not None else None
        if root is None:
            raise _Reply(400, {"error": LAPTOP_ROOT_UNSET})
        try:
            folder = laptop_folder(root, folder.strip())
        except ValueError as e:
            raise _Reply(400, {"error": str(e)}) from None
        if self._session_local(OWNER_COMMAND_HOST):
            raise _Reply(409, {"error": OWNER_COMMAND_LOCAL})
        text = owner_command_text(command, folder)
        digest = payload_digest(text)
        if not isinstance(confirm, str) or confirm.lower() != digest:
            raise _Reply(409, {"error": "card-only", "payload_text": text, "payload_digest": digest})
        name = next((ln.strip() for ln in command.splitlines() if ln.strip()), command.strip())
        name = f"Run: {name}"[:MAX_NAME]
        state = "starting" if self._host_connected(OWNER_COMMAND_HOST) else "waiting-host"
        card_id = uuid.uuid4().hex
        now = _now()
        card = {"id": card_id, "kind": OWNER_COMMAND, "title": OWNER_COMMAND_TITLE, "command": command,
                "folder": folder, "shell": OWNER_COMMAND_SHELL, "state": "queued", "created": now}
        with _REMOTE_LOCK:
            rec = Session(sid=self.session_records.new_sid(), name=name, host=OWNER_COMMAND_HOST, folder=folder,
                          mode="ask", state=state, created=now, last_activity=now, last_owner_turn=now,
                          kind=OWNER_COMMAND, end_cards=[card])
            self._remote_save(rec)
            self._session_append(rec.sid, {"kind": "note",
                                           "text": f"{session.kind}: run · confirm: {digest[:12]}"})
            self._remote_deliver(rec.sid, {"type": OWNER_COMMAND, "command": command, "folder": folder,
                                           "card_id": card_id})
        if self.session_pusher is not None:
            self.session_pusher.end_cards(rec.sid, rec)   # the owner's own card never rings; its end may
        self._json(201, {"sid": rec.sid, "state": rec.state, "card_id": card_id})

    def _project_repo(self, folder: str) -> tuple[str, str] | None:
        """F-1: ``(url, repo folder)`` when ``folder`` is a store project slug whose copy on this serve is a git
        clone: its ``origin`` URL without userinfo (no credential ever leaves serve) and the folder its clone gets
        on the box (``repo_name``). None otherwise (the start goes as before)."""
        from dragonos.sessionhost.main import repo_name, safe_url   # lazy: the session host's module is big
        role = self.cfg.host_role if self.cfg is not None else None
        if role is None:
            return None
        try:
            project = self.store.get_project(folder)
        except KeyError:
            return None
        base = host_dir(project, role)
        if base is None or not base.is_dir():
            return None
        try:
            done = subprocess.run(["git", "-C", base.as_posix(), "remote", "get-url", "origin"],
                                  capture_output=True, text=True, timeout=GIT_URL_TIMEOUT_S,
                                  env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
        except (OSError, subprocess.TimeoutExpired) as e:
            log.warning("sessions: no clone URL for project %s: %s", folder, e)
            return None
        url = safe_url(done.stdout.strip()) if done.returncode == 0 else ""
        if not url:
            return None
        try:
            return url, repo_name(url)
        except ValueError:
            return None

    # -- actions --------------------------------------------------------------
    def _session_action(self, sid: str, action: str) -> None:
        """``POST /api/sessions/<sid>/<action>`` (SESSION_ACTIONS); 404 an unknown sid."""
        body = self._session_body()
        rec = self._thread_session(sid)
        if rec.kind == OWNER_COMMAND and action != "close":
            raise _Reply(409, {"error": OWNER_COMMAND_NO_ACTIONS})   # H-R1: no model, no turn, no task
        local = self._session_local(rec.host)
        out = getattr(self, f"_session_{action}")(rec, body, local)
        self._json(200, out)

    def _session_send(self, rec: Session, body: dict, local: bool) -> dict:
        text = body.get("text")
        if not isinstance(text, str):
            raise _Reply(400, {"error": "text is required"})
        text = text.rstrip("\r\n")
        if not 1 <= len(text) <= MAX_SEND:
            raise _Reply(400, {"error": f"text must be 1-{MAX_SEND} characters"})
        return self._owner_send(rec, text, self._principal_session().device, local)

    def _owner_send(self, rec: Session, text: str, device: str, local: bool) -> dict:
        """One owner message into a session. Dragon's (the pinned one) opens an owner turn (Task 10): its
        nonce goes to the runner with the message (here) or rides with the delivery (``_dragon_work``)."""
        turns = self.dragon_turns if rec.pinned else None
        if local:
            turn = turns.open(rec.sid, text) if turns is not None else None
            try:
                return self._host_call(lambda: self.runner.session_send(
                    rec.sid, text, device=device, nonce=turn.nonce if turn is not None else None))
            except BaseException:
                if turn is not None:
                    turns.drop(rec.sid, turn)
                raise
        with _REMOTE_LOCK:
            rec = self._thread_session(rec.sid)
            if rec.state == "closed":
                raise _Reply(409, {"error": "session closed; reopen it first"})
            delivery = uuid.uuid4().hex
            turn = turns.open(rec.sid, text, delivery) if turns is not None else None
            try:
                # H2 (S-2): serve's mode and folder ride with every turn; the host takes them, never its own.
                self._remote_deliver(rec.sid, {"id": delivery, "type": "send", "text": text,
                                               "device": device, "mode": rec.mode, "folder": rec.folder})
            except BaseException:
                if turn is not None:
                    turns.drop(rec.sid, turn)
                raise
            rec.last_owner_turn = rec.last_activity = _now()
            self._remote_save(rec)
            self._pending_frame(rec.sid, "queued")
        return {"queued": True, "state": rec.state, "send_id": delivery}

    @staticmethod
    def _reply_args(prompt, body: dict) -> tuple[dict | None, str | None, str]:
        """(answers, decision, text) of a reply body for ``prompt``: a permission takes ``option`` (or
        ``decision``) allow or deny; a question takes ``answers`` or, with one question, ``option``."""
        text = body.get("text", "")
        if not isinstance(text, str):
            raise _Reply(400, {"error": "text must be a string"})
        confirm = body.get("confirm")
        if confirm is not None and not (isinstance(confirm, str) and CONFIRM_RE.fullmatch(confirm)):
            raise _Reply(400, {"error": "confirm must be a 64-character hex string"})
        option = body.get("option", body.get("decision"))
        if prompt.kind == "permission":
            if option not in ("allow", "deny"):
                raise _Reply(400, {"error": "option must be allow or deny"})
            return None, option, text
        answers = body.get("answers")
        if answers is None:
            if not isinstance(option, str) or not option or len(prompt.questions) != 1:
                raise _Reply(400, {"error": "give answers (or option for a one-question card)"})
            answers = {str(prompt.questions[0].get("question", "")): option}
        if not isinstance(answers, dict) or not answers:
            raise _Reply(400, {"error": "answers must be an object"})
        for value in answers.values():
            if not (isinstance(value, str) or (isinstance(value, list)
                                               and all(isinstance(v, str) for v in value))):
                raise _Reply(400, {"error": "answers values must be strings or lists of strings"})
        return answers, None, text

    def _session_reply(self, rec: Session, body: dict, local: bool) -> dict:
        if body.get("card") == home_pending.KIND:
            return self._home_change_reply(rec, body)
        if body.get("card") == session_end.KIND:
            return self._record_reply(rec, body, local)
        prompt_id = body.get("prompt_id", body.get("card"))
        if not isinstance(prompt_id, str) or not prompt_id.strip():
            raise _Reply(400, {"error": "prompt_id (or card) is required"})
        prompt = rec.pending
        if prompt is None or prompt.id != prompt_id:
            raise _Reply(409, {"error": "no such card on this session"})
        answers, decision, text = self._reply_args(prompt, body)
        confirmed = self._session_confirm(prompt, answers, decision, body.get("confirm"))
        return self._session_answer(rec, prompt, answers, decision, text, local,
                                    lambda sid: self._confirm_note(sid, confirmed, answers, decision))

    def _session_answer(self, rec: Session, prompt, answers, decision, text: str, local: bool, note) -> dict:
        """The answer to the session's open card (the desk's reply and Dragon's ``answer_card``);
        ``note(sid)`` writes the transcript line of who answered once the answer is in."""
        prompt_id = prompt.id
        if local:
            entry = self._host_call(lambda: self.runner.session_reply(
                rec.sid, prompt_id, answers=answers, decision=decision, text=text))
            note(rec.sid)
            return {"answer": entry, "state": self._thread_session(rec.sid).state}
        try:
            entry = reply_entry(prompt, answers, decision, text)
        except LaneError as e:
            raise _Reply(400, {"error": str(e)}) from None
        with _REMOTE_LOCK:
            rec = self._thread_session(rec.sid)
            if rec.pending is None or rec.pending.id != prompt_id:
                raise _Reply(409, {"error": "no such card on this session"})
            # As a remote lane's reply: the card stays on the record until the host's own record clears it.
            self._remote_deliver(rec.sid, {"type": "reply", **{k: v for k, v in entry.items() if k != "kind"},
                                           "mode": rec.mode, "folder": rec.folder})   # H2 (S-2)
            note(rec.sid)
            self._pending_frame(rec.sid, "queued")
        return {"answer": entry, "state": rec.state}

    def _home_change_reply(self, rec: Session, body: dict) -> dict:
        """``{card: "home-change", card_id, digest, accept, decline}`` (G10, box only): checked (``claudehome.pending.answer``) and
        queued as the host's ``home-change`` work; the card stays until the host's record clears it. Harden H5
        (S-8): a card with a cut diff takes no accept (409, Decline only); the delivery carries each accepted
        file's ``sha256`` and ``diff`` as this card showed them (``files``), which the host checks before a
        commit. R-S2: the reply names the card the owner saw (``card_id`` and ``digest``, ``home_digest`` of
        its files); a missing or different one is 409 (the card on serve is not the one answered)."""
        with _REMOTE_LOCK:
            rec = self._thread_session(rec.sid)
            card = next((c for c in rec.end_cards if c.get("kind") == home_pending.KIND), None)
            if card is None or self._session_local(rec.host):
                raise _Reply(409, {"error": "no such card on this session"})
            card_id, digest = body.get("card_id"), body.get("digest")
            if not isinstance(card_id, str) or card_id != card.get("id") \
                    or not isinstance(digest, str) or digest != home_digest(card):
                raise _Reply(409, {"error": "no such card on this session"})
            try:
                answer = home_pending.answer(card, body.get("accept"), body.get("decline"))
            except ValueError as e:
                raise _Reply(400, {"error": str(e)}) from None
            if answer["accept"] and home_pending.is_cut(card):
                raise _Reply(409, {"error": home_pending.CUT_LINE})
            if any(e.get("type") == home_pending.KIND for e in self.session_records.undelivered(rec.sid)):
                raise _Reply(409, {"error": "an answer to this card is on its way"})
            files = home_pending.shown(card, answer["accept"])
            self._accepted_append(rec.sid, card["id"], files)   # I-1: before the host can commit
            self._remote_deliver(rec.sid, {"type": home_pending.KIND, **answer, "files": files})
        return {"queued": True, "state": rec.state, **answer}

    def _accepted_path(self) -> Path:
        return Path(self.store.root) / ACCEPTED_DIR / ACCEPTED_FILE

    def _accepted_append(self, sid: str, card_id: str, files: dict) -> None:
        """Hook v3 I-1: one ``{sid, card_id, path, sha256, when}`` line per accepted file in
        ``<store>/claude-home/accepted.jsonl`` (the laptop copies out only these blobs). Written before the
        delivery; a failed write is 500 and nothing is delivered."""
        if not files:
            return
        when = _now()
        text = "".join(json.dumps({"sid": sid, "card_id": card_id, "path": p, "sha256": f.get("sha256", ""),
                                   "when": when}, sort_keys=True) + "\n" for p, f in files.items())
        path = self._accepted_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8", newline="\n") as f:
                f.write(text)
        except OSError as e:
            log.warning("desk: accepted list not written: %s", e)
            raise _Reply(500, {"error": "the accept could not be recorded"}) from None

    def _claude_home_accepted(self) -> None:
        """``GET /api/claude-home/accepted?since=<n>`` (hook v3 I-1; laptop and host tokens, ``access``): the
        accepted entries from line ``n`` (default 0) and ``next`` (the complete lines so far). A line not yet
        ended (a write in flight) is left for the next read; a bad line counts and is skipped."""
        raw = parse_qs(urlsplit(self.path).query).get("since", ["0"])[-1]
        if not raw.isdigit():
            raise _Reply(400, {"error": "since must be a line number"})
        since = int(raw)
        try:
            data = self._accepted_path().read_bytes()
        except FileNotFoundError:
            data = b""
        except OSError as e:
            raise _Reply(500, {"error": f"accepted list: {e.strerror or e}"}) from None
        lines = data.split(b"\n")[:-1]   # complete lines only
        out = []
        for line in lines[since:]:
            try:
                entry = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                continue
            if isinstance(entry, dict):
                out.append(entry)
        self._json(200, {"accepted": out, "next": len(lines)})

    def _record_reply(self, rec: Session, body: dict, local: bool) -> dict:
        """``{card: "record", option, skip, revert}`` (Task 16, G10): the store writes here (``session_end``); a
        remote session's reverts and the card's end go to its host as ``record`` work (it holds the Claude home and
        the card), and serve drops the card from its copy at once (``withdrawn`` keeps it from coming back)."""
        if local:
            return self._host_call(lambda: self.runner.session_record_reply(rec.sid, body))
        with _REMOTE_LOCK:
            rec = self._thread_session(rec.sid)
            card = session_end.find_card(rec)
            if card is None:
                raise _Reply(409, {"error": "no such card on this session"})
            try:
                answer = session_end.check_reply(card, body)
            except ValueError as e:
                raise _Reply(400, {"error": str(e)}) from None
            out = {"card": card["id"], "option": answer["option"],
                   **session_end.record_lines(self.store, rec, card, answer, cfg=self.cfg),
                   "reverted": [], "revert": answer["revert"]}
            rec = session_end.answered(rec, card["id"])
            add_withdrawn(rec, card["id"])
            self._remote_save(rec)
            self._remote_deliver(rec.sid, {"type": session_end.KIND, "card_id": card["id"],
                                           "revert": answer["revert"]})
            self._session_append(rec.sid, {"kind": "note", "text": session_end.summary_line(out)})
        return out

    def _session_confirm(self, prompt, answers, decision, confirm) -> str | None:
        """G7: a card-only session card (``session_cards.session_card_only``) needs ``confirm`` = the digest of
        its ``session_confirm_text`` (else 409 ``confirm`` with ``payload`` and ``confirm_text``, as an item's
        card-only answer); the digest, or None for an ordinary card."""
        surface = self._surface()
        if not session_card_only(prompt, surface):
            return None
        option = option_key(answers, decision)
        text_to_confirm = session_confirm_text(prompt, option, surface)
        digest = payload_digest(text_to_confirm)
        if not isinstance(confirm, str) or confirm.lower() != digest:
            raise _Reply(409, {"error": "confirm", "payload": session_payload(prompt, option),
                               "confirm_text": text_to_confirm})
        return digest

    def _confirm_note(self, sid: str, digest: str | None, answers, decision) -> None:
        """The transcript line of a confirmed answer: ``<via>: <option> · confirm: <first 12 hex>``."""
        if digest is None:
            return
        via = self._principal_session().kind
        self._session_append(sid, {"kind": "note",
                                   "text": f"{via}: {option_key(answers, decision)} · confirm: {digest[:12]}"})

    def _session_stop(self, rec: Session, body: dict, local: bool) -> dict:
        """Interrupt the turn in flight (the session stays; the CLI ends the turn)."""
        if local:
            self._host_call(lambda: self.runner.session_interrupt(rec.sid))
        else:
            with _REMOTE_LOCK:
                if self._thread_session(rec.sid).state == "working":   # never cut a later turn
                    self._remote_deliver(rec.sid, {"type": "interrupt"})
        return {"sid": rec.sid, "state": self._thread_session(rec.sid).state}

    def _session_close(self, rec: Session, body: dict, local: bool) -> dict:
        if rec.pinned:
            raise _Reply(409, {"error": DRAGON_CLOSE})
        if rec.item_id:
            raise _Reply(409, {"error": ATTACHED_CLOSE})
        if local:
            rec = self._host_call(lambda: self.runner.session_close(rec.sid))
            return {"sid": rec.sid, "state": rec.state}
        with _REMOTE_LOCK:
            rec = self._thread_session(rec.sid)
            if rec.state != "closed" and rec.kind == OWNER_COMMAND:
                # H-R1: a command not yet taken never runs (the lane host reads serve's record first); one
                # running ends by itself (its exit or the timeout) and its card still comes back.
                self._remote_cancel(rec.sid)
                rec.state, rec.closed = "closed", _now()
                self._remote_save(rec)
                self._session_append(rec.sid, {"kind": "note", "text": "session closed"})
            elif rec.state != "closed":
                self._remote_cancel(rec.sid)
                # Task 16: serve holds the proposals, so it says whether the host sends the record turn.
                self._remote_deliver(rec.sid, {"type": "close",
                                               "record_turn": session_end.needs_record_turn(rec)})
                if rec.pending is not None:
                    rec.pending = None
                    self._session_append(rec.sid, {"kind": "note", "text": "session closed: card withdrawn"})
                rec.state, rec.closed = "closed", _now()
                self._remote_save(rec)
                self._session_append(rec.sid, {"kind": "note", "text": "session closed"})
        return {"sid": rec.sid, "state": rec.state}

    def _session_reopen(self, rec: Session, body: dict, local: bool) -> dict:
        if local:
            rec = self._host_call(lambda: self.runner.session_reopen(rec.sid))
            return {"sid": rec.sid, "state": rec.state}
        with _REMOTE_LOCK:
            rec = self._thread_session(rec.sid)
            if rec.state == "closed":
                rec.state = "parked" if rec.claude_session_id else "idle"
                rec.closed = ""
                self._remote_save(rec)
                self._session_append(rec.sid, {"kind": "note", "text": "session reopened"})
        return {"sid": rec.sid, "state": rec.state}

    def _session_mode(self, rec: Session, body: dict, local: bool) -> dict:
        """``{mode}``: now when no turn is in flight, else after its result (the record says the mode in
        force; ``applied`` False while the change waits)."""
        mode = body.get("mode")
        if mode not in SESSION_MODES:
            raise _Reply(400, {"error": f"mode must be one of {', '.join(SESSION_MODES)}"})
        if mode == "bypass" and rec.host != "box":
            raise _Reply(400, {"error": BYPASS_BOX_ONLY})
        if local:
            rec = self._host_call(lambda: self.runner.session_set_mode(rec.sid, mode))
            return {"mode": rec.mode, "applied": rec.mode == mode, "state": rec.state}
        with _REMOTE_LOCK:
            rec = self._thread_session(rec.sid)
            if rec.mode != mode:
                old, rec.mode = rec.mode, mode
                self._remote_save(rec)
                self._session_append(rec.sid, {"kind": "note", "text": f"mode: {old} -> {mode}"})
                if rec.state != "closed":
                    self._remote_deliver(rec.sid, {"type": "mode", "mode": mode})
        return {"mode": rec.mode, "applied": rec.state != "working", "state": rec.state}

    def _session_task(self, rec: Session, body: dict, local: bool) -> dict:
        """``POST /api/sessions/<sid>/task``: Make it a task (G9, Exercise 5), ``{sid, item_id, state}``; the
        same item again on an attached session. 409 for Dragon, a closed session, or no lanes."""
        return self._attach(rec, local)

    def _attach(self, rec: Session, local: bool) -> dict:
        """The runner's ``session_attach`` (the Done row's Make it a task and Dragon's ``attach_session``). A
        remote session's record is written under the remote lock, as serve's other writes to it."""
        if rec.pinned:
            raise _Reply(409, {"error": NOT_A_TASK})
        if rec.kind == OWNER_COMMAND:
            raise _Reply(409, {"error": OWNER_COMMAND_NO_ACTIONS})
        if self.runner is None:
            raise _Reply(409, {"error": "lanes are not running"})
        if local:
            item = self._host_call(lambda: self.runner.session_attach(rec.sid))
        else:
            with _REMOTE_LOCK:
                item = self._host_call(lambda: self.runner.session_attach(rec.sid))
        return {"sid": rec.sid, "item_id": item.id, "state": item.state}

    def _session_ring(self, rec: Session, body: dict, local: bool) -> dict:
        """``{on}``: the Ring anyway flag (spec G11) and its transcript note; Task 17 rings by it."""
        on = body.get("on")
        if not isinstance(on, bool):
            raise _Reply(400, {"error": "on must be true or false"})
        if local:
            rec = self._host_call(lambda: self.runner.session_ring(rec.sid, on))
            return {"sid": rec.sid, "ring_anyway": rec.ring_anyway}
        with _REMOTE_LOCK:
            rec = self._thread_session(rec.sid)
            if rec.ring_anyway != on:
                rec.ring_anyway = on
                self._remote_save(rec)
                self._session_append(rec.sid, {"kind": "note", "text": f"ring anyway: {'on' if on else 'off'}"})
        return {"sid": rec.sid, "ring_anyway": rec.ring_anyway}
