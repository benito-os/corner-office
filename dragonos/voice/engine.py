"""The TV's engine inside the desk: the needs-owner queue from the store, and what each tv screen shows.

Ported from an earlier version's dragon/server.py, the screen half: ``_show``, ``_queue_frame``, ``withdraw``,
``_after_enqueue``, ``_control``, ``_recap``, ``_advance``, ``_seen_end``, ``_unread``, ``_digest``,
``_choose`` and the idle wipe keep Dragon's rules, frames and lines. Dragon's websocket clients become tv-mode
desk sessions: frames go out through the event hub (``EventHub.send``), one ``TvState`` per tv session with
a live stream. Desk and phone sessions never get engine frames, only the hub's ``change`` frames.

The queue is ``store.list_items(state="needs-owner")`` without the notices (v0.14.6, ``dragonos.notices``) mapped by
``voice.queue.questions_from_items``,
rebuilt on every item event (``refresh``). Ids already queued keep their place; new ids go at the end.

Threads and locks: one ``RLock`` guards all engine state. Lock order is desk lock, then engine lock; engine
code never takes the desk lock while it holds its own. Frames are collected while the lock is held; the
outermost ``_op`` puts them on one FIFO as a batch before it releases the lock, so batches keep the order in
which their operations took the lock. One sender drains that FIFO in order: it synthesizes each spoken line on
the executor (outside the engine lock) and sends the frames through the hub. By default the sender is a
thread; with ``sync`` (the default when the caller passes an executor, as tests do) the thread that finished
the operation delivers at once, after it released the lock. ``drain()`` waits until everything queued is sent.
``refresh`` reads the store under the engine lock (a read; the desk lock is not involved).
"""
from __future__ import annotations

import base64
import collections
import io
import itertools
import logging
import threading
import time
import wave
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from dragonos import clock as _clock
from dragonos.cards import TEXT_OPTION, card_for, card_only, payload_text
from dragonos.config import DEFAULT_SURFACE, VoiceConfig, in_quiet_hours
from dragonos.adapters.gmail_queue import refusal as gmail_refusal
from dragonos.desk.answers import AnswerError, answer_item, item_json
from dragonos.desk.bridge_v1 import LAPTOP_SOURCE
from dragonos.desk.devices import NAME_RE as DEVICE_NAME_RE
from dragonos.desk.sessions import Session
from dragonos.maillinks import is_mail_source
from dragonos.notices import decisions
from dragonos.store.store import Conflict
from dragonos.voice import draftcard, drafts, laptop, notes
from dragonos.voice.converse import TalkBusy
from dragonos.voice.gate import (
    PERMISSION_KINDS, TEXT_KINDS, approvable, card_only_choice, is_approval, is_help, is_undo, layout_command,
    nav_command, near_miss, normalize,
)
from dragonos.voice.protocol import Question, encode, queue_item_to_wire
from dragonos.voice.queue import is_draft_question, questions_from_items, questions_from_lanes
from dragonos.voice.readend import content_digest, option_locked, question_frame
from dragonos.voice.say import (
    ARRIVAL_CUE_S, BADGE_TITLE_CHARS, BUSY_SAY_S, CARD_NOTE, HELP_LINES, MAX_NOTE_CHARS, MAX_REMARKS,
    MAX_UTTERANCE_CHARS, RECAP_S, SAY_AGAIN, SAY_ALL_DONE, SAY_ALREADY_ANSWERED, SAY_BUSY, SAY_CARD_KEPT,
    SAY_CARD_UNSAVED,
    SAY_CHANGED, SAY_CHOOSE, SAY_CHOOSE_CARD, SAY_DID_YOU_MEAN, SAY_DONE, SAY_GONE, SAY_HELP, SAY_MISSED,
    SAY_NO_DETAILS, SAY_NO_ITEM, SAY_NOTED, SAY_NOTHING_TO_UNDO, SAY_PHRASE_AND_CHIP, recap_line,
    SAY_SORRY,
    SAY_TOO_LONG, SAY_UNDO_CANT, SAY_UNDO_LATE, SAY_UNDONE, SAY_UNREAD, SCROLL_ALIVE_MAX, SCROLL_ALIVE_MIN_S,
    UNDO_S, WAKE_CUE_S, NOTICE_PUT_AWAY, SAY_LAPTOP_HOW, SAY_LAPTOP_KEYBOARD, SAY_TOO_SOON, SAY_UNDO_LAPTOP,
    SAY_WITHDRAWN, arrival_line, arrival_notice, deny_only, short, source_label,
)
from dragonos.voice.setaside import SetAside
from dragonos.voice.speech import NoTranscriber, SilentSpeaker
from dragonos.voice.talk import seed_for
from dragonos.voice.undo import Held, UndoHold

log = logging.getLogger("dragonos.voice.engine")

TICK_S = 1.0          # the tick thread's period (idle wipe, held answers due)
SYNTH_TIMEOUT_S = 30.0  # a spoken line that takes longer to synthesize is shown as a caption only
LAYOUTS = ("quiet", "regular")
LAST_PASSED_ON = "passed-on"  # last-answer sentinel: a card note or a refused verdict; "undo" can't recall it
LAST_LAPTOP = "laptop"        # last-answer sentinel: a laptop or lane answer, already gone back (4c)


class EngineError(Exception):
    """A refused engine call: the HTTP status and JSON body to answer with."""

    def __init__(self, status: int, body: dict):
        super().__init__(body)
        self.status = status
        self.body = body


@dataclass(eq=False)
class TvState:
    """One tv session's screen (Dragon's ``_Client`` minus its socket, talks and streams)."""
    session_id: str = ""
    device: str = ""
    session_live: bool = False     # live owner session (opened by star)
    shown: str | None = None       # question id on screen, not wiped
    last: str | None = None        # last id ever shown here: star after a wipe/blank re-shows it if pending
    show_seq: int = 0              # bumped on every show and whenever ``shown`` changes
    shown_at: float = 0.0          # engine clock when ``shown`` last changed
    shown_digest: str | None = None  # content digest of the card ``_show`` last sent
    seen: dict[str, tuple[str, float]] = field(default_factory=dict)  # id -> (digest read to the end, when)
    epoch: int = 0                 # bumped whenever the screen is wiped / the session ends
    cue_at: float | None = None    # clock time of the last spoken arrival line
    clear: bool = False            # last screen state sent was ``clear`` (all clear); a new item wakes it
    wake_at: float | None = None   # clock time of the last spoken wake line
    say_until: float = 0.0         # clock time the last spoken line should have finished playing
    recap_at: float | None = None  # clock time of the last spoken open recap
    alive_at: float | None = None  # last control{scrolling} that counted as activity
    alive_n: int = 0               # how many counted for the card on screen
    busy_said_at: float | None = None  # clock time of the last spoken SAY_AGAIN (Task 5)
    layout: str = "quiet"          # "quiet" (the card view) or "regular" (the embedded desk)
    audio_busy: bool = False       # an audio frame is being transcribed (Task 5)
    talking: bool = False          # a talk turn for this screen is running (4c Task 5)
    attached: bool = False         # a live /api/events stream
    next_seq: Callable[[], int] | None = field(default=None, repr=False)  # the engine's counter, if any

    def end_session(self) -> None:
        self.session_live = False
        self.clear = False  # a later "all clear" sets it again; an ended session never wakes with speech
        self.set_shown(None, self.shown_at)
        self.seen.clear()
        self.epoch += 1

    def set_shown(self, qid: str | None, now: float) -> None:
        """Change what is on screen. Any show (even of the same id) bumps ``show_seq``; None over None does not.

        ``shown_at`` (the dwell clock) restarts only when the id changes: re-showing the id already on
        screen (star, a strip refresh) keeps it running."""
        if qid is None and self.shown is None:
            return
        if qid != self.shown:
            self.shown_at = now
        self.shown = qid
        if qid is not None:
            self.last = qid
        self.show_seq = self.next_seq() if self.next_seq is not None else self.show_seq + 1


def _say_seconds(text: str, wav: bytes) -> float:
    """How long a spoken line plays: the WAV's length, never less than a reading-speed estimate."""
    est = 0.4 + 0.06 * len(text)
    if wav:
        try:
            with wave.open(io.BytesIO(wav)) as w:
                est = max(est, w.getnframes() / float(w.getframerate() or 1))
        except (wave.Error, EOFError, OSError):
            pass
    return est


class VoiceEngine:
    def __init__(self, store, hub, vcfg: VoiceConfig, *, desk_lock: threading.Lock, runner=None,
                 speaker=None, transcriber=None, state_dir: Path | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 wallclock: Callable[[], datetime] = _clock.now, executor=None,
                 sync: bool | None = None, talks=None, talk_executor=None, answer_hooks=None,
                 quiet_hours: str = "", capability_words=None):
        self.store = store
        self.hub = hub
        self.vcfg = vcfg
        self.desk_lock = desk_lock
        self.runner = runner
        # Owner adapters' answer hooks (source -> hook, ``adapters.plugin.answer_hooks``), handed to
        # ``answer_item`` on the hold commit; laptop and draft answers never call hooks.
        self.answer_hooks = answer_hooks
        self.speaker = speaker if speaker is not None else SilentSpeaker()
        self.transcriber = transcriber if transcriber is not None else NoTranscriber()
        self.state_dir = Path(state_dir) if state_dir is not None else None
        self.clock = clock
        self.wallclock = wallclock
        # The top-level quiet_hours (Plan 5b): the window when voice.quiet_hours is "".
        self.quiet_hours = quiet_hours
        # v0.12.0 D7: the surface's capability words (config surface.capability_words); a recipe's needs
        # keep only these.
        self.capability_words = tuple(capability_words if capability_words is not None
                                      else DEFAULT_SURFACE.capability_words)
        self._own_executor = executor is None
        self._executor = executor if executor is not None else ThreadPoolExecutor(
            2, thread_name_prefix="dragonos-tts")
        self._lock = threading.RLock()
        self._depth = 0
        self._out: list[tuple] = []         # ("frame", state, frame) | ("say", state, text), sent after release
        # The ordered sender: batches in lock order; one deliverer at a time (``_sending``).
        self._sync = (executor is not None) if sync is None else sync
        self._batches: collections.deque = collections.deque()
        self._send_cond = threading.Condition()
        self._sending = False
        self._sender: threading.Thread | None = None
        self._sender_stop = False
        self._queue: list[Question] = []
        self._digests: dict[str, str] = {}  # id -> content digest of the queued version
        self._tvs: dict[str, TvState] = {}  # tv session id -> its screen
        # One show_seq counter for every TvState, so a seq is never handed out twice: words said at an old
        # seq never match a re-show after a stream drop (the state is gone, the page still has its seq).
        self._show_seq = itertools.count(1)
        self.selected: dict[str, str] = {}  # id -> option the owner focused (OK on a chip); never a verdict
        self._last_activity = clock()
        self._wiped = False
        # Answers held for undo, those being committed, the last answer (engine-wide, as in Dragon), remarks
        # said on a card (the answer's text), each device's set-aside list, the tts failure streak.
        self._hold = UndoHold(UNDO_S, clock=clock)
        # v0.12.2 G1 (ledger R2): answers held from the phone and desk lists. A sibling of ``_hold``, never
        # ``_last``: the TV's "undo" and Back never reach it, and a list undo never reaches a TV hold.
        self._list_hold = UndoHold(UNDO_S, clock=clock)
        self._committing: dict[str, Held] = {}
        self._last: Held | str | None = None
        self._remarks: dict[str, list[str]] = {}
        self._aside: dict[str, SetAside] = {}
        self._tts_failing = False
        self._deferred: list[Callable[[], None]] = []  # laptop commits and talk calls, run after the lock
        # Talk (4c Task 5, voice.converse.Talks): turns, prewarms and drops run on one "dragonos-talk" thread.
        self.talks = talks
        self._own_talk_executor = talks is not None and talk_executor is None
        self._talk_executor = (ThreadPoolExecutor(1, thread_name_prefix="dragonos-talk")
                               if self._own_talk_executor else talk_executor)
        self._talk_pending = 0  # talk turns submitted and not answered yet
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._closed = False
        hub.add_listener(on_attach=self._on_attach, on_detach=self._on_detach,
                         on_store_event=self._on_store_event)
        self.refresh()

    # -- lifecycle --------------------------------------------------------
    def start(self) -> None:
        """Refresh (a store change before the hub's bus was bound) and start the tick thread (every TICK_S)."""
        if self._thread is not None:
            return
        self.refresh()
        self._thread = threading.Thread(target=self._run, name="dragonos-voice", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(TICK_S):
            try:
                self.tick()
            except Exception:  # noqa: BLE001 - the tick thread keeps running
                log.exception("voice: tick failed")

    def close(self) -> None:
        """Stop the tick thread, commit every held answer (never dropped), send what is queued, stop the
        sender and the speech executor; later hub callbacks are ignored. Idempotent."""
        self._closed = True
        self._stop.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=5)
        with self._op():
            held = self._take(self._hold.flush()) + self._take(self._list_hold.flush())
        for h in held:
            try:
                self._commit(h)
            except Exception:  # noqa: BLE001 - one failure never skips the rest or the sender shutdown
                log.exception("voice: closing: the commit of %s failed after its answer", h.item_id)
        self.drain(timeout=SYNTH_TIMEOUT_S)
        with self._send_cond:
            self._sender_stop = True
            self._send_cond.notify_all()
        if self._sender is not None and self._sender is not threading.current_thread():
            self._sender.join(timeout=5)
        if self._own_executor:
            self._executor.shutdown(wait=False, cancel_futures=True)
        if self._own_talk_executor:
            self._talk_executor.shutdown(wait=False, cancel_futures=True)

    # -- locking and the outbox ---------------------------------------------
    @contextmanager
    def _op(self):
        """Hold the engine lock; the outermost one queues what it collected as one batch (still under the
        lock, so batch order is lock order), and in sync mode delivers it after the lock is released."""
        queued = False
        try:
            with self._lock:
                self._depth += 1
                try:
                    yield
                finally:
                    self._depth -= 1
                    if self._depth == 0 and self._out:
                        out, self._out = self._out, []
                        self._enqueue(out)
                        queued = True
        finally:
            if queued and self._sync and not self._lock._is_owned():
                self._deliver()

    def _enqueue(self, batch: list[tuple]) -> None:
        """Put one batch on the FIFO (the caller holds the engine lock: engine lock, then the send lock)."""
        with self._send_cond:
            self._batches.append(batch)
            self._send_cond.notify_all()
            if not self._sync and self._sender is None and not self._sender_stop:
                self._sender = threading.Thread(target=self._sender_run, name="dragonos-voice-send",
                                                daemon=True)
                self._sender.start()

    def _next_batch(self) -> list[tuple] | None:
        """Claim the next batch for delivery, or None (and release the claim) when the FIFO is empty."""
        with self._send_cond:
            if self._batches:
                self._sending = True
                return self._batches.popleft()
            self._sending = False
            self._send_cond.notify_all()
            return None

    def _deliver(self) -> None:
        """Sync mode: deliver every queued batch in order, unless another thread is already doing so."""
        with self._send_cond:
            if self._sending:
                return  # that thread takes this batch too, in order
            self._sending = True
        try:
            while (batch := self._next_batch()) is not None:
                self._flush(batch)
        except BaseException:
            with self._send_cond:
                self._sending = False
                self._send_cond.notify_all()
            raise

    def _sender_run(self) -> None:
        """The sender thread: batches in FIFO order, one at a time."""
        while True:
            with self._send_cond:
                while not self._batches and not self._sender_stop:
                    self._send_cond.wait()
                if not self._batches:
                    return
                self._sending = True
                batch = self._batches.popleft()
            try:
                self._flush(batch)
            except Exception:  # noqa: BLE001 - the sender keeps running
                log.exception("voice: sending frames failed")
            finally:
                with self._send_cond:
                    self._sending = False
                    self._send_cond.notify_all()

    def drain(self, timeout: float | None = None) -> bool:
        """Wait until every queued batch is sent (sync mode: send them here); False on timeout."""
        if self._sync or self._sender is None:
            if not self._lock._is_owned():
                self._deliver()
            with self._send_cond:
                return not self._batches
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._send_cond:
            while self._batches or self._sending:
                left = None if deadline is None else deadline - time.monotonic()
                if left is not None and left <= 0:
                    return False
                self._send_cond.wait(left)
        return True

    def _send(self, st: TvState, frame: dict) -> None:
        encode(frame)  # validate: a malformed frame is a bug here, never the client's problem
        self._out.append(("frame", st, frame))

    def _say(self, st: TvState, text: str) -> None:
        self._out.append(("say", st, text))
        self._touch()

    def _flush(self, out: list[tuple]) -> None:
        for kind, st, payload in out:
            if kind == "frame":
                self.hub.send(st.session_id, payload)
                continue
            wav = self._synthesize(payload)
            self.hub.send(st.session_id, {"type": "say", "text": payload,
                                          "wav_b64": base64.b64encode(wav).decode("ascii") if wav else ""})
            with self._lock:
                st.say_until = self.clock() + _say_seconds(payload, wav)
                self._touch()

    def _synthesize(self, text: str) -> bytes:
        """The line's WAV, synthesized on the executor (never under the engine lock); b"" = caption only."""
        if not self.vcfg.tts:
            return b""
        try:
            wav = self._executor.submit(self.speaker.synthesize, text).result(timeout=SYNTH_TIMEOUT_S)
        except Exception as e:  # noqa: BLE001 - SpeechError, a timeout or a broken backend: caption only
            if not self._tts_failing:  # one warning per failure streak
                log.warning("voice: tts failed, caption only: %s", e)
            self._tts_failing = True
            return b""
        self._tts_failing = False
        return wav if isinstance(wav, bytes) else b""

    def _touch(self) -> None:
        self._last_activity = self.clock()
        self._wiped = False

    # -- sessions -----------------------------------------------------------
    def state(self, session_id: str) -> TvState | None:
        """The screen of a tv session (None for unknown and non-tv sessions)."""
        with self._lock:
            return self._tvs.get(session_id)

    def _tv(self, session: Session) -> TvState | None:
        """``session``'s screen, made on first use; None for desk and phone sessions."""
        if session.mode != "tv":
            return None
        st = self._tvs.get(session.id)
        if st is None:
            st = self._tvs[session.id] = TvState(session_id=session.id, device=session.device,
                                                 next_seq=self._next_show_seq)
        return st

    def _next_show_seq(self) -> int:
        """The next show_seq for any screen (called under the engine lock)."""
        return next(self._show_seq)

    def _on_attach(self, session: Session, resync: bool) -> None:
        """A tv stream opened. With ``resync`` (a new page, or a reconnect out of the ring) the screen starts
        over: an existing state ends its session and goes back to quiet (``layout{quiet}`` first), then the
        config and the front question (or the strip), as Dragon did on every connect. A replayed stream keeps
        its state and gets the front only when its quiet screen shows nothing."""
        if self._closed or session.mode != "tv":
            return
        with self._op():
            existed = session.id in self._tvs
            st = self._tv(session)
            st.attached = True
            self._touch()
            if resync and existed:
                st.end_session()
                st.layout = "quiet"
                self._send(st, {"type": "layout", "name": "quiet"})
            if resync:
                self._send(st, {"type": "config", "phrase": self.vcfg.phrase})  # the chips say this phrase
            if resync or (st.shown is None and st.layout == "quiet"):
                vis = self.visible(st.device)
                if vis:
                    self._show(st, vis[0])
                else:
                    self._sync_queue(st)

    def _on_detach(self, session: Session) -> None:
        """The tv stream closed: the owner session ends with it (Dragon dropped the client)."""
        if self._closed or session.mode != "tv":
            return
        with self._op():
            st = self._tvs.pop(session.id, None)
            if st is not None:
                st.end_session()

    def _on_store_event(self, event) -> None:
        if self._closed or getattr(event, "kind", None) not in ("item", "lane"):
            return
        self.refresh()

    # -- the queue ----------------------------------------------------------
    def refresh(self) -> None:
        """Rebuild the queue from the store and reconcile every screen with it: an id gone is withdrawn, a
        new id arrives (banner, wake, line), an id whose content changed is re-shown where it is shown."""
        with self._op():
            # v0.14.6: notices (acknowledge-only flags, ``dragonos.notices``) stay off the TV: not
            # in the queue, so not on the strip, the badge, navigation or the open recap; the phone lists them
            items = decisions(self.store.list_items(state="needs-owner"))
            # Hubs build Phase 7b: mail items (untrusted mail text, Gmail links, answered by email) stay off the TV
            items = [i for i in items if not is_mail_source(i.source)]
            # Plan 5c: the TV question is the card; project display names read once per refresh, the
            # card's age dated by the wall clock (UTC).
            names = {p.slug: p.name for p in self.store.list_projects()}
            now = self.wallclock().astimezone(timezone.utc)
            fresh = questions_from_items(
                [item_json(i, project_name=names.get(i.project) if i.project else None, now=now)
                 for i in items], now=now) + questions_from_lanes(
                laptop.lane_pairs(self.store, self.runner), deny_tools=self.vcfg.deny_tools,
                mcp_tools=self.vcfg.mcp_tools)
            by_id = {q.id: q for q in fresh}
            old_ids = [q.id for q in self._queue]
            kept = [by_id[i] for i in old_ids if i in by_id]
            added = [q for q in fresh if q.id not in set(old_ids)]
            gone = [i for i in old_ids if i not in by_id]
            changed = [q for q in kept if self._digests.get(q.id) != self._digest(q)]
            # A new laptop or lane question goes after the queued ones, ahead of everything else (Dragon).
            self._queue = sorted(kept + added, key=lambda q: q.source != "laptop")
            self._digests = {q.id: self._digest(q) for q in self._queue}
            for qid in gone:
                self._withdraw(qid)
            for q in changed:
                for st in list(self._tvs.values()):
                    if st.shown == q.id:
                        self._show(st, q)
            for q in added:
                self._after_enqueue(q)

    def _held_ids(self) -> set[str]:
        """Ids whose answer is held for undo or being committed: out of every screen, strip and badge."""
        return self._hold.ids() | self._list_hold.ids() | set(self._committing)

    def _aside_for(self, device: str) -> SetAside:
        aside = self._aside.get(device)
        if aside is None:
            path = None
            if self.state_dir is not None and DEVICE_NAME_RE.fullmatch(device):
                path = self.state_dir / "devices" / f"{device}.yml"
            aside = self._aside[device] = SetAside(path)
        return aside

    def _set_aside_ids(self, device: str) -> set[str]:
        """Ids this device set aside (card-only), while the item keeps the nonce it was set aside with."""
        return self._aside_for(device).ids({q.id: q.nonce for q in self._queue})

    def visible(self, device: str) -> list[Question]:
        """What ``device`` shows (strip, badge, navigation): the queue minus held and set-aside ids."""
        with self._lock:
            hidden = self._held_ids() | self._set_aside_ids(device)
            return [q for q in self._queue if q.id not in hidden]

    def _pending(self, qid: str | None) -> Question | None:
        return next((q for q in self._queue if q.id == qid), None) if qid is not None else None

    def _visible_q(self, st: TvState, qid: str | None) -> Question | None:
        return next((q for q in self.visible(st.device) if q.id == qid), None) if qid is not None else None

    def _quiet(self) -> bool:
        """Inside voice.quiet_hours, or the top-level quiet_hours when that is "" (local time)."""
        spec = self.vcfg.quiet_hours or self.quiet_hours
        if not spec:
            return False
        now = self.wallclock()
        return in_quiet_hours(spec, now.hour, now.minute)

    def _withdraw(self, qid: str) -> None:
        """``qid`` left the queue unanswered here (answered at the desk, dropped, edited away): a screen that
        showed it gets the next question, or a wipe when nothing is left."""
        self.selected.pop(qid, None)
        self._remarks.pop(qid, None)  # a re-filed item starts without the old filing's remarks
        if self.talks is not None:
            self._talk_submit(self.talks.drop, qid)
        for st in list(self._tvs.values()):
            if st.shown == qid:
                vis = self.visible(st.device)
                if vis:
                    self._show(st, vis[0])
                else:
                    st.set_shown(None, self.clock())
                    st.seen.clear()
                    self._send(st, {"type": "wipe"})
                    self._send(st, {"type": "screen", "state": "black"})
        self._sync_queue()

    def _after_enqueue(self, q: Question) -> None:
        quiet = self._quiet()
        woken = [st for st in self._tvs.values() if st.clear and self._pending(st.shown) is None]
        self._push_to_idle_screens(live_only=quiet)
        self._cue_arrival(q, speak=not quiet)
        now = self.clock()
        for st in woken:  # all clear (or faded from it): banner + spoken line
            if self._tvs.get(st.session_id) is not st or st.shown != q.id:
                continue
            self._send(st, {"type": "notice", "text": arrival_notice(q)})
            if quiet or now < st.say_until:
                continue  # never talk over the dragon; the banner says it
            if st.wake_at is not None and now - st.wake_at < WAKE_CUE_S:
                continue
            st.wake_at = st.cue_at = now
            self._say(st, arrival_line(q))

    def _cue_arrival(self, q: Question, *, speak: bool = True) -> None:
        """Owner sessions busy with another question get a banner (every time) and a short spoken line
        (rate-limited; never in quiet hours). The item on screen is never replaced."""
        now = self.clock()
        for st in list(self._tvs.values()):
            if st.layout == "regular":  # the desk view: the line only (the strip was synced), never a show
                if speak and (st.cue_at is None or now - st.cue_at >= ARRIVAL_CUE_S):
                    st.cue_at = now
                    self._say(st, arrival_line(q))
                continue
            if not st.session_live or st.shown == q.id or self._pending(st.shown) is None:
                continue
            self._send(st, {"type": "notice", "text": arrival_notice(q)})
            if not speak or (st.cue_at is not None and now - st.cue_at < ARRIVAL_CUE_S):
                continue
            st.cue_at = now
            self._say(st, arrival_line(q))

    # -- screens ------------------------------------------------------------
    def _digest(self, q: Question) -> str:
        """content_digest (Dragon's image branch is not ported: store items carry no image files)."""
        return content_digest(q)

    def _leave_regular(self, st: TvState) -> None:
        if st.layout == "regular":
            st.layout = "quiet"
            self._send(st, {"type": "layout", "name": "quiet"})

    def _show(self, st: TvState, q: Question) -> None:
        self._leave_regular(st)
        st.clear = False
        if q.id != st.shown:
            st.alive_n = 0
        st.set_shown(q.id, self.clock())
        st.shown_digest = self._digest(q)
        self._touch()
        self._send(st, question_frame(q, st.show_seq, st.shown_digest, phrase=self.vcfg.phrase))
        self._sync_queue(st)

    def _queue_frame(self, st: TvState) -> dict:
        current = st.shown if self._visible_q(st, st.shown) is not None else None
        items = [{**queue_item_to_wire(p), "label": source_label(p)} for p in self.visible(st.device)]
        return {"type": "queue", "items": items, "current": current}

    def _sync_queue(self, *states: TvState) -> None:
        """Send the queue strip (this device's visible order + the screen's current id), default every screen."""
        for st in states or list(self._tvs.values()):
            self._send(st, self._queue_frame(st))

    def _push_to_idle_screens(self, *, live_only: bool = False) -> None:
        """Show the front question to every screen with nothing current; sync every strip.
        ``live_only`` (quiet hours): screens without an owner session stay dark. Regular-layout screens get
        the strip only: they go back to quiet on the idle wipe, ``quiet``, ``blank`` or a navigation key."""
        rest = []
        for st in list(self._tvs.values()):
            if st.layout == "regular":  # an arrival never pulls the desk view back to quiet
                rest.append(st)
                continue
            vis = self.visible(st.device)
            front = vis[0] if vis else None
            if self._pending(st.shown) is None and front is not None and (st.session_live or not live_only):
                self._show(st, front)  # syncs that screen's strip
                continue
            if self._pending(st.shown) is None:
                st.set_shown(None, self.clock())
            rest.append(st)
        if rest:
            self._sync_queue(*rest)

    # -- idle ---------------------------------------------------------------
    def _idle_limit(self) -> float:
        """idle_reading_s while some owner session shows a visible question, else idle_s."""
        reading = any(st.session_live and self._visible_q(st, st.shown) is not None
                      for st in self._tvs.values())
        return max(self.vcfg.idle_s, self.vcfg.idle_reading_s) if reading else self.vcfg.idle_s

    def tick(self) -> None:
        """The idle wipe: after the idle limit every screen is wiped and every session ends; the dim mark stays
        up while items wait (black when nothing does); regular screens go back to quiet first."""
        if self._closed:
            return
        self._commit_due()
        with self._op():
            attached = [st for st in self._tvs.values() if st.attached]
            if (not attached or self._wiped or self._talk_pending
                    or self.clock() - self._last_activity < self._idle_limit()):
                return
            self._wiped = True
            log.info("voice: idle, wiping screens and ending sessions")
            for st in list(self._tvs.values()):
                state = "mark" if self.visible(st.device) else "black"
                self._leave_regular(st)
                st.end_session()
                self._send(st, {"type": "wipe"})
                self._send(st, {"type": "screen", "state": state})
            self._sync_queue()

    # -- control ------------------------------------------------------------
    def control(self, session: Session, action: str, index: int | None = None) -> None:
        """A remote key (``control{action, index?}``); desk and phone sessions are ignored."""
        if action == "undo" and session.mode == "tv" and not self._closed:
            self._commit_due()  # as for the spoken "undo": a hold past its window goes in first (too late)
        with self._op():
            st = self._tv(session)
            if st is not None:
                self._control(st, action, index)
            deferred, self._deferred = self._deferred, []
        self._run_deferred(deferred)

    def _control(self, st: TvState, action: str, index: int | None = None) -> None:
        if action == "scrolling":  # the client is auto-scrolling a long card: the owner is reading
            q = self._pending(st.shown)
            read = q is not None and st.seen.get(q.id, ("",))[0] == st.shown_digest
            now = self.clock()
            if (st.session_live and q is not None and not read and st.alive_n < SCROLL_ALIVE_MAX
                    and (st.alive_at is None or now - st.alive_at >= SCROLL_ALIVE_MIN_S)):
                st.alive_at = now
                st.alive_n += 1
                self._touch()
            return
        if action in ("blank", "wiped"):
            # blank: the owner's key (or voice), echoed back as wipe + black. wiped: the client already
            # wiped its own screen (idle) and only tells us; nothing is echoed. A wiped while a talk turn
            # runs for this screen is ignored (the client does not wipe while thinking or talking; Dragon).
            if action == "wiped" and st.talking:
                log.info("voice: wiped ignored: a talk turn is running for this screen")
                return
            st.end_session()
            if action == "blank":
                self._leave_regular(st)
                st.clear = False
                self._send(st, {"type": "wipe"})
                self._send(st, {"type": "screen", "state": "black"})
            self._sync_queue(st)
        elif action == "star":
            opened = not st.session_live
            st.session_live = True
            self._touch()
            if opened and self._talk_on():  # a new session: a fresh free talk, and one warm process
                talks = self.talks
                self._deferred.append(lambda: self._talk_submit(talks.drop, None))
                self._deferred.append(lambda: self._talk_submit(talks.prewarm))
            shown = self._visible_q(st, st.shown) or self._visible_q(st, st.last)
            if shown is not None:
                self._show(st, shown)  # re-sent (or the last item back after a wipe/blank)
                if opened:  # the dwell means "readable since the owner session opened"
                    st.shown_at = self.clock()
                    self._recap(st, shown)
                return
            vis = self.visible(st.device)
            if vis:
                self._show(st, vis[0])
                if opened:
                    self._recap(st, vis[0])
            else:
                st.set_shown(None, self.clock())
                st.clear = False
                self._send(st, {"type": "wipe"})
                # live: the client keeps its session flag after the wipe
                self._send(st, {"type": "screen", "state": "pending", "live": True})
                self._sync_queue(st)
        elif action in ("later", "next"):
            self._advance(st, +1)
        elif action == "previous":
            self._advance(st, -1)
        elif action == "goto":
            self._goto(st, index or 0)
        elif action == "regular":
            st.layout = "regular"
            self._send(st, {"type": "layout", "name": "regular"})
            st.set_shown(None, self.clock())
            self._sync_queue(st)
        elif action == "quiet":
            if st.layout == "regular":
                self._leave_regular(st)
                self._sync_queue(st)
        elif action == "details":
            self._details(st)
        elif action == "undo":  # Hearth B3: Back inside the window; the same rules and words as "undo"
            self._undo(st)
        # "zoom" is display-only on the client

    def _details(self, st: TvState) -> None:
        """Plan 5c B12: the raw text behind the shown card in a ``details`` frame (P2: never on the question
        frame). No ledger line, no note, no answer; with nothing on screen, said so."""
        q = self._visible_q(st, st.shown)
        if q is None:
            self._say(st, SAY_NO_DETAILS)
            return
        self._send(st, {"type": "details", "text": q.details or q.body})

    def _recap(self, st: TvState, shown: Question) -> None:
        """The session just opened with items waiting: one short line, at most once per RECAP_S."""
        if not self.vcfg.open_recap:
            return
        now = self.clock()
        if st.recap_at is not None and now - st.recap_at < RECAP_S:
            return
        st.recap_at = now
        n = len(self.visible(st.device))
        label = source_label(shown)
        title = shown.title[len(label) + 3:] if shown.title.startswith(f"{label} · ") else shown.title
        self._say(st, recap_line(n, short(title, 50)))

    def _advance(self, st: TvState, step: int = 1) -> None:
        """DOWN/``next`` (+1) or UP/``previous`` (-1): show the neighbouring question, wrapping.

        With nothing besides the shown one: a live session hears SAY_ALL_DONE and ends on the mark (all clear
        when the queue is empty); without a session the screen just goes black."""
        vis = self.visible(st.device)
        if not any(p.id != st.shown for p in vis):
            if st.session_live:
                self._say(st, SAY_ALL_DONE)
                if not vis:
                    self._all_clear(st)  # black is for blank/idle
                    return
                st.end_session()  # the last item is still queued: not "nothing waiting"
                self._send(st, {"type": "screen", "state": "mark"})
            else:
                st.set_shown(None, self.clock())
                st.seen.clear()
                self._send(st, {"type": "screen", "state": "black"})
            self._sync_queue(st)
            return
        ids = [p.id for p in vis]
        if st.shown in ids:
            nxt = (ids.index(st.shown) + step) % len(ids)
        else:
            nxt = 0 if step > 0 else len(ids) - 1
        self._show(st, vis[nxt])

    def _all_clear(self, st: TvState, *, end: bool = True) -> None:
        """The queue emptied through ``later`` (ends the session) or an answer (``end=False``: the session
        stays live)."""
        if end:
            st.end_session()
        else:
            st.set_shown(None, self.clock())
        st.clear = True
        self._send(st, {"type": "screen", "state": "clear", "live": st.session_live})
        self._sync_queue(st)

    def _after_answer(self, st: TvState) -> None:
        """After an answer on ``st`` (Task 5): the next item where screens are free, or all clear on ``st``."""
        if not self.visible(st.device):
            self._all_clear(st, end=False)
        self._push_to_idle_screens()

    def _goto(self, st: TvState, n: int) -> None:
        """Show queue position ``n`` (1-based, as numbered in the strip); out of range just says so."""
        vis = self.visible(st.device)
        if 1 <= n <= len(vis):
            self._show(st, vis[n - 1])
        else:
            self._say(st, SAY_NO_ITEM.format(n=n))

    def _nav(self, st: TvState, cmd: tuple[str, int | None]) -> None:
        """A spoken remote key (``gate.nav_command``); Task 5's utterances call it."""
        name, n = cmd
        if name == "next":
            self._advance(st, +1)
        elif name == "previous":
            self._advance(st, -1)
        elif name == "goto":
            self._goto(st, n or 0)
        elif name in ("zoom", "unzoom"):
            self._send(st, {"type": "view", "zoom": name == "zoom"})
        elif name in ("scroll_down", "scroll_up"):
            self._send(st, {"type": "scroll", "dir": "down" if name == "scroll_down" else "up"})
        elif name == "blank":
            self._control(st, "blank")
        elif name == "details":
            self._control(st, "details")

    # -- read to the end ----------------------------------------------------
    def seen(self, session: Session, shown_id: Any, show_seq: Any) -> None:
        """The client had the bottom of ``shown_id`` on screen at ``show_seq``. Only the current screen counts:
        a stale id or seq is ignored (the client re-sends after a re-show)."""
        if not isinstance(shown_id, str) or not isinstance(show_seq, int) or isinstance(show_seq, bool):
            raise ValueError("shown_id must be a string and show_seq an integer")
        with self._op():
            st = self._tvs.get(session.id) if session.mode == "tv" else None
            if st is None:
                return
            q = self._pending(st.shown)
            if q is None or shown_id != q.id or show_seq != st.show_seq or st.shown_digest is None:
                log.info("voice: seen for %s@%s ignored (screen is %s@%s)", shown_id, show_seq, st.shown,
                         st.show_seq)
                return
            prev = st.seen.get(q.id)
            if prev is not None and prev[0] == st.shown_digest:
                return  # already read: keep the first time (a re-sent seen must not move it later)
            st.seen[q.id] = (st.shown_digest, self.clock())

    def _unread(self, st: TvState, q: Question, option_id: str | None, at: float) -> bool:
        """True if ``option_id`` is locked and ``q`` as it is now had not been read to the end on this screen by
        the time the words were spoken (``at``)."""
        if not option_locked(q, option_id):
            return False
        seen = st.seen.get(q.id)
        return seen is None or seen[0] != self._digest(q) or seen[1] > at

    # -- utterances and audio (Dragon ``_utterance``, ``_audio``) --------------------------------------
    def utterance(self, session: Session, text: str, shown_id: str | None, show_seq: int | None) -> str:
        """Route one owner utterance said over ``shown_id`` at ``show_seq`` (what the client showed); returns
        the route name. Desk and phone sessions, and anything after ``close``, are ignored ("ignored")."""
        if session.mode != "tv" or self._closed:
            return "ignored"
        self._commit_due()  # a hold past its window goes in first: "undo" after it is too late
        with self._op():
            if self._closed:  # close() flushed the holds under this lock: never hold one after it
                return "ignored"
            st = self._tv(session)
            route = self._utterance(st, text, shown_id, show_seq, self.clock())
            deferred, self._deferred = self._deferred, []
        self._run_deferred(deferred)
        return route

    def audio(self, session: Session, pcm: bytes, rate: int, shown_id: str | None,
              show_seq: int | None) -> tuple[str, str]:
        """Transcribe ``pcm`` (outside the engine lock) and route the words as an utterance; returns (route,
        transcript). One audio at a time per session: a second one while the first runs is
        ``EngineError(429, busy)`` and a spoken SAY_AGAIN at most once per BUSY_SAY_S."""
        if session.mode != "tv" or self._closed:
            return "ignored", ""
        self._commit_due()
        with self._op():
            st = self._tv(session)
            if st.audio_busy:
                now = self.clock()
                if st.busy_said_at is None or now - st.busy_said_at >= BUSY_SAY_S:
                    st.busy_said_at = now
                    self._say(st, SAY_AGAIN)
                raise EngineError(429, {"error": "busy"})
            st.audio_busy = True
            at = self.clock()  # the words were spoken by now: a seen arriving during transcription is later
            self._touch()
        try:
            try:
                text = self.transcriber.transcribe(pcm, rate)
            except Exception as e:  # noqa: BLE001 - a broken backend hears nothing
                log.warning("voice: transcription failed: %r", e)
                text = ""
        finally:
            with self._lock:
                st.audio_busy = False
        with self._op():
            if self._closed:  # closed during transcription: the holds are already flushed
                return "ignored", text if isinstance(text, str) else ""
            st = self._tv(session)
            if not isinstance(text, str) or not text.strip():
                self._say(st, SAY_MISSED)
                return "missed", ""
            route = self._utterance(st, text, shown_id, show_seq, at)
            deferred, self._deferred = self._deferred, []
        self._run_deferred(deferred)
        return route, text

    def _utterance(self, st: TvState, text: str, shown_id: str | None, show_seq: int | None,
                   at: float) -> str:
        """Dragon ``_utterance`` for store items. The words count only for the screen the client named:
        a ``show_seq`` or ``shown_id`` that is not this screen's gets SAY_CHANGED, and a verdict also needs
        both, naming the shown card."""
        self._touch()
        if not st.session_live:
            shown_id, show_seq = self._open_implicit(st, shown_id, show_seq)
        if len(text) > MAX_UTTERANCE_CHARS:
            self._say(st, SAY_TOO_LONG)
            return "too_long"
        if not text.strip():
            self._say(st, SAY_MISSED)
            return "missed"
        if is_help(text):  # UX-11: anywhere, whatever is on screen
            self._help(st)
            return "help"
        if is_undo(text):  # UX-8: the last answer, whatever is on screen now
            self._undo(st)
            return "undo"
        if (layout := layout_command(text)) is not None:
            self._control(st, layout)
            return "layout"
        if (show_seq is not None and show_seq != st.show_seq) or (shown_id is not None and shown_id != st.shown):
            log.info("voice: utterance for a screen that changed (said for %s@%s, now %s@%s)", shown_id,
                     show_seq, st.shown, st.show_seq)
            self._say(st, SAY_CHANGED)
            return "changed"
        if st.shown is None:
            if (cmd := nav_command(text, None)) is not None:
                self._nav(st, cmd)
                return "nav"
            if drafts.trigger(text) is not None:
                return self._draft_open(st, text)
            if self._talk_on():
                if self._talk_busy(st):
                    return "busy"
                return self._talk(st, None, "", text) if self._free_note(st, text, noted=False) else "note"
            self._free_note(st, text)
            return "note"
        q = self._visible_q(st, st.shown)
        if q is None:
            st.set_shown(None, self.clock())
            self._say(st, SAY_GONE)
            self._sync_queue(st)
            return "gone"
        if q.source == "laptop":
            return self._laptop(st, q, text, shown_id, show_seq, at)
        if drafts.trigger(text) is not None:
            return self._draft_open(st, text)
        if is_draft_question(q):
            return self._draft_card(st, q, text, shown_id, show_seq, at)
        if (cmd := nav_command(text, q)) is not None:
            self._nav(st, cmd)
            return "nav"
        if self._near_miss(st, q, text):
            return "near"
        opt = is_approval(text, q, self.vcfg.phrase)
        if opt is None:
            choice = card_only_choice(text, q, self.vcfg.phrase)
            if choice is not None:
                return self._card_only(st, q, choice, shown_id)
            if self._talk_on():
                if self._talk_busy(st):
                    return "busy"  # nothing saved: the owner says it again (Dragon)
                saved = self._card_note(st, q, text, noted=False)
                return self._talk(st, q.id, seed_for(q), text) if saved else "note"
            self._card_note(st, q, text)
            return "note"
        if shown_id != q.id or not isinstance(show_seq, int) or isinstance(show_seq, bool):
            log.info("voice: approval for %s refused: the client did not name the shown card", q.id)
            self._say(st, SAY_CHANGED)
            return "changed"
        if self._unread(st, q, opt.id, at):
            log.info("voice: approval %s for %s refused: not read to the end", opt.id, q.id)
            self._say(st, SAY_UNREAD)
            return "unread"
        return self._approve(st, q, opt)

    def _open_implicit(self, st: TvState, shown_id: str | None,
                       show_seq: int | None) -> tuple[str | None, int | None]:
        """UX-9: words with no owner session open one (OK-to-talk is star). Returns the (shown_id, show_seq)
        to route the words against: a card still on screen is not re-sent (that would make the words stale);
        otherwise this is star, and the words count against what it shows only when the client showed
        nothing or that very id. A verdict still needs ``shown_id`` to name the card."""
        log.info("voice: utterance with no owner session: opening one")
        if st.shown is not None and self._visible_q(st, st.shown) is not None:
            st.session_live = True
            st.shown_at = self.clock()
            self._touch()
            return shown_id, show_seq
        self._control(st, "star")
        if shown_id is None or shown_id == st.shown:
            return shown_id, (st.show_seq if show_seq is not None else None)
        return shown_id, show_seq

    def _help(self, st: TvState) -> None:
        """UX-11: the help card and the short spoken list. No note, nothing answered."""
        phrase = normalize(self.vcfg.phrase) or self.vcfg.phrase
        self._send(st, {"type": "help", "lines": [line.format(phrase=phrase) for line in HELP_LINES]})
        self._say(st, SAY_HELP.format(phrase=phrase))

    def _near_miss(self, st: TvState, q: Question, text: str) -> bool:
        """UX-4: a mangled phrase gets "Did you mean ...? Say it again." and nothing else. True if handled."""
        words = near_miss(text, q, self.vcfg.phrase)
        if words is None:
            return False
        log.info("voice: near miss of the phrase on %s: suggesting %r", q.id, words)
        phrase = normalize(self.vcfg.phrase)
        self._say(st, SAY_DID_YOU_MEAN.format(words=words) if words else SAY_PHRASE_AND_CHIP.format(phrase=phrase))
        return True

    # -- answers, the undo hold and its commit ------------------------------------------------------------
    def _approve(self, st: TvState, q: Question, opt) -> str:
        """A verdict on the shown card: re-read the item (the store is authoritative), then hold the answer
        for UNDO_S. The item leaves every screen at once; ``_commit`` sends it through ``answer_item``."""
        try:
            item = self.store.get(q.id)
        except KeyError:
            item = None
        if item is None or item.state != "needs-owner" or item.updated != q.nonce:
            log.info("voice: %s no longer needs the owner as shown: not held", q.id)
            self._move_last(LAST_PASSED_ON)  # undo never reaches back past it to an older answer
            self.refresh()
            self._say(st, SAY_ALREADY_ANSWERED)
            return "gone"
        label = str(opt.label or opt.id).strip()
        held = self._hold.hold(q.id, opt.id, " / ".join(self._remarks.get(q.id, ())), q.nonce, q.title, label,
                               tv=st.device)
        self._move_last(held, st)  # this TV's strip is replaced by the held frame below
        self.selected.pop(q.id, None)
        log.info("voice: %s answered %s by voice; held %.0f s for undo", q.id, opt.id, UNDO_S)
        self._say(st, SAY_DONE)
        # Hearth B3 (ledger R4): the answering TV shows the undo strip for the window
        self._send(st, {"type": "held", "label": label, "title": short(held.title, 40),
                        "ms": int(UNDO_S * 1000)})
        self._hide(q.id, st)
        self._after_answer(st)
        return "answer"

    def _hide(self, qid: str, st: TvState) -> None:
        """``qid`` was just held: every screen showing it lets go of it; another screen with nothing else
        left goes black (``st`` gets all clear from ``_after_answer``)."""
        now = self.clock()
        for other in list(self._tvs.values()):
            if other.shown != qid:
                continue
            other.set_shown(None, now)
            if other is not st and not self.visible(other.device):
                other.seen.clear()
                self._send(other, {"type": "wipe"})
                self._send(other, {"type": "screen", "state": "black"})

    def _undo(self, st: TvState) -> None:
        """UX-8: "undo" within UNDO_S of the last voice answer cancels its hold; the item is on screen again.
        Later than that, a card note, or nothing to undo: say so, change nothing."""
        last = self._last
        if last is None:
            self._say(st, SAY_NOTHING_TO_UNDO)
            return
        if last == LAST_LAPTOP:
            self._say(st, SAY_UNDO_LAPTOP)
            return
        if not isinstance(last, Held):
            self._say(st, SAY_UNDO_CANT)
            return
        if last.tv and last.tv != st.device:   # ledger R4: another TV's answer is not this TV's to undo
            self._say(st, SAY_NOTHING_TO_UNDO)
            return
        if last.item_id not in self._hold.ids() or self.clock() - last.at >= self._hold.window_s:
            self._last = None
            self._say(st, SAY_UNDO_LATE.format(label=last.label.lower()))
            return
        try:
            item = self.store.get(last.item_id)
        except KeyError:
            item = None
        q = self._pending(last.item_id)
        if q is None or item is None or item.state != "needs-owner" or item.updated != last.nonce:
            self._say(st, SAY_UNDO_CANT)  # answered or changed at the desk meanwhile; the hold goes in as is
            return
        taken = self._hold.take_last()  # the last answer is always the most recent hold
        assert taken is last, "the last answer is the most recent hold"
        self._last = None
        log.info("voice: answer %s=%s undone", last.item_id, last.option_id)
        self.refresh()
        self._show(st, q)
        self._sync_queue()
        self._say(st, SAY_UNDONE.format(title=short(last.title, 40).rstrip(".")))
        self._held_end()

    def _move_last(self, value, st: TvState | None = None) -> None:
        """Set the last answer (what "undo" names). When it moves off a hold that is still held, that hold can no
        longer be undone, so every TV but ``st`` (the new answerer, whose strip the next held frame replaces)
        drops its strip: Back on another TV must never undo an answer that is not that TV's (ledger R4)."""
        old = self._last
        self._last = value
        if isinstance(old, Held) and old is not value and old.item_id in self._hold.ids():
            for other in list(self._tvs.values()):
                if other is not st:
                    self._send(other, {"type": "held", "label": None})

    def _held_end(self) -> None:
        """The undo window closed (undone, committed or flushed): every TV drops its strip (ledger R4)."""
        for st in list(self._tvs.values()):
            self._send(st, {"type": "held", "label": None})

    def _take(self, held: list[Held]) -> list[Held]:
        """Mark ``held`` (just out of the hold) as being committed: still hidden until the commit is done."""
        for h in held:
            self._committing[h.item_id] = h
        return held

    def _commit_due(self) -> None:
        """Commit every hold past UNDO_S (outside the engine lock)."""
        with self._op():
            due = self._take(self._hold.due()) + self._take(self._list_hold.due())
        for h in due:
            try:
                self._commit(h)
            except Exception:  # noqa: BLE001 - one failure never skips the rest
                log.exception("voice: the commit of %s failed after its answer", h.item_id)

    def _commit(self, held: Held) -> None:
        """Commit one held answer: outside the engine lock, under the desk lock, through ``answer_item``
        (via ``held.via``: tv, or the list session's mode; expect_updated = the nonce it was said for). A
        refusal is ledgered on the item by dragonos ("<via> answer <option> not applied") and logged; then the
        queue is rebuilt. A list hold never touches ``_last`` or the TV strips, and publishes a change frame."""
        assert not self._lock._is_owned(), "lock order: never the desk lock under the engine lock"
        error = None
        tv_hold = held.via == "tv"
        with self.desk_lock:
            try:
                answer_item(self.store, self.runner, held.item_id, held.option_id, held.text, held.via,
                            expect_updated=held.nonce, hooks=self.answer_hooks)
            except AnswerError as e:
                error = str(e.body.get("error", e.status))
            except Conflict:
                error = "stale"
            except Exception:  # noqa: BLE001 - the tick and close keep going; the ledger says what happened
                log.exception("voice: committing the %s answer on %s failed", held.via, held.item_id)
                error = "internal error"
            if error is not None:
                try:
                    self.store.get(held.item_id)
                except KeyError:
                    pass
                except Exception:  # noqa: BLE001 - nothing more can be recorded
                    log.exception("voice: could not read %s after a failed commit", held.item_id)
                else:
                    try:
                        self.store.ledger(held.item_id, by="dragonos",
                                          note=f"{held.via} answer {held.option_id} not applied: {error}")
                    except Exception:  # noqa: BLE001 - the warning below still says it
                        log.exception("voice: could not ledger the failed %s answer on %s", held.via,
                                      held.item_id)
        if error is not None:
            log.warning("voice: %s answer %s on %s not applied: %s", held.via, held.option_id, held.item_id,
                        error)
        else:
            log.info("voice: %s answer %s on %s committed", held.via, held.option_id, held.item_id)
        with self._op():
            self._committing.pop(held.item_id, None)  # first: a failing refresh below never keeps it hidden
            # The strip shows the last answer: it goes when that one ends, or when no answer is held any more
            # (an older hold committing under a newer strip leaves the newer one up). List holds have no strip.
            if tv_hold and (self._last is held or not self._hold.ids()):
                self._held_end()
            if error is None:
                self._remarks.pop(held.item_id, None)
            elif self._last is held:
                self._last = LAST_PASSED_ON
            self.refresh()
            if error is not None:  # still waiting: back on the strips, and on screens with nothing current
                self._push_to_idle_screens(live_only=self._quiet())
        if not tv_hold:
            self._publish_change(held.item_id)

    # -- the list hold (v0.12.2 G1): phone and desk lists hold an answer UNDO_S, as the TV does ---------------
    def hold_answer(self, device: str, via: str, item_id: str, option_id: str, nonce: str | None,
                    group: str = "") -> Held:
        """Hold a list answer for UNDO_S (``_list_hold``); ``tick`` or ``close`` commits it through ``answer_item``
        (via ``via``). The item is re-read under the desk lock (the store is authoritative; lock order: desk
        lock, then engine lock) and refused, before anything is held, as the commit would refuse it: 404 not
        found, 409 not answerable, 409 stale (``nonce`` is the ``updated`` the owner saw; None binds the version
        read here), 409 card-only, 409 not holdable (a TV draft or a laptop item), 409 held (in the TV's hold,
        being committed, or in another device's list hold), 400 for the text option or an unknown option, 400 for
        a tv ``via``, 503 once closed. A second hold by the same device replaces its first. The item leaves every
        TV screen at once."""
        if via not in ("phone", "desk"):
            raise AnswerError(400, {"error": "hold is for lists"})
        assert not self._lock._is_owned(), "lock order: never the desk lock under the engine lock"
        with self.desk_lock:
            try:
                item = self.store.get(item_id)
            except KeyError:
                raise AnswerError(404, {"error": "not found"}) from None
            if item.state != "needs-owner":
                raise AnswerError(409, {"error": "not answerable", "state": item.state})
            if nonce is not None and item.updated != nonce:
                raise AnswerError(409, {"error": "stale", "updated": item.updated})
            read_only = gmail_refusal(item)   # Hubs build Phase 7b (R7): a gmail-nightly question is answered by email
            if read_only is not None:
                raise AnswerError(409, read_only)
            if card_only(item):
                raise AnswerError(409, {"error": "card-only"})
            if drafts.is_draft(item) or item.source == LAPTOP_SOURCE:
                raise AnswerError(409, {"error": "not holdable"})
            if option_id == TEXT_OPTION:
                raise AnswerError(400, {"error": "a text answer needs the card"})
            opts = card_for(item, project_name=None, now=self.wallclock().astimezone(timezone.utc)).options
            opt = next((o for o in opts if o.id == option_id), None)
            if opt is None:
                raise AnswerError(400, {"error": "unknown option", "option_id": option_id})
            label = str(opt.label or opt.id).strip()
            with self._op():
                if self._closed:
                    raise AnswerError(503, {"error": "closing"})
                mine = self._list_hold.get(item_id)
                if (item_id in self._hold.ids() or item_id in self._committing
                        or (mine is not None and mine.device != device)):
                    raise AnswerError(409, {"error": "held"})   # T1-k: another device's list hold stays
                held = self._list_hold.hold(item_id, option_id, "", item.updated, item.title, label,
                                            via=via, device=device, group=group)
                self.selected.pop(item_id, None)
                log.info("desk: %s answered %s on a %s list; held %.0f s for undo", item_id, option_id, via,
                         UNDO_S)
                self._hide(item_id, None)
                self._push_to_idle_screens(live_only=self._quiet())
        self._publish_change(item_id)
        return held

    def undo_answer(self, device: str, item_id: str) -> Held:
        """Take back this device's list hold on ``item_id`` inside UNDO_S; nothing was written. Another device's
        hold is 403 not yours; no list hold (never held, committed, or a TV hold) or past the window is 409 too
        late (the tick commits it). The item is back on every TV strip. The item is re-read under the desk lock
        (as the TV's ``_undo`` does; lock order: the desk lock, then the engine lock): answered, edited or deleted
        since the hold (no longer needs-owner at ``held.nonce``, or gone from the store) drops the hold and is 409
        changed, so Undo never says undone while another answer stands."""
        assert not self._lock._is_owned(), "lock order: never the desk lock under the engine lock"
        with self.desk_lock:
            try:
                item = self.store.get(item_id)
            except KeyError:
                item = None
            with self._op():
                held = self._list_hold.get(item_id)
                if held is None:
                    raise AnswerError(409, {"error": "too late"})
                if held.device != device:
                    raise AnswerError(403, {"error": "not yours"})
                if self.clock() - held.at >= self._list_hold.window_s:
                    raise AnswerError(409, {"error": "too late"})
                changed = item is None or item.state != "needs-owner" or item.updated != held.nonce
                self._list_hold.take(item_id)
                if changed:
                    log.info("desk: list answer %s=%s dropped on undo; the item changed", item_id,
                             held.option_id)
                else:
                    log.info("desk: list answer %s=%s undone", item_id, held.option_id)
                self._push_to_idle_screens(live_only=self._quiet())
        self._publish_change(item_id)
        if changed:
            raise AnswerError(409, {"error": "changed"})
        return held

    def held_info(self, device: str) -> dict[str, dict]:
        """Item id -> ``{"label", "ms_left", "mine", "group"}`` for every held answer (the TV's and the lists');
        ``mine`` only for ``device``'s list holds."""
        with self._lock:
            now = self.clock()
            out: dict[str, dict] = {}
            for hold, is_list in ((self._hold, False), (self._list_hold, True)):
                for h in hold.held():
                    left = max(0, int(round((hold.window_s - (now - h.at)) * 1000)))
                    out[h.item_id] = {"label": h.label, "ms_left": left,
                                      "mine": is_list and h.device == device,
                                      "group": h.group if is_list else ""}
            return out

    def undo_group(self, device: str, group: str) -> tuple[list[str], list[str], list[str]]:
        """v0.12.2 G2.3 bulk undo: take back every list hold of ``group`` that ``device`` holds and is still
        inside UNDO_S. Returns (undone, late, changed): ``late`` are this device's holds of the group past the
        window (the tick commits them); ``changed`` are holds whose item was answered, edited or deleted since the
        hold (no longer needs-owner at ``held.nonce``, re-read under the desk lock as ``undo_answer`` does): their
        hold is dropped and the other answer stands. Another device's holds and an empty group are never touched.
        Lock order: the desk lock, then the engine lock."""
        undone: list[str] = []
        late: list[str] = []
        changed: list[str] = []
        if not group:
            return undone, late, changed
        assert not self._lock._is_owned(), "lock order: never the desk lock under the engine lock"
        with self.desk_lock:
            with self._lock:
                ids = [h.item_id for h in self._list_hold.held() if h.group == group and h.device == device]
            items = {}
            for item_id in ids:
                try:
                    items[item_id] = self.store.get(item_id)
                except KeyError:
                    items[item_id] = None
            with self._op():
                now = self.clock()
                for h in self._list_hold.held():
                    if h.group != group or h.device != device:
                        continue
                    if now - h.at >= self._list_hold.window_s:
                        late.append(h.item_id)
                        continue
                    item = items.get(h.item_id)
                    if self._list_hold.take(h.item_id) is None:
                        continue
                    if item is None or item.state != "needs-owner" or item.updated != h.nonce:
                        changed.append(h.item_id)
                        log.info("desk: list answer %s=%s dropped on undo (group %s); the item changed",
                                 h.item_id, h.option_id, group)
                    else:
                        undone.append(h.item_id)
                        log.info("desk: list answer %s=%s undone (group %s)", h.item_id, h.option_id, group)
                if undone or changed:
                    self._push_to_idle_screens(live_only=self._quiet())
        for item_id in undone + changed:
            self._publish_change(item_id)
        return undone, late, changed

    # -- Later per device (v0.12.2 G2): a list's set-aside, the TV's SetAside keyed by the session's device ---
    def set_later(self, device: str, item_id: str, nonce: str | None, later: bool) -> bool:
        """Set ``item_id`` aside on ``device`` (``later``) or take it back. The item is re-read under the desk
        lock (lock order: desk lock, then engine lock): 404 not found, 409 not waiting (not ``needs-owner``),
        409 stale (``nonce`` is the ``updated`` the owner saw; None binds the version read here). Card-only items
        may be set aside (the TV does the same). Another device's list is untouched. Returns ``later``."""
        assert not self._lock._is_owned(), "lock order: never the desk lock under the engine lock"
        with self.desk_lock:
            try:
                item = self.store.get(item_id)
            except KeyError:
                raise AnswerError(404, {"error": "not found"}) from None
            if item.state != "needs-owner":
                raise AnswerError(409, {"error": "not waiting", "state": item.state})
            if nonce is not None and item.updated != nonce:
                raise AnswerError(409, {"error": "stale", "updated": item.updated})
            read_only = gmail_refusal(item)   # Hubs build Phase 7b (R7): nothing to set aside, it is answered by email
            if read_only is not None:
                raise AnswerError(409, read_only)
            with self._op():
                aside = self._aside_for(device)
                if later:
                    q = self._pending(item_id)   # the queue's nonce, as SetAside.ids compares against it
                    if q is None:   # options: [], malformed or not refreshed: SetAside.ids would drop it
                        raise AnswerError(409, {"error": "not waiting", "state": item.state})
                    aside.add(item_id, q.nonce)
                else:
                    aside.remove(item_id)
        log.info("desk: %s %s later on %s", item_id, "set" if later else "cleared", device)
        return later

    def later_ids(self, device: str) -> set[str]:
        """The ids ``device`` set aside that still hold (same item version, still queued)."""
        with self._lock:
            return self._set_aside_ids(device)

    def _publish_change(self, item_id: str) -> None:
        """A list hold, undo or commit: every page's lists reload (the hub's store-change frame shape)."""
        assert not self._lock._is_owned(), "the hub is called outside the engine lock"
        try:
            state = self.store.get(item_id).state
        except Exception:  # noqa: BLE001 - gone or unreadable: the frame still goes, without a state
            state = None
        try:
            self.hub.broadcast({"type": "change", "kind": "item", "key": item_id, "state": state})
        except Exception:  # noqa: BLE001 - a hint only; pages also reload on the store's own frames
            log.exception("voice: change frame for %s failed", item_id)

    # -- laptop items and lane prompts (4c; the rules are voice.laptop's) -----------------------------------
    def _laptop(self, st: TvState, q: Question, text: str, shown_id: str | None, show_seq: int | None,
                at: float) -> str:
        """Dragon ``_laptop_utterance`` on a shown laptop or lane card. A verdict is not written here: it is
        queued on ``_deferred`` and committed after the engine lock is released, under the desk lock."""
        if not laptop.is_open(self.store, self.runner, q):  # withdrawn, expired or answered elsewhere
            self._say(st, SAY_WITHDRAWN)
            self.refresh()
            return "withdrawn"
        cmd = nav_command(text, q)
        if cmd is not None and q.kind in TEXT_KINDS and cmd not in laptop.TV_NAV_ON_TEXT:
            cmd = None  # continue/ask: anything but the plain next/scroll phrases is text for the laptop
        if cmd == ("next", None) and deny_only(q) and normalize(text) in laptop.LATER_WORDS:
            self._aside_for(st.device).add(q.id, q.nonce)  # UX-12: put away here; the keyboard still has it
            self._send(st, {"type": "notice", "text": NOTICE_PUT_AWAY})
            self._advance(st, +1)
            self._sync_queue()
            return "later"
        if cmd is not None:
            self._nav(st, cmd)
            return "nav"
        words = near_miss(text, q, self.vcfg.phrase)
        if words is not None and not (words == "" and deny_only(q)):  # "ship it allow" on deny-only: below
            self._near_miss(st, q, text)
            return "near"
        ans = laptop.verdict(text, q, self.vcfg.phrase)
        if ans is None:  # permission free text: talked over (no note), never a verdict
            phrase = normalize(self.vcfg.phrase) or self.vcfg.phrase
            allow_try = deny_only(q) and normalize(text).startswith(phrase)
            if self._talk_on() and not allow_try:  # an allow attempt on a keyboard-only card is never a talk
                return "busy" if self._talk_busy(st) else self._talk(st, q.id, seed_for(q), text)
            self._say(st, SAY_LAPTOP_KEYBOARD if deny_only(q) else SAY_LAPTOP_HOW.format(phrase=phrase))
            return "laptop_text"
        option_id, said = ans
        if shown_id != q.id or not isinstance(show_seq, int) or isinstance(show_seq, bool):
            self._say(st, SAY_CHANGED)
            return "changed"
        if self._unread(st, q, option_id, at):
            self._say(st, SAY_UNREAD)
            return "unread"
        if option_id == "allow" and q.kind in PERMISSION_KINDS and at - st.shown_at < laptop.PERMISSION_DWELL_S:
            self._say(st, SAY_TOO_SOON)
            return "too_soon"
        self._move_last(LAST_LAPTOP)
        self.selected.pop(q.id, None)
        log.info("voice: laptop question %s answered by voice: %s", q.id, option_id or "free text")
        self._deferred.append(lambda: self._laptop_commit(st, q, option_id, said))
        return "answer"

    def _run_deferred(self, deferred: list[Callable[[], None]]) -> None:
        for fn in deferred:
            try:
                fn()
            except Exception:  # noqa: BLE001 - one failure never skips the rest
                log.exception("voice: a deferred laptop commit or talk call failed")

    def _laptop_commit(self, st: TvState, q: Question, option_id: str | None, said: str) -> None:
        """Send one laptop verdict back: outside the engine lock, under the desk lock (``laptop.commit``);
        then, under the engine lock, the queue is rebuilt and the screen says how it went."""
        assert not self._lock._is_owned(), "lock order: never the desk lock under the engine lock"
        with self.desk_lock:
            try:
                line = laptop.commit(self.store, self.runner, q, option_id, said,
                                     deny_tools=self.vcfg.deny_tools, mcp_tools=self.vcfg.mcp_tools)
            except Exception:  # noqa: BLE001 - say so; the card stays until it is answered or withdrawn
                log.exception("voice: committing the tv answer on %s failed", q.id)
                line = SAY_SORRY
        with self._op():
            if line != laptop.reply_line(option_id) and self._last == LAST_LAPTOP:
                self._last = LAST_PASSED_ON  # nothing went back: undo has nothing to name
            self.refresh()
            if self._tvs.get(st.session_id) is st:
                self._say(st, line)
                self._after_answer(st)

    # -- new task from the TV (4c Task 6; the rules are voice.drafts' and voice.draftcard's) ----------------
    def _draft_open(self, st: TvState, text: str) -> str:
        """"new task ...": after the lock, under the desk lock, open the waiting draft (or file one), show it
        here, then a drafting turn (``_draft_opened``)."""
        if self._talk_on() and self._talk_busy(st):
            return "busy"
        self._deferred.append(lambda: self._draft_opened(st, text))
        return "draft"

    def _draft_opened(self, st: TvState, text: str) -> None:
        assert not self._lock._is_owned(), "lock order: never the desk lock under the engine lock"
        talk = self._talk_on()
        with self.desk_lock:
            try:
                item, projects, line = draftcard.open_draft(self.store, text, words_as_brief=not talk,
                                                             capability_words=self.capability_words)
            except Exception:  # noqa: BLE001 - say so; nothing was shown
                log.exception("voice: could not open a task draft")
                item, projects, line = None, {}, SAY_SORRY
        with self._op():
            self.refresh()
            q = self._pending(item.id) if item is not None else None
            if self._tvs.get(st.session_id) is st:
                if q is None:
                    self._say(st, line or SAY_SORRY)
                else:
                    if st.shown != q.id:  # refresh may have shown a new draft here already
                        self._show(st, q)
                    if talk:
                        self._draft_turn(st, q, item, projects, text)
                    else:
                        self._say(st, line)
            deferred, self._deferred = self._deferred, []
        self._run_deferred(deferred)

    def _draft_turn(self, st: TvState, q: Question, item, projects: dict[str, str], text: str) -> str:
        """One drafting turn on the draft's talk; its PROJECT / BRIEF lines are saved before it is spoken."""
        def apply(reply: str) -> str:
            with self.desk_lock:
                return draftcard.apply_reply(self.store, q.id, reply)
        return self._talk(st, q.id, drafts.seed(projects), drafts.draft_text(item, text), apply=apply)

    def _draft_card(self, st: TvState, q: Question, text: str, shown_id: str | None, show_seq: int | None,
                    at: float) -> str:
        """Dragon ``_draft_utterance``: Start / Cancel by the phrase (or a cancel word), else the words shape
        the draft. Start needs the shown id, the card read to the end and PERMISSION_DWELL_S on screen; the
        verdict is committed after the lock (``_draft_commit``)."""
        if (cmd := nav_command(text, q)) is not None:
            self._nav(st, cmd)
            return "nav"
        opt = is_approval(text, q, self.vcfg.phrase)
        cancel = opt.id == drafts.CANCEL.id if opt is not None else drafts.is_cancel(text)
        if opt is None and not cancel:
            if self._near_miss(st, q, text):  # "shipped it start" is not a brief edit
                return "near"
            return self._draft_words(st, q, text)
        if shown_id != q.id or not isinstance(show_seq, int) or isinstance(show_seq, bool):
            self._say(st, SAY_CHANGED)
            return "changed"
        option = drafts.CANCEL.id if cancel else opt.id
        if option == drafts.START.id:
            if self._unread(st, q, option, at):
                self._say(st, SAY_UNREAD)
                return "unread"
            if at - st.shown_at < laptop.PERMISSION_DWELL_S:  # this exact brief must have been readable
                self._say(st, SAY_TOO_SOON)
                return "too_soon"
        self._move_last(LAST_PASSED_ON)  # a started lane or a dropped draft: "undo" can't recall it
        self.selected.pop(q.id, None)
        self._deferred.append(lambda: self._draft_commit(st, q, option))
        return "answer"

    def _draft_words(self, st: TvState, q: Question, text: str) -> str:
        """Other words on the draft card: a drafting turn; with no talk, the words are the draft. "done
        when ..." always sets the draft's rubric (v0.12.0 D3), talk or not."""
        if self._talk_on() and drafts.done_when(text) is None:
            if self._talk_busy(st):
                return "busy"
            item = self.store.get(q.id)
            return self._draft_turn(st, q, item, drafts.projects_map(self.store), text)

        def edit() -> None:
            with self.desk_lock:
                line = draftcard.apply_words(self.store, q.id, text)
            with self._op():
                self.refresh()
                if self._tvs.get(st.session_id) is st:
                    self._say(st, line)
        self._deferred.append(edit)
        return "draft"

    def _draft_commit(self, st: TvState, q: Question, option_id: str) -> None:
        """Start or cancel the draft: outside the engine lock, under the desk lock (``draftcard.commit``)."""
        assert not self._lock._is_owned(), "lock order: never the desk lock under the engine lock"
        with self.desk_lock:
            line, ok = draftcard.commit(self.store, self.runner, q, option_id)
        with self._op():
            self.refresh()
            if self._tvs.get(st.session_id) is st:
                self._say(st, line)
                if ok:
                    self._after_answer(st)

    # -- card-only and notes ------------------------------------------------------------------------------
    def _card_only(self, st: TvState, q: Question, opt, shown_id: str | None) -> str:
        """An approval attempt on a card-only item (Dragon ``_card_only``): ledger the choice, set the item
        aside on this device, move on. Never an answer."""
        if shown_id != q.id:
            log.info("voice: card-only choice for %s refused: the client did not name the shown card", q.id)
            self._say(st, SAY_CHANGED)
            return "changed"
        self._move_last(LAST_PASSED_ON)  # UX-8: a card note goes out as a note; "undo" can't recall it
        label = str(opt.label or opt.id).strip()
        note = f"tv: {CARD_NOTE.format(option=label)}"
        try:   # Plan 5a (R8): the note names the payload the desk's confirm panel shows for this choice
            note += f" · payload: {payload_text(self.store.get(q.id), opt.id)}"
        except Exception as e:  # noqa: BLE001 - the choice is still noted, without the payload
            log.warning("voice: no payload for the card note on %s: %r", q.id, e)
        try:
            self.store.ledger(q.id, by="owner", note=note)
        except Exception as e:  # noqa: BLE001 - the item simply stays in the queue
            log.error("voice: could not save the card note for %s: %r", q.id, e)
            self._say(st, SAY_CARD_UNSAVED)
            self._advance(st)
            return "card"
        self._aside_for(st.device).add(q.id, q.nonce)
        self.selected.pop(q.id, None)
        log.info("voice: card-only %s: owner would choose %s; set aside on %s", q.id, opt.id, st.device)
        self._say(st, SAY_CARD_KEPT.format(option=label[:1].lower() + label[1:]))
        self._advance(st)
        self._sync_queue()
        return "card"

    @staticmethod
    def _words(text: str) -> str:
        words = text.strip()
        if len(words) > MAX_NOTE_CHARS:
            words = words[: MAX_NOTE_CHARS - 1].rstrip() + "…"
        return words

    def _card_note(self, st: TvState, q: Question, text: str, *, noted: bool = True) -> bool:
        """Free speech on a card: a ledger note by the owner (``tv note:`` / ``tv ask:``, UX-6 flags, never
        drops); a remark (not an ask) also goes with the answer's text, at most MAX_REMARKS. True if saved;
        ``noted`` says SAY_NOTED (off when a talk reply follows)."""
        words = self._words(text)
        ask = notes.classify(words) == notes.ASK
        try:
            self.store.ledger(q.id, by="owner", note=f"tv {'ask' if ask else 'note'}: {words}")
        except Exception as e:  # noqa: BLE001 - nothing saved: say so
            log.error("voice: could not save note for %s: %r", q.id, e)
            self._say(st, SAY_SORRY)
            return False
        if not ask:
            kept = self._remarks.setdefault(q.id, [])
            if len(kept) < MAX_REMARKS:
                kept.append(words)
        if noted:
            self._say(st, SAY_NOTED)
        return True

    def _free_note(self, st: TvState, text: str, *, noted: bool = True) -> bool:
        """Free speech with nothing shown: one line in ``<store>/notes.md``. True if saved."""
        words = self._words(text)
        try:
            notes.append_free_note(self.store.root, words, notes.classify(words))
        except Exception as e:  # noqa: BLE001 - nothing saved: say so
            log.error("voice: could not save note for free speech: %r", e)
            self._say(st, SAY_SORRY)
            return False
        if noted:
            self._say(st, SAY_NOTED)
        return True

    # -- talk (4c Task 5; the talk rules are voice.converse's) -----------------------------------------------
    def _talk_on(self) -> bool:
        return self.talks is not None and self.vcfg.talk

    def _talk_submit(self, fn: Callable, *args) -> Future:
        """``fn(*args)`` on the talk executor; a refused submit (shut down) is a failed future."""
        try:
            return self._talk_executor.submit(fn, *args)
        except Exception as e:  # noqa: BLE001 - RuntimeError after shutdown
            f: Future = Future()
            f.set_exception(e)
            return f

    def _talk_busy(self, st: TvState) -> bool:
        """A turn is running (here or in Talks): SAY_BUSY at once, nothing saved."""
        if not self._talk_pending and not self.talks.busy():
            return False
        self._say(st, SAY_BUSY)
        return True

    def _talk(self, st: TvState, key: str | None, seed: str, text: str, *,
              apply: Callable[[str], str] | None = None) -> str:
        """Queue one talk turn for after the lock; the reply comes back through ``_talk_reply``. ``apply``
        (a draft's) turns the reply into the words to say, outside the engine lock."""
        self._talk_pending += 1
        st.talking = True
        self._send(st, {"type": "screen", "state": "thinking"})
        epoch, target, talks = st.epoch, st.shown, self.talks

        def submit() -> None:
            fut = self._talk_submit(talks.turn, key, seed, text)
            fut.add_done_callback(lambda f: self._talk_reply(st, epoch, target, f, apply))

        self._deferred.append(submit)
        return "talk"

    def _talk_reply(self, st: TvState, epoch: int, target: str | None, fut: Future,
                    apply: Callable[[str], str] | None = None) -> None:
        """Speak the reply (or SAY_BUSY / SAY_SORRY), only if that TV session still shows what was talked
        about. Never a verdict: nothing here answers anything. ``apply`` runs first, outside the lock."""
        if apply is not None and not fut.cancelled() and fut.exception() is None:
            done: Future = Future()
            try:
                done.set_result(apply(fut.result()))
            except Exception as e:  # noqa: BLE001 - the draft is unchanged; say sorry
                log.exception("voice: a drafting reply could not be applied")
                done.set_exception(e)
            fut = done
        with self._op():
            if apply is not None:
                self.refresh()  # the draft's new brief re-shows its card
            self._talk_pending = max(0, self._talk_pending - 1)
            st.talking = False
            if self._closed:
                return
            try:
                reply = fut.result()
            except TalkBusy:
                reply = SAY_BUSY
            except Exception as e:  # noqa: BLE001 - TalkError, a shut-down executor, anything
                log.warning("voice: talk turn failed: %r", e)
                reply = SAY_SORRY
            if (self._tvs.get(st.session_id) is not st or not st.session_live or st.epoch != epoch
                    or st.shown != target or (target is not None and self._pending(target) is None)):
                log.info("voice: dropping a late talk reply (target=%s)", target)
                return
            self._send(st, {"type": "screen", "state": "talking"})
            self._say(st, reply)

    # -- choose and the badge -------------------------------------------------
    def choose(self, session: Session, item_id: Any, option_id: Any) -> None:
        """OK on a focused chip: say the exact words that would choose it. Never a verdict."""
        with self._op():
            st = self._tv(session)
            if st is None:
                return
            q = self._pending(item_id) if isinstance(item_id, str) else None
            if q is None:
                raise EngineError(404, {"error": "unknown item"})
            opt = next((o for o in q.options if o.id == option_id), None)
            if opt is None:
                raise EngineError(404, {"error": "unknown option"})
            self.selected[q.id] = opt.id  # selection only; approval needs the spoken phrase
            self._say(st, self._choose_line(q, opt))

    def _choose_line(self, q: Question, opt) -> str:
        if not approvable(q) and q.source != "laptop":  # a laptop card's chips are all sayable (4c)
            label = str(opt.label or opt.id).strip()
            return SAY_CHOOSE_CARD.format(label=label.lower())
        # 5c: the chip number, 1-based in Question.options (the gate's numbering, C8)
        n = next(i for i, o in enumerate(q.options, 1) if o.id == opt.id)
        return SAY_CHOOSE.format(words=f"{self.vcfg.phrase} {n}")

    def badge(self, device: str) -> dict:
        """The TV overlay's summary of ``device``'s visible queue."""
        with self._lock:
            vis = self.visible(device)
            front = vis[0] if vis else None
            return {"count": len(vis),
                    "source": source_label(front) if front else "",
                    "title": short(front.title, BADGE_TITLE_CHARS) if front else ""}
