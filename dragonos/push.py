"""Web Push: the desk's VAPID key pair (``vapid.json`` in the config directory), the status line and
the sender (one push per burst when the needs-owner set gains a decision; quiet hours let only a major
item through; notices never push, see ``dragonos.notices``).

The key pair is made with ``cryptography`` (``pip install dragonos[push]``); sending needs
``pywebpush``. Both stay optional: without them the desk runs and push is reported off. The private
key never goes into a log line, an exception message, a repr or CLI output.
"""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from dragonos import clock as _clock
from dragonos import config
from dragonos.cards import trim
from dragonos.config import in_quiet_hours
from dragonos.desk.devices import write_private
from dragonos.notices import decisions
from dragonos.push_store import PushStore
from dragonos.roles import ROLE_SOURCES
from dragonos.store.items import Item

if TYPE_CHECKING:
    from dragonos.config import SessionsConfig
    from dragonos.lanes.records import Session
    from dragonos.store.store import Store

log = logging.getLogger("dragonos.push")

INSTALL_HINT = 'pip install "dragonos[push]"'


class PushUnavailable(RuntimeError):
    """The push extra (``cryptography`` / ``pywebpush``) is not installed."""


def have_crypto() -> bool:
    return importlib.util.find_spec("cryptography") is not None


def have_webpush() -> bool:
    return importlib.util.find_spec("pywebpush") is not None


def vapid_path() -> Path:
    return config.config_dir() / "vapid.json"


@dataclass(frozen=True)
class VapidKeys:
    """``public``: base64url (no padding) of the uncompressed P-256 point (65 bytes), the
    ``applicationServerKey`` a browser subscribes with. ``private``: base64url (no padding) of the
    32-byte private scalar, the form ``py_vapid`` ``Vapid.from_string`` reads."""
    public: str
    private: str = field(repr=False)


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _valid(public: object, private: object) -> bool:
    if not isinstance(public, str) or not isinstance(private, str):
        return False
    try:
        pub, priv = _unb64(public), _unb64(private)
    except (ValueError, TypeError):
        return False
    return len(pub) == 65 and pub[0] == 0x04 and len(priv) == 32


def load_keys(path: Path) -> VapidKeys | None:
    """The key pair in ``path``; None when the file is absent or malformed (one warning, which never
    quotes the file)."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError):
        log.warning("push: %s unreadable, ignored", Path(path).name)
        return None
    try:
        data = json.loads(text)
        if not isinstance(data, dict) or not _valid(data.get("public"), data.get("private")):
            raise ValueError("wrong shape")
    except (OSError, ValueError):
        log.warning("push: %s unreadable, ignored", Path(path).name)
        return None
    return VapidKeys(public=data["public"], private=data["private"])


def make_keys(path: Path) -> tuple[VapidKeys, bool]:
    """The key pair in ``path`` and whether it was created now. An existing readable file is kept;
    else a new P-256 key is written owner-only (0600)."""
    path = Path(path)
    if path.exists():
        keys = load_keys(path)
        if keys is not None:
            return keys, False
    if not have_crypto():
        raise PushUnavailable(f"push: cryptography not installed ({INSTALL_HINT})")
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    public = key.public_key().public_bytes(serialization.Encoding.X962,
                                           serialization.PublicFormat.UncompressedPoint)
    private = key.private_numbers().private_value.to_bytes(32, "big")
    keys = VapidKeys(public=_b64(public), private=_b64(private))
    write_private(path, json.dumps({"public": keys.public, "private": keys.private}, indent=2) + "\n")
    return keys, True


def on_line(subs: PushStore) -> str:
    """``push: on, <s> subscriptions on <d> devices``."""
    counts = subs.counts()
    return f"push: on, {sum(counts.values())} subscriptions on {len(counts)} devices"


def status_line(keys_path: Path, subs: PushStore) -> str:
    """The ``dragonos status`` push line."""
    if not have_webpush():
        return "push: extra not installed"
    if load_keys(keys_path) is None:
        return "push: no keys (dragonos push keys)"
    return on_line(subs)


# -- the sender -----------------------------------------------------------

PUSH_TITLE = "DragonOS"
PUSH_TAG = "dragonos-needs-you"
BURST_S = 3.0      # seconds a burst stays open after its first item event
TITLE_CUT = 60     # characters of the first item's title in the body
PUSH_TTL = 3600    # seconds the push service keeps an undelivered push


@dataclass(frozen=True)
class Notice:
    """One push: ``count`` items need the owner, ``item_id`` is the first new one."""
    count: int
    item_id: str
    body: str
    url: str
    tag: str = PUSH_TAG   # a session push replaces its own notification: ``dragonos-session-<sid>``

    def payload(self) -> str:
        return json.dumps({"title": PUSH_TITLE, "body": self.body, "tag": self.tag, "url": self.url})


def decide(needs: list[Item], last_seen: set[str], *, quiet: bool,
           public_url: str = "") -> Notice | None:
    """The push for ``needs`` (the needs-owner items, newest first) given the ids seen at the last
    burst; None when nothing joined (an answer alone sends nothing). In quiet hours only a ``major``
    newcomer pushes; the count is the whole set of decisions. Notices (``notices.is_notice``) never push and
    never count. Hubs build Phase 8: a role card (``roles.ROLE_SOURCES``: the weekly
    Opportunities and Monday cards, spec §5.4 and §5.5 "No push") counts but never pushes."""
    needs = decisions(needs)
    new = [i for i in needs if i.id not in last_seen and i.source not in ROLE_SOURCES]
    if quiet:
        new = [i for i in new if i.major]
    if not new:
        return None
    first, count = new[0], len(needs)
    return Notice(count=count, item_id=first.id,
                  body=f"{count} need you · first: {trim(first.title, TITLE_CUT)[0]}",
                  url=public_url.rstrip("/") + f"/?mode=phone#item={first.id}")


SESSION_TAG = "dragonos-session-"
ASK_CUT = 60      # characters of the question in a session ask body
DONE_CUT = 80     # characters of the last line in a session done body


def _owner_typed_within(session: Session, now: datetime, window_s: float) -> bool:
    """True when the owner's last turn in ``session`` is at most ``window_s`` seconds before ``now``."""
    stamp = getattr(session, "last_owner_turn", "") or ""
    try:
        t = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return False
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return 0 <= (now - t).total_seconds() <= window_s


def decide_session(event: str, session: Session, *, quiet: bool, now: datetime, typed_window_s: int,
                   watched_recently: bool, turn_s: float | None, public_url: str,
                   question: str = "", last_line: str = "", done_ring_s: int = 60) -> Notice | None:
    """The push for a session event (G11): ``ask`` (a new session card or end card; ``question`` is its text)
    or ``done`` (a finished turn; ``last_line`` is its last text line). A done push needs a turn of at least
    ``done_ring_s`` seconds that no desk or phone session watched (``watched_recently``). In quiet hours either
    is held unless the owner typed into the session within ``typed_window_s`` or its Ring anyway is on."""
    if event == "ask":
        body = f"{session.name} asks: {trim(question, ASK_CUT)[0]}"
    elif event == "done":
        if turn_s is None or turn_s < done_ring_s or watched_recently:
            return None
        body = f"{session.name} done: {trim(last_line or 'turn finished', DONE_CUT)[0]}"
    else:
        return None
    if quiet and not (session.ring_anyway or _owner_typed_within(session, now, typed_window_s)):
        return None
    return Notice(count=1, item_id=session.sid, body=body, tag=SESSION_TAG + session.sid,
                  url=public_url.rstrip("/") + f"/?mode=phone#session={session.sid}")


Deliver = Callable[[dict, str], int]   # (subscription, payload JSON) -> HTTP status; raises on transport


def webpush_deliver(keys: VapidKeys, subject: str, *, timeout: float = 10.0) -> Deliver:
    """A Deliver that sends with ``pywebpush`` (imported here, not at module load)."""
    from pywebpush import WebPushException, webpush

    def deliver(sub: dict, payload: str) -> int:
        try:
            resp = webpush(subscription_info=sub, data=payload, vapid_private_key=keys.private,
                           vapid_claims={"sub": subject}, ttl=PUSH_TTL, timeout=timeout)
        except WebPushException as e:
            if getattr(e, "response", None) is not None:
                return int(e.response.status_code)
            raise
        return int(resp.status_code)

    return deliver


@dataclass
class SendResult:
    sent: int = 0
    removed: int = 0
    failed: int = 0


class PushSender:
    """One push per burst of item events when the needs-owner set gained an item.

    ``on_store_event`` runs on the hub's bus thread and only stamps the burst; the ``dragonos-push``
    thread waits ``window`` seconds after the burst's first event (a fixed window), then reads the
    needs-owner items, decides and delivers. ``store`` is read only by ``start`` and ``run_burst``."""

    def __init__(self, store: Store | None, subs: PushStore, *, deliver: Deliver,
                 quiet_hours: str = "", timezone: str = "", public_url: str = "",
                 now: Callable[[], datetime] | None = None, window: float = BURST_S):
        self.store = store
        self.subs = subs
        self.deliver = deliver
        self.quiet_hours = quiet_hours
        self.public_url = public_url
        self.now = now or (lambda: _clock.now(timezone or None))
        self.window = window
        self.last_seen: set[str] = set()
        self.seeded = False   # the thread has read the needs-owner set it starts with
        self.bursts = 0       # bursts the thread has run
        self._burst_at: float | None = None   # monotonic time of the open burst's first event
        self._cond = threading.Condition()
        self._stop = False
        self._thread: threading.Thread | None = None
        self._failing: set[str] = set()   # sha256(endpoint)[:12] already logged as failing
        self._fail_lock = threading.Lock()

    # -- events ---------------------------------------------------------
    def on_store_event(self, event) -> None:
        if getattr(event, "kind", None) != "item":
            return
        with self._cond:
            if self._burst_at is None:
                self._burst_at = time.monotonic()
                self._cond.notify_all()

    # -- the thread -----------------------------------------------------
    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="dragonos-push", daemon=True)
        self._thread.start()

    def _needs(self) -> list[Item]:
        return self.store.list_items(state="needs-owner")

    def _run(self) -> None:
        try:
            try:
                self.last_seen = {i.id for i in decisions(self._needs())}
            except Exception as e:  # noqa: BLE001 - the desk serves on without a seed
                log.warning("push: reading the needs-owner items failed (%s)", type(e).__name__)
            self.seeded = True
            while True:
                with self._cond:
                    while self._burst_at is None and not self._stop:
                        self._cond.wait()
                    if self._stop:
                        return
                    deadline = self._burst_at + self.window
                    while not self._stop and (left := deadline - time.monotonic()) > 0:
                        self._cond.wait(left)
                    if self._stop:
                        return
                    self._burst_at = None   # an event from now on opens the next burst
                try:
                    self.run_burst()
                except Exception as e:  # noqa: BLE001 - one bad burst never ends the thread
                    log.warning("push: burst failed (%s)", type(e).__name__)
                self.bursts += 1
        finally:
            if self.store is not None:
                self.store.close()   # this thread's connection

    def run_burst(self) -> Notice | None:
        needs = self._needs()
        t = self.now()
        notice = decide(needs, self.last_seen, quiet=in_quiet_hours(self.quiet_hours, t.hour, t.minute),
                        public_url=self.public_url)
        self.last_seen = {i.id for i in decisions(needs)}   # a notice that turns into a decision pushes then
        if notice is not None:
            self.send(notice)
        return notice

    # -- delivery -------------------------------------------------------
    def send(self, notice: Notice, targets: list[tuple[str, dict]] | None = None) -> SendResult:
        result = SendResult()
        payload = notice.payload()
        for device, sub in (self.subs.all() if targets is None else targets):
            key = hashlib.sha256(sub["endpoint"].encode("utf-8")).hexdigest()[:12]
            try:
                status = self.deliver(sub, payload)
            except Exception as e:  # noqa: BLE001 - its text may hold the endpoint: class name only
                self._failed(key, device, type(e).__name__)
                result.failed += 1
                continue
            if 200 <= status < 300:
                result.sent += 1
                self._clear(key)
            elif status in (404, 410):
                self.subs.remove_endpoint(sub["endpoint"])
                result.removed += 1
                self._clear(key)
            else:
                self._failed(key, device, str(status))
                result.failed += 1
        return result

    def _failed(self, key: str, device: str, reason: str) -> None:
        with self._fail_lock:
            if key in self._failing:
                return
            self._failing.add(key)
        log.warning("push: delivery to %s failed (%s)", device, reason)

    def _clear(self, key: str) -> None:
        with self._fail_lock:
            self._failing.discard(key)

    def close(self, timeout: float = 5.0) -> None:
        with self._cond:
            self._stop = True
            self._cond.notify_all()
        if self._thread is not None:
            self._thread.join(timeout)


def _prompt_text(prompt: dict) -> str:
    """The text of a session card's prompt (a card frame's ``prompt``): its first question, or the tool call."""
    if prompt.get("kind") == "question":
        for q in prompt.get("questions") or []:
            if isinstance(q, dict) and q.get("question"):
                return str(q["question"])
    inp = prompt.get("input")
    detail = " ".join(str(v) for v in inp.values() if isinstance(v, (str, int))) if isinstance(inp, dict) else ""
    return f"{prompt.get('tool') or 'a tool'} {detail}".strip()


class SessionPusher:
    """Rings the phone for owner sessions (G11). ``on_frame`` takes every thread frame of every session (the
    runner's and a host's); ``end_cards`` is told when a record may hold new end cards. A ``card`` frame is an
    ask; a ``done`` frame is a done; an end-card id seen for the first time (never one in ``Session.withdrawn``)
    is an ask too. Sends run off the caller's thread and never raise into it (one log line)."""

    def __init__(self, sender: PushSender, records, threads, cfg: SessionsConfig, *, quiet_hours: str = "",
                 public_url: str = "", now: Callable[[], datetime] | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 spawn: Callable[[Callable[[], None]], None] | None = None):
        self.sender, self.records, self.threads, self.cfg = sender, records, threads, cfg
        self.quiet_hours, self.public_url = quiet_hours, public_url
        self.now = now or sender.now
        self.clock = clock
        self.spawn = spawn or self._spawn
        self._lock = threading.Lock()
        self._t0: dict[str, float] = {}        # sid -> clock at the open turn's first frame
        self._last: dict[str, str] = {}        # sid -> last text line of the open turn
        self._cards: dict[str, set[str]] = {}  # sid -> end-card ids already seen (rung or not)
        self._rung: set[str] = set()           # prompt and card ids rung already

    @staticmethod
    def _spawn(fn: Callable[[], None]) -> None:
        threading.Thread(target=fn, name="dragonos-push-session", daemon=True).start()

    def on_frame(self, sid: str, frame: dict) -> None:
        try:
            self._frame(sid, frame)
        except Exception as e:  # noqa: BLE001 - a push never fails a session's frame path
            log.warning("push: session frame failed (%s)", type(e).__name__)

    def end_cards(self, sid: str, before: Session | None = None) -> None:
        """Ring the end cards of ``sid``'s record that are new: not in ``before`` (the record as it was), or,
        without it, not among the ids this pusher saw. A first look without ``before`` only remembers."""
        try:
            self._end_cards(sid, before)
        except Exception as e:  # noqa: BLE001
            log.warning("push: session end cards failed (%s)", type(e).__name__)

    def _frame(self, sid: str, frame: dict) -> None:
        kind = frame.get("type") if isinstance(frame, dict) else None
        if kind not in ("delta", "text", "tool", "card", "answer", "done", "state"):
            return
        turn_s, last = None, ""
        with self._lock:
            # A turn runs from its first work frame; the state frames around it (idle, parked) do not open one.
            if kind != "done" and (kind != "state" or frame.get("state") == "working"):
                self._t0.setdefault(sid, self.clock())
            t0 = self._t0.get(sid, self.clock())
            if kind == "text":
                lines = [ln.strip() for ln in str(frame.get("text") or "").splitlines() if ln.strip()]
                if lines:
                    self._last[sid] = lines[-1]
            elif kind == "done":
                turn_s, last = self.clock() - t0, self._last.pop(sid, "")
                self._t0.pop(sid, None)
        if kind == "card" and isinstance(frame.get("prompt"), dict):
            prompt = frame["prompt"]
            pid = str(prompt.get("id") or "")
            if pid and not self._first_ring(pid):
                return
            self._ring("ask", sid, question=_prompt_text(prompt))
        elif kind == "done":
            self._ring("done", sid, turn_s=turn_s, last_line=last)
        if kind in ("state", "done"):
            self.end_cards(sid)

    def _first_ring(self, key: str) -> bool:
        with self._lock:
            if key in self._rung:
                return False
            if len(self._rung) > 500:
                self._rung.clear()
            self._rung.add(key)
            return True

    def _end_cards(self, sid: str, before: Session | None) -> None:
        rec = self.records.get(sid)
        if rec is None:
            return
        cards = [c for c in rec.end_cards or [] if isinstance(c, dict) and c.get("id")
                 and c["id"] not in (rec.withdrawn or [])]
        with self._lock:
            if before is not None:
                known: set[str] | None = {c.get("id") for c in before.end_cards or [] if isinstance(c, dict)}
            else:
                known = self._cards.get(sid)
            self._cards[sid] = (self._cards.get(sid) or set()) | {c["id"] for c in cards}
        if known is None:
            return   # first look: what is there was raised before this process watched
        for card in cards:
            if card["id"] not in known and self._first_ring(card["id"]):
                self._ring("ask", sid, question=str(card.get("title") or "a card needs you"))

    def _ring(self, event: str, sid: str, *, question: str = "", turn_s: float | None = None,
              last_line: str = "") -> None:
        rec = self.records.get(sid)
        if rec is None:
            return
        t = self.now()
        notice = decide_session(
            event, rec, quiet=in_quiet_hours(self.quiet_hours, t.hour, t.minute), now=t,
            typed_window_s=self.cfg.typed_window_minutes * 60,
            watched_recently=self.threads.watched_recently(sid, self.cfg.watch_grace_s),
            turn_s=turn_s, public_url=self.public_url, question=question, last_line=last_line,
            done_ring_s=self.cfg.done_ring_s)
        if notice is not None:
            self.spawn(lambda: self._send(notice))

    def _send(self, notice: Notice) -> None:
        try:
            self.sender.send(notice)
        except Exception as e:  # noqa: BLE001
            log.warning("push: session push failed (%s)", type(e).__name__)
