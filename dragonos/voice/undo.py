"""The undo hold: a TV answer waits ``window_s`` before it is committed, so "undo" can take it back.

DragonOS 4b (Dragon's UX-8 undo, for store items): Dragon posted a store verdict at once and could not undo
it; here the engine holds the answer for UNDO_S, hides the item on every screen, and commits it through
``answer_item`` when the hold is due (the engine's tick) or when the engine closes (``flush``).
The engine calls every method under its own lock; the hold has a small lock of its own as well.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Callable


@dataclass(eq=False)
class Held:
    """One answer said on the TV (or swiped on a phone or desk list, v0.12.2) and not yet committed."""
    item_id: str
    option_id: str
    text: str            # the remarks said on the card, joined with " / " (the answer's text)
    nonce: str | None    # the item's ``updated`` when it was answered (answer_item's expect_updated)
    title: str
    label: str           # the option's label (the "too late" line names it)
    at: float            # clock time of the hold
    via: str = "tv"      # answer_item's via on the commit: "tv", or the list session's mode
    device: str = ""     # the device whose list held it (only that device may undo it); "" on the TV
    group: str = ""      # a bulk answer's group id; "" for one answer
    tv: str = ""         # the TV device that said it (only that TV may undo it, ledger R4); "" off the TV


class UndoHold:
    def __init__(self, window_s: float = 20.0, clock: Callable[[], float] = time.monotonic):
        self.window_s = window_s
        self.clock = clock
        self._held: dict[str, Held] = {}   # item id -> hold, in hold order
        self._lock = threading.Lock()

    def hold(self, item_id: str, option_id: str, text: str, nonce: str | None, title: str,
             label: str, *, via: str = "tv", device: str = "", group: str = "", tv: str = "") -> Held:
        """Hold an answer (a second hold on the same item replaces the first)."""
        h = Held(item_id, option_id, text, nonce, title, label, self.clock(), via, device, group, tv)
        with self._lock:
            self._held.pop(item_id, None)
            self._held[item_id] = h
        return h

    def get(self, item_id: str) -> Held | None:
        """The hold on ``item_id``, left in place (None when it is not held)."""
        with self._lock:
            return self._held.get(item_id)

    def take(self, item_id: str) -> Held | None:
        """The hold on ``item_id``, removed (None when it is not held)."""
        with self._lock:
            return self._held.pop(item_id, None)

    def held(self) -> list[Held]:
        """Every hold, left in place, oldest first."""
        with self._lock:
            return list(self._held.values())

    def take_last(self) -> Held | None:
        """The most recent hold, removed (None when nothing is held)."""
        with self._lock:
            if not self._held:
                return None
            return self._held.pop(next(reversed(self._held)))

    def due(self) -> list[Held]:
        """Every hold at least ``window_s`` old, removed, oldest first."""
        now = self.clock()
        with self._lock:
            out = [h for h in self._held.values() if now - h.at >= self.window_s]
            for h in out:
                del self._held[h.item_id]
            return out

    def flush(self) -> list[Held]:
        """Every hold, removed, oldest first."""
        with self._lock:
            out, self._held = list(self._held.values()), {}
            return out

    def ids(self) -> set[str]:
        with self._lock:
            return set(self._held)
