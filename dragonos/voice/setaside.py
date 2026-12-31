"""Card-only items one TV device has set aside (Dragon's UX-2 parked list, per device).

An approval said on a card-only item is never an answer: the engine ledgers the owner's choice and sets the
item aside for that device, so it leaves the device's strip, badge and navigation. The entry is bound to the
item's nonce (its ``updated`` stamp): when the item changes or leaves the queue, the entry is dropped and the
item shows again. Kept in ``<state_dir>/devices/<device>.yml`` as ``{set_aside: {item_id: nonce}}``
(``devices.write_private``), or in memory when ``path`` is None. An unreadable file starts empty.
"""
from __future__ import annotations

import logging
from pathlib import Path

import yaml

from dragonos.desk.devices import write_private

log = logging.getLogger("dragonos.voice.setaside")


class SetAside:
    def __init__(self, path: Path | None):
        self.path = Path(path) if path is not None else None
        self._entries: dict[str, str] = self._load()

    def _load(self) -> dict[str, str]:
        if self.path is None:
            return {}
        try:
            raw = yaml.safe_load(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as e:
            log.warning("voice: set-aside file %s not read (%s); starting empty", self.path, e)
            return {}
        entries = raw.get("set_aside") if isinstance(raw, dict) else None
        if not isinstance(entries, dict):
            return {}
        return {k: v for k, v in entries.items() if isinstance(k, str) and isinstance(v, str)}

    def _save(self) -> None:
        if self.path is None:
            return
        try:
            write_private(self.path, yaml.safe_dump({"set_aside": dict(self._entries)}, sort_keys=True))
        except OSError as e:
            log.warning("voice: set-aside file %s not written: %s", self.path, e)

    def add(self, item_id: str, nonce: str | None) -> None:
        self._entries[item_id] = nonce or ""
        self._save()

    def remove(self, item_id: str) -> None:
        """Take ``item_id`` off the list (v0.12.2 G2.1, a list's Later cleared); an unknown id is a no-op."""
        if self._entries.pop(item_id, None) is not None:
            self._save()

    def ids(self, current: dict[str, str | None]) -> set[str]:
        """The ids still set aside, given ``current`` (item id -> its nonce now, for every queued item). An
        entry whose item left the queue or whose nonce changed is dropped (and the file rewritten)."""
        stale = [k for k, v in self._entries.items() if k not in current or (current[k] or "") != v]
        if stale:
            for k in stale:
                del self._entries[k]
            self._save()
        return set(self._entries)
