"""Talk about an item on the TV: one warm ``claude`` process at most, behind ``Talks``.

``Talks`` keeps one talk per key (an item id, or None for free talk with nothing on screen) over 4b's
``talk.StreamConversation`` (the long-lived process) and ``talk.Conversation`` (one ``claude -p`` per turn,
chained with --resume). Rules:

* At most one live ``StreamConversation`` at any time. ``prewarm()`` (the TV's star) starts one with an empty
  seed when none is alive; the next new talk adopts it while it has no turns yet (its ``seed`` is set then,
  used in front of the first turn only). A new key while another key's process is alive retires that
  process: its talk carries on per-turn (a ``Conversation`` resuming the process's session id) and the new
  key gets a fresh process.
* ``turn()`` is blocking and one at a time: a second call while one runs is ``TalkBusy``. A
  ``ConversationError`` gets one retry on ``conversation_factory(seed)`` with the failed talk's
  ``session_id``, which becomes that key's talk; a second failure is ``TalkError``.
* ``drop(key)`` lets a talk go (the item was answered or withdrawn); ``close()`` closes every process.

Processes are closed outside ``Talks``' own lock. Nothing here sets or reads an API key: the CLI child env is
``talk.child_env()`` (subscription login only). Replaces Dragon's per-connection spare, its stream cap and
its server-wide LRU (an earlier version) with the one-process rule.
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from typing import Any, Callable

from dragonos.voice.talk import Conversation, ConversationError, StreamConversation

log = logging.getLogger("dragonos.voice.converse")

_NO_KEY = object()  # "the warm process belongs to no talk" (None is the free talk's key)


class TalkBusy(Exception):
    """Another turn is running."""


class TalkError(Exception):
    """The turn failed, after the per-turn retry."""


@dataclass(eq=False)
class _Talk:
    seed: str
    conv: Any                   # a StreamConversation (the live process) or a Conversation
    stream: bool = False        # conv is the live process
    dropped: bool = False


class Talks:
    def __init__(self, *, stream_factory: Callable[[str], StreamConversation] | None,
                 conversation_factory: Callable[[str], Conversation]):
        self.stream_factory = stream_factory
        self.conversation_factory = conversation_factory
        self._lock = threading.Lock()
        self._talks: dict[Any, _Talk] = {}
        self._warm: Any = None          # the live process when no talk owns it
        self._busy = False
        self._closed = False
        self._warm_failing = False      # prewarm: one WARNING per failure streak

    # -- state ------------------------------------------------------------------------------------------
    def busy(self) -> bool:
        return self._busy

    def _live_talk(self) -> _Talk | None:
        return next((t for t in self._talks.values() if t.stream), None)

    def _retire(self, talk: _Talk) -> Any:
        """Under the lock: ``talk`` gives up the live process and carries on per-turn, resuming its session.
        Returns the process for the caller to close outside the lock."""
        stream, talk.stream = talk.conv, False
        try:
            fallback = self.conversation_factory(talk.seed)
        except Exception as e:  # noqa: BLE001 - the key starts over on its next turn
            log.warning("talk: no per-turn conversation for a retired talk: %r", e)
            talk.dropped = True
            for k in [k for k, t in self._talks.items() if t is talk]:
                del self._talks[k]
            return stream
        sid = getattr(stream, "session_id", None)
        if sid:
            fallback.session_id = sid
        talk.conv = fallback
        return stream

    @staticmethod
    def _close(procs: list[Any]) -> None:
        for p in procs:
            try:
                p.close()
            except Exception as e:  # noqa: BLE001 - one bad close never skips the rest
                log.warning("talk: closing a claude process failed: %r", e)

    # -- the warm process --------------------------------------------------------------------------------
    def prewarm(self) -> None:
        """Start one warm process (empty seed) when none is alive. Never raises."""
        with self._lock:
            if (self.stream_factory is None or self._closed or self._busy or self._warm is not None
                    or self._live_talk() is not None):
                return
            try:
                stream = self.stream_factory("")
                stream.start()
            except Exception as e:  # noqa: BLE001 - the next talk spawns (or falls back) on its own
                if not self._warm_failing:
                    log.warning("talk: could not prewarm a claude process: %r", e)
                self._warm_failing = True
                return
            self._warm_failing = False
            self._warm = stream

    # -- turns ---------------------------------------------------------------------------------------------
    def _talk_for(self, key: Any, seed: str) -> tuple[_Talk, list[Any]]:
        """Under the lock: ``key``'s talk (made if new) and the processes to close first."""
        talk = self._talks.get(key)
        if talk is not None:
            return talk, []
        doomed: list[Any] = []
        if self.stream_factory is None:
            talk = _Talk(seed, self.conversation_factory(seed))
        elif self._warm is not None:  # no turns yet: adopt it
            stream, self._warm = self._warm, None
            stream.seed = seed  # used only in front of the first turn
            talk = _Talk(seed, stream, stream=True)
        else:
            owner = self._live_talk()
            if owner is not None:
                doomed.append(self._retire(owner))
            talk = _Talk(seed, self.stream_factory(seed), stream=True)  # starts on its first turn
        self._talks[key] = talk
        return talk, doomed

    def turn(self, key: str | None, seed: str, text: str) -> str:
        """One owner turn on ``key``'s talk; the reply text. Blocking."""
        with self._lock:
            if self._closed:
                raise TalkError("talks are closed")
            if self._busy:
                raise TalkBusy()
            self._busy = True
        try:
            return self._turn(key, seed, text)
        finally:
            with self._lock:
                self._busy = False

    def _turn(self, key: Any, seed: str, text: str) -> str:
        try:
            with self._lock:
                talk, doomed = self._talk_for(key, seed)
        except Exception as e:  # noqa: BLE001 - a factory that cannot build: nothing to retry
            raise TalkError(f"could not start a talk: {e!r}") from e
        self._close(doomed)  # before the new process starts: never two alive
        try:
            return self._reply(talk.conv.turn(text))
        except ConversationError as e:
            if talk.dropped:
                raise TalkError("talk dropped") from e
            log.warning("talk: turn failed, retrying per-turn: %r", e)
            first = e
        except TalkError:
            raise
        except Exception as e:  # noqa: BLE001 - argv ValueError, a broken fake: no retry
            raise TalkError(f"turn failed: {e!r}") from e
        return self._retry(key, talk, text, first)

    def _retry(self, key: Any, talk: _Talk, text: str, first: ConversationError) -> str:
        failed = talk.conv
        doomed = []
        with self._lock:
            if talk.stream:
                talk.stream = False
                doomed.append(failed)
        self._close(doomed)
        try:
            fallback = self.conversation_factory(talk.seed)
        except Exception as e:  # noqa: BLE001
            raise TalkError(f"no per-turn conversation: {e!r}") from first
        sid = getattr(failed, "session_id", None)
        if sid:
            fallback.session_id = sid
        with self._lock:
            if talk.dropped or self._closed:
                raise TalkError("talk dropped")
            talk.conv = fallback
            self._talks[key] = talk
        try:
            return self._reply(fallback.turn(text))
        except Exception as e:  # noqa: BLE001 - the second failure
            raise TalkError(f"turn failed twice: {e!r}") from e

    @staticmethod
    def _reply(reply: Any) -> str:
        if not isinstance(reply, str) or not reply.strip():
            raise TalkError("empty reply")
        return reply

    # -- letting go ------------------------------------------------------------------------------------------
    def drop(self, key: str | None) -> None:
        """Let ``key``'s talk go (answered, withdrawn, a new free talk); its process closes."""
        with self._lock:
            talk = self._talks.pop(key, None)
            if talk is None:
                return
            talk.dropped = True
            doomed = [talk.conv] if talk.stream else []
            talk.stream = False
        self._close(doomed)

    def close(self) -> None:
        """Close every process; later turns are TalkError, prewarm does nothing. Idempotent."""
        with self._lock:
            self._closed = True
            doomed = [t.conv for t in self._talks.values() if t.stream]
            for t in self._talks.values():
                t.dropped, t.stream = True, False
            self._talks.clear()
            if self._warm is not None:
                doomed.append(self._warm)
                self._warm = None
        self._close(doomed)
