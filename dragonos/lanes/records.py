"""Lane records, transcripts and the per-host daily start counter under <store>/lanes/."""
from __future__ import annotations

import json
import logging
import math
import re
import tempfile
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

import yaml

from dragonos import clock
from dragonos.store.store import (
    _ITEM_ID_RE,
    Store,
    _now,
    read_text_with_retry,
    replace_with_retry,
)

log = logging.getLogger("dragonos.lanes")

# What a hand-edited or torn lane/budget file can raise when read and parsed.
_UNREADABLE = (yaml.YAMLError, ValueError, TypeError, KeyError, AttributeError, OSError,
               UnicodeDecodeError)

# requested: the box asked a remote lane host to start it; stop_requested: the box asked it to stop.
LANE_STATES = ("requested", "running", "idle", "stopped", "stop_requested")
# Transcript entries the lane's host still has to apply (``queued``: the pre-Plan-5 name).
DELIVERY_KINDS = ("delivery", "queued")
ORCHESTRATOR_ID = "orchestrator"   # reserved lane id of the item-less orchestrator session
PROMPT_KINDS = ("question", "permission")
# v0.13.0 sessions (spec G1)
MAX_WITHDRAWN = 50   # Session.withdrawn: the prompt ids kept (Task 13, B-45)
SESSION_STATES = ("starting", "waiting-host", "working", "asks", "idle", "parked", "closed")
LIVE_SESSION_STATES = frozenset({"starting", "working", "asks", "idle"})
SESSION_MODES = ("auto", "ask", "bypass")
LANE_MODES = ("ask", "auto")
SESSION_HOSTS = ("box", "laptop")
# Hook v3 H-R1 (Task 17): an owner-command session: no model, no client; its one card runs a command on the laptop.
OWNER_COMMAND = "owner-command"
SESSION_KINDS = ("", OWNER_COMMAND)   # Session.kind: "" a Claude conversation
PROPOSAL_KINDS = ("items", "notes", "status")


def _local_today() -> str:
    """Today in the process clock's zone (config ``timezone``, dragonos.clock)."""
    return clock.local_today()


@dataclass
class Prompt:
    id: str                      # uuid4 hex
    kind: str                    # "question" | "permission"
    created: str                 # ISO UTC "...Z"
    questions: list[dict] = field(default_factory=list)   # AskUserQuestion input["questions"] verbatim
    tool: str = ""               # permission: tool name
    input: dict = field(default_factory=dict)             # permission: tool input (json-safe)
    exact: bool = False          # permission: ``input`` is the whole call (no string cut); old files: False


@dataclass
class Lane:
    item_id: str
    host: str                    # host_role of the machine that started it
    cwd: str                     # the lane's cwd (posix): its worktree for a git item lane
    session_id: str | None = None
    state: str = "stopped"
    started: str = ""
    last_activity: str = ""
    pending: Prompt | None = None
    turns: int = 0
    cost_usd: float = 0.0
    orch: dict | None = None     # orchestrator lane only: its run state (e.g. "paused" reason)
    run: str = ""                # D9: minted at every lane start (uuid4 hex 12); old records ""
    mode: str = "ask"            # v0.13.0 G14: "ask" | "auto"; old records read "ask"
    session: str = ""            # v0.13.0 G9: sid of the free session this lane points at


def _new_proposals() -> dict:
    return {k: [] for k in PROPOSAL_KINDS}


@dataclass
class Session:
    """One owner-driven Claude Code conversation: ``<store>/sessions/<sid>/session.yml`` (spec G1)."""
    sid: str
    name: str
    host: str                    # "box" | "laptop"
    folder: str
    mode: str                    # "auto" | "ask" | "bypass"
    claude_session_id: str | None = None
    state: str = "starting"
    item_id: str = ""            # empty when free
    pinned: bool = False         # Dragon only
    created: str = ""
    last_activity: str = ""
    last_owner_turn: str = ""
    ring_anyway: bool = False
    pending: Prompt | None = None
    end_cards: list[dict] = field(default_factory=list)
    proposals: dict = field(default_factory=_new_proposals)
    home_base: str = ""
    turns: int = 0
    cost_usd: float = 0.0
    run: str = ""
    closed: str = ""
    withdrawn: list[str] = field(default_factory=list)   # serve's: prompt ids its sweep withdrew (Task 13)
    # serve's (R-S1): every home-change card it has seen on this session, ``{card id: {"files", "first_seen"}}``
    # (``files``: ``session_routes.home_digest`` of the card); kept for the session's life
    home_seen: dict = field(default_factory=dict)
    # hook v3 H-R1: "" a Claude conversation; ``OWNER_COMMAND`` an owner-command card's record (serve's field)
    kind: str = ""


def _known(cls, data: dict) -> dict:
    names = {f.name for f in fields(cls)}
    return {k: v for k, v in data.items() if k in names}


def _check_name(name: str, what: str) -> str:
    # The regex alone accepts "." and "..", which would resolve outside lanes/.
    if not isinstance(name, str) or not _ITEM_ID_RE.fullmatch(name) or name in (".", ".."):
        raise ValueError(f"invalid {what}: {name!r}")
    return name


def _atomic_write(target: Path, text: str) -> None:
    fd = tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", newline="\n", dir=target.parent,
        suffix=".tmp", delete=False)
    try:
        with fd:
            fd.write(text)
        replace_with_retry(fd.name, target)
    except BaseException:
        Path(fd.name).unlink(missing_ok=True)
        raise


def lane_from_dict(data: dict) -> Lane:
    """A Lane from its yaml/json form: unknown keys dropped, ``pending`` and ``orch`` checked.
    TypeError when a required field is missing."""
    pending = data.get("pending")
    lane = Lane(**_known(Lane, data))
    lane.pending = Prompt(**_known(Prompt, pending)) if isinstance(pending, dict) else None
    orch = data.get("orch")
    lane.orch = orch if isinstance(orch, dict) else None
    return lane


def add_withdrawn(rec: Session, prompt_id: str) -> bool:
    """Task 13 (B-45): note ``prompt_id`` as withdrawn on serve's record (the newest MAX_WITHDRAWN kept); False when
    it is there already (one withdraw per card)."""
    if prompt_id in rec.withdrawn:
        return False
    rec.withdrawn = [*rec.withdrawn, prompt_id][-MAX_WITHDRAWN:]
    return True


def session_from_dict(data: dict) -> Session:
    """A Session from its yaml form: unknown keys dropped. TypeError when a required field is missing."""
    pending = data.get("pending")
    sess = Session(**_known(Session, data))
    sess.pending = Prompt(**_known(Prompt, pending)) if isinstance(pending, dict) else None
    return sess


def _delivery_key(entry: dict):
    # An old ``queued`` entry has no id: its time stamp names it.
    return entry.get("id") or entry.get("t")


def serve_clock(entry: dict) -> dict:
    """A host's mirrored entry with serve's clock (v0.13.1 L7-4): ``t`` is serve's now (the page shows it); the
    host's own ``t``, when it sent one, is kept as ``host_t``. An incoming ``host_t`` is never kept as sent."""
    own = {k: v for k, v in entry.items() if k not in ("t", "host_t")}
    if entry.get("t") is not None:
        own["host_t"] = entry["t"]
    own["t"] = _now()
    return own


def run_seq(entry) -> tuple[str, int] | None:
    """D9: an entry's ``(run, seq)`` when both are valid (a non-empty str, an int >= 1), else None:
    such an entry is not checked for duplicates."""
    if not isinstance(entry, dict):
        return None
    run, seq = entry.get("run"), entry.get("seq")
    if isinstance(run, str) and run and isinstance(seq, int) and not isinstance(seq, bool) \
            and seq >= 1:
        return run, seq
    return None


SEQ_FILE = "seq.json"
# One lock for every LaneStore of the process: the duplicate check, the line and seq.json go together.
_SEQ_LOCK = threading.RLock()


class LaneStore:
    # D9 persistence: ``<lane dir>/seq.json`` = ``{"runs": {run: last seq}, "size": <transcript
    # bytes it covers>}``, written atomically after each checked line. A crash between the line and
    # the file leaves the file behind, never ahead: a read scans the transcript past ``size`` (and
    # the whole file when seq.json is missing, torn, or bigger than the transcript), so a replayed
    # entry is still a duplicate and no entry is lost.

    def __init__(self, store: Store, root: Path | None = None):
        self.store = store
        self.root = root if root is not None else store.root / "lanes"
        # Set by the Runner: stamps run/seq on the entries of the lanes this process runs.
        self.stamp: Callable[[str, dict], None] | None = None

    def dir(self, item_id: str) -> Path:
        return self.root / _check_name(item_id, "item id")

    def get(self, item_id: str) -> Lane | None:
        path = self.dir(item_id) / "lane.yml"
        if not path.exists():
            return None
        return lane_from_dict(yaml.safe_load(read_text_with_retry(path)) or {})

    def save(self, lane: Lane) -> None:
        d = self.dir(lane.item_id)
        d.mkdir(parents=True, exist_ok=True)
        _atomic_write(d / "lane.yml",
                      yaml.safe_dump(asdict(lane), sort_keys=False, allow_unicode=True))

    def list(self) -> list[Lane]:
        lanes: list[Lane] = []
        if self.root.is_dir():
            for d in sorted(self.root.iterdir()):
                if d.is_dir() and _ITEM_ID_RE.fullmatch(d.name) and (d / "lane.yml").exists():
                    try:
                        lane = self.get(d.name)
                    except _UNREADABLE as e:
                        log.warning("lanes: skipping unreadable %s: %s",
                                    (d / "lane.yml").as_posix(), e)
                        continue
                    if lane is not None:
                        lanes.append(lane)
        lanes.sort(key=lambda lane: lane.last_activity, reverse=True)
        return lanes

    def append(self, item_id: str, entry: dict) -> dict | None:
        """Add one transcript line; the entry back, or None when it was dropped as a duplicate.

        D9: an entry with a valid ``run`` and ``seq`` (``run_seq``) at or below the last stored seq of
        its run is dropped and logged; one past ``last + 1`` is stored and the gap logged. Entries
        without them are stored as before. Never raises over a duplicate or a gap."""
        d = self.dir(item_id)
        d.mkdir(parents=True, exist_ok=True)
        # The stamp, the check and the line under one lock: two threads' seq 5 and 6 reach the
        # file in that order (else 6 first would make 5 a "duplicate").
        with _SEQ_LOCK:
            if self.stamp is not None:
                self.stamp(item_id, entry)
            entry.setdefault("t", _now())
            key = run_seq(entry)
            if key is None:
                with open(d / "transcript.jsonl", "a", encoding="utf-8", newline="\n") as f:
                    f.write(json.dumps(entry, ensure_ascii=False) + "\n")
                return entry
            run, seq = key
            runs, _ = self._seq_state(d)
            last = runs.get(run, 0)
            if seq <= last:
                log.info("lanes: %s: dropped duplicate run %s seq %d", item_id, run, seq)
                return None
            if seq > last + 1:
                log.warning("lanes: %s: gap run %s seq %d -> %d", item_id, run, last, seq)
            with open(d / "transcript.jsonl", "a", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            size = (d / "transcript.jsonl").stat().st_size
            runs[run] = seq
            try:
                _atomic_write(d / SEQ_FILE, json.dumps({"runs": runs, "size": size},
                                                       ensure_ascii=False))
            except OSError as e:   # the line is in; the next read scans past the old size
                log.warning("lanes: %s: %s not written: %s", item_id, SEQ_FILE, e)
        return entry

    def last_seq(self, item_id: str) -> dict[str, int]:
        """D9: the last stored seq per run of this item's transcript (``{}`` when none)."""
        d = self.dir(item_id)
        if not d.is_dir():
            return {}
        with _SEQ_LOCK:
            return dict(self._seq_state(d)[0])

    def _seq_state(self, d: Path) -> tuple[dict[str, int], int]:
        """(last seq per run, transcript bytes covered): seq.json caught up with the transcript."""
        path = d / "transcript.jsonl"
        try:
            total = path.stat().st_size
        except FileNotFoundError:
            return {}, 0
        runs: dict[str, int] = {}
        start = 0
        try:
            data = json.loads(read_text_with_retry(d / SEQ_FILE))
            raw, size = data["runs"], data["size"]
            if not isinstance(raw, dict) or not isinstance(size, int) or not 0 <= size <= total:
                raise ValueError("not a seq file")
            runs = {r: int(s) for r, s in raw.items() if isinstance(r, str)}
            start = size
        except FileNotFoundError:
            pass
        except (ValueError, TypeError, KeyError, AttributeError, OSError, UnicodeDecodeError):
            runs, start = {}, 0   # torn or hand-edited: rebuild from the whole transcript
        if start < total:
            with open(path, "rb") as f:
                f.seek(start)
                for line in f.read().split(b"\n"):
                    if not line.strip():
                        continue
                    try:
                        key = run_seq(json.loads(line.decode("utf-8")))
                    except (ValueError, UnicodeDecodeError):
                        continue   # a torn line from a crash mid-write
                    if key is not None and key[1] > runs.get(key[0], 0):
                        runs[key[0]] = key[1]
        return runs, total

    def transcript(self, item_id: str, limit: int = 200) -> list[dict]:
        path = self.dir(item_id) / "transcript.jsonl"
        if not path.exists() or limit <= 0:
            return []
        tail: deque[dict] = deque(maxlen=limit)
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    tail.append(json.loads(line))
                except json.JSONDecodeError:
                    continue  # a torn last line from a crash mid-write
        return list(tail)

    def undelivered(self, item_id: str) -> list[dict]:
        """The ``DELIVERY_KINDS`` entries no later ``{"kind": "delivered", "ref": <id>}`` entry
        acknowledges (an old ``queued`` entry is named by its ``t``), oldest first. Reads the whole
        transcript: a delivery may be older than the last 200 entries."""
        path = self.dir(item_id) / "transcript.jsonl"
        if not path.exists():
            return []
        waiting: list[dict] = []
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict):
                    continue
                kind = entry.get("kind")
                if kind in DELIVERY_KINDS:
                    waiting.append(entry)
                elif kind == "delivered":
                    ref = entry.get("ref")
                    for i, e in enumerate(waiting):
                        if ref is not None and _delivery_key(e) == ref:
                            del waiting[i]
                            break
        return waiting

    def _budget_path(self, host: str) -> Path:
        return self.root / f"budget-{_check_name(host, 'host')}.yml"

    def starts_today(self, host: str) -> int:
        path = self._budget_path(host)
        if not path.exists():
            return 0
        try:
            data = yaml.safe_load(read_text_with_retry(path)) or {}
            if data.get("date") != _local_today():
                return 0
            return int(data.get("starts", 0))
        except _UNREADABLE as e:
            log.warning("lanes: unreadable budget %s counts as 0 starts: %s", path.as_posix(), e)
            return 0

    def count_start(self, host: str) -> int:
        starts = self.starts_today(host) + 1
        self.root.mkdir(parents=True, exist_ok=True)
        _atomic_write(self._budget_path(host),
                      yaml.safe_dump({"date": _local_today(), "starts": starts}, sort_keys=False))
        return starts

    # -- v0.12.0 D6: usage (API-equivalent USD) per project per local day ------------------------
    # ``<lanes root>/usage.yml`` = ``{"date": "YYYY-MM-DD", "projects": {slug: {"usd", "results",
    # "unknown"}}}``; another date (or an unreadable file) reads as nothing today (R11).

    def _usage_projects(self) -> dict[str, dict]:
        path = self.root / USAGE_FILE
        if not path.exists():
            return {}
        try:
            data = yaml.safe_load(read_text_with_retry(path)) or {}
            if data.get("date") != _local_today():
                return {}
            projects = data.get("projects") or {}
            if not isinstance(projects, dict):
                raise ValueError("projects is not a mapping")
            out: dict[str, dict] = {}
            for slug, row in projects.items():
                if isinstance(slug, str) and isinstance(row, dict):
                    out[slug] = {"usd": _usd(row.get("usd")) or 0.0,
                                 "results": _count(row.get("results")),
                                 "unknown": _count(row.get("unknown"))}
            return out
        except _UNREADABLE as e:
            log.warning("lanes: unreadable usage %s counts as none today: %s", path.as_posix(), e)
            return {}

    def add_usage(self, slug: str, usd) -> float:
        """Add one result's ``cost_usd`` to the project's figure today; today's total back. A missing,
        ``None`` or unusable figure counts in ``unknown`` and adds nothing."""
        with _USAGE_LOCK:
            projects = self._usage_projects()
            row = projects.setdefault(slug, {"usd": 0.0, "results": 0, "unknown": 0})
            value = _usd(usd)
            if value is None:
                row["unknown"] += 1
            else:
                row["usd"] = round(row["usd"] + value, 6)   # no float noise in the file
                row["results"] += 1
            self.root.mkdir(parents=True, exist_ok=True)
            _atomic_write(self.root / USAGE_FILE,
                          yaml.safe_dump({"date": _local_today(), "projects": projects},
                                         sort_keys=False, allow_unicode=True))
            return row["usd"]

    def usage_today(self, slug: str) -> tuple[float, int, int]:
        """(usd, results with a figure, results without one) for the project today."""
        row = self.usage_all_today().get(slug)
        return (row["usd"], row["results"], row["unknown"]) if row else (0.0, 0, 0)

    def usage_all_today(self) -> dict[str, dict]:
        """Today's ``{slug: {"usd", "results", "unknown"}}``."""
        with _USAGE_LOCK:
            return self._usage_projects()


NEXT_FILE = "next.json"
N_FILE = "n.json"   # <sid>/n.json = {"n": last session-wide line number, "size": transcript bytes it covers}
_SID_RE = re.compile(r"S-[1-9][0-9]*")
DEFAULT_ROTATE_MB = 8
DEFAULT_ROTATE_KEEP = 2


class SessionStore(LaneStore):
    """Session records beside the lanes: ``<store>/sessions/<sid>/{session.yml,transcript*.jsonl,seq.json}``
    and ``<store>/sessions/next.json`` (the last sid number issued). Transcript lines, run/seq and the
    duplicate check are the lanes' (``LaneStore``). When ``transcript.jsonl`` passes ``rotate_mb`` it becomes
    ``transcript.1.jsonl`` (an older ``.1`` becomes ``.2`` ...); files past ``rotate_keep`` are deleted and
    their names are left in ``deleted`` for the caller to ledger (``pop_deleted``)."""

    def __init__(self, store: Store, root: Path | None = None, *,
                 rotate_mb: float = DEFAULT_ROTATE_MB, rotate_keep: int = DEFAULT_ROTATE_KEEP):
        super().__init__(store, root if root is not None else store.root / "sessions")
        self.rotate_mb = rotate_mb
        self.rotate_keep = rotate_keep
        self.deleted: list[str] = []

    def dir(self, sid: str) -> Path:
        if not isinstance(sid, str) or not _SID_RE.fullmatch(sid):
            raise ValueError(f"invalid session id: {sid!r}")
        return self.root / sid

    def get(self, sid: str) -> Session | None:
        path = self.dir(sid) / "session.yml"
        if not path.exists():
            return None
        return session_from_dict(yaml.safe_load(read_text_with_retry(path)) or {})

    def save(self, session: Session) -> None:
        d = self.dir(session.sid)
        d.mkdir(parents=True, exist_ok=True)
        _atomic_write(d / "session.yml",
                      yaml.safe_dump(asdict(session), sort_keys=False, allow_unicode=True))

    def list(self) -> list[Session]:
        out: list[Session] = []
        if self.root.is_dir():
            for d in sorted(self.root.iterdir()):
                if d.is_dir() and _SID_RE.fullmatch(d.name) and (d / "session.yml").exists():
                    try:
                        sess = self.get(d.name)
                    except _UNREADABLE as e:
                        log.warning("sessions: skipping unreadable %s: %s",
                                    (d / "session.yml").as_posix(), e)
                        continue
                    if sess is not None:
                        out.append(sess)
        out.sort(key=lambda s: s.last_activity, reverse=True)
        return out

    def new_sid(self) -> str:
        """``S-<n>``, n one past the last issued (``next.json``, atomic); a sid is never reused."""
        with _SEQ_LOCK:
            path = self.root / NEXT_FILE
            last = 0
            try:
                last = int(json.loads(read_text_with_retry(path))["last"])
            except FileNotFoundError:
                pass
            except _UNREADABLE as e:
                log.warning("sessions: unreadable %s, numbering from the folders: %s", path.as_posix(), e)
            if self.root.is_dir():   # also past any folder already there (a lost or torn next.json)
                for d in self.root.iterdir():
                    if _SID_RE.fullmatch(d.name):
                        last = max(last, int(d.name[2:]))
            self.root.mkdir(parents=True, exist_ok=True)
            _atomic_write(path, json.dumps({"last": last + 1}))
            return f"S-{last + 1}"

    def append(self, sid: str, entry: dict) -> dict | None:
        """Store one line, stamped with ``n``: the session-wide counter (B-8), monotonic across runs and
        rotations and never reused; ``transcript`` and the client cursor use it. A dropped duplicate takes no n."""
        with _SEQ_LOCK:
            d = self.dir(sid)
            d.mkdir(parents=True, exist_ok=True)
            n = self._n_state(d)[0] + 1
            entry["n"] = n
            out = super().append(sid, entry)
            if out is None:
                return None
            self._write_n(d, n, (d / "transcript.jsonl").stat().st_size)
            self._rotate(sid)
            return out

    def last_n(self, sid: str) -> int:
        """The last ``n`` issued for this session (0 before its first line): the thread frames' cursor."""
        d = self.dir(sid)
        if not d.is_dir():
            return 0
        with _SEQ_LOCK:
            return self._n_state(d)[0]

    def _write_n(self, d: Path, n: int, size: int) -> None:
        try:
            _atomic_write(d / N_FILE, json.dumps({"n": n, "size": size}))
        except OSError as e:   # the line is in; the next read scans past the old size
            log.warning("sessions: %s: %s not written: %s", d.name, N_FILE, e)

    def _n_state(self, d: Path) -> tuple[int, int]:
        """(last n issued, transcript bytes it covers): n.json caught up with the lines past its size, as
        seq.json is; torn or bigger than the transcript, the whole current file is scanned."""
        path = d / "transcript.jsonl"
        try:
            total = path.stat().st_size
        except FileNotFoundError:
            total = 0
        n, start = 0, 0
        try:
            data = json.loads(read_text_with_retry(d / N_FILE))
            n, size = int(data["n"]), int(data["size"])
            if n < 0 or not 0 <= size <= total:
                raise ValueError("not an n file")
            start = size
        except FileNotFoundError:
            pass
        except (ValueError, TypeError, KeyError, AttributeError, OSError, UnicodeDecodeError):
            n, start = 0, 0
            # Rebuilding: the newest rotated file holds the highest n when the current file is short.
            n = max(n, self._max_n(d / "transcript.1.jsonl", 0))
        if start < total:
            n = max(n, self._max_n(path, start))
        return n, total

    @staticmethod
    def _max_n(path: Path, start: int) -> int:
        """The highest ``n`` on the lines of ``path`` from byte ``start`` (0 when none or unreadable)."""
        best = 0
        try:
            with open(path, "rb") as f:
                f.seek(start)
                data = f.read()
        except OSError:
            return 0
        for line in data.split(b"\n"):
            try:
                v = json.loads(line.decode("utf-8")).get("n")
            except (ValueError, UnicodeDecodeError, AttributeError):
                continue   # blank, or a torn line from a crash mid-write
            if isinstance(v, int) and not isinstance(v, bool) and v > best:
                best = v
        return best

    def pop_deleted(self) -> list[str]:
        """The rotated transcript files deleted since the last call, as ``<sid>/<file>``. The runner MUST call
        this after appends and write a ledger line per name (Task 5/7 owe the call)."""
        with _SEQ_LOCK:
            out, self.deleted = self.deleted, []
            return out

    def _rotate(self, sid: str) -> None:
        d = self.dir(sid)
        cur = d / "transcript.jsonl"
        try:
            if cur.stat().st_size <= self.rotate_mb * 1024 * 1024:
                return
        except FileNotFoundError:
            return
        keep = max(1, int(self.rotate_keep))
        # seq.json first, size 0: the fresh (empty) transcript must not make it look torn, so the
        # runs' last seq survive the rotation and a replayed entry is still a duplicate.
        runs, _ = self._seq_state(d)
        self._write_n(d, self._n_state(d)[0], 0)
        _atomic_write(d / SEQ_FILE, json.dumps({"runs": runs, "size": 0}, ensure_ascii=False))
        last = d / f"transcript.{keep}.jsonl"
        if last.exists():
            last.unlink()
            self.deleted.append(f"{sid}/{last.name}")
        for n in range(keep - 1, 0, -1):
            older = d / f"transcript.{n}.jsonl"
            if older.exists():
                replace_with_retry(older, d / f"transcript.{n + 1}.jsonl")
        replace_with_retry(cur, d / "transcript.1.jsonl")
        cur.write_text("", encoding="utf-8")

    def transcript(self, sid: str, *, after: int | None = None, before: int | None = None,  # type: ignore[override]
                   limit: int = 200) -> list[dict]:
        """Entries across the rotated files, oldest first. With ``after`` / ``before`` only entries whose
        ``n`` (the session-wide counter, not the per-run seq) is strictly above / below are kept (an entry
        without an n is left out); ``limit`` keeps the first ones for ``after`` and the last ones otherwise."""
        d = self.dir(sid)
        if limit <= 0 or not d.is_dir():
            return []
        files = sorted(d.glob("transcript.*.jsonl"),
                       key=lambda p: int(p.name.split(".")[1]), reverse=True)
        files.append(d / "transcript.jsonl")
        out: list[dict] = []
        for path in files:
            if not path.exists():
                continue
            with open(path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue   # a torn last line from a crash mid-write
                    if not isinstance(entry, dict):
                        continue
                    if after is not None or before is not None:
                        n = entry.get("n")
                        if not isinstance(n, int) or isinstance(n, bool):
                            continue
                        if (after is not None and n <= after) or (before is not None and n >= before):
                            continue
                    out.append(entry)
        return out[:limit] if after is not None else out[-limit:]


USAGE_FILE = "usage.yml"
_USAGE_LOCK = threading.RLock()   # one read-add-write at a time per process


def _usd(value) -> float | None:
    """A usable USD figure (a finite number >= 0), else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) and value >= 0 else None


def _count(value) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def ceiling_for(project, cfg) -> float:
    """v0.12.0 D6: the project's usage ceiling per local day (API-equivalent USD): its own
    ``usage_ceiling_day`` when set, else the host default ``cfg.usage_ceiling_day``; 0 = off."""
    own = getattr(project, "usage_ceiling_day", None) if project is not None else None
    if own is not None:
        value = _usd(own)
        if value is not None:
            return value
        log.warning("lanes: project %s: usage_ceiling_day %r is not a number >= 0; host default used",
                    getattr(project, "slug", "?"), own)
    return _usd(getattr(cfg, "usage_ceiling_day", 0.0)) or 0.0


def usage_line(slug: str, usd: float, results: int, unknown: int, ceiling: float) -> str:
    """The status line: ``usage (API-equivalent) <slug>: $a of $b`` | ``$a of off`` | ``unknown``
    (every result lacked a figure)."""
    if results == 0 and unknown > 0:
        return f"usage (API-equivalent) {slug}: unknown"
    of = f"${ceiling:.2f}" if ceiling > 0 else "off"
    return f"usage (API-equivalent) {slug}: ${usd:.2f} of {of}"
