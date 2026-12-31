"""push.yml: the Web Push subscriptions, per device, in the config directory (never the store).

The file is ``{"subscriptions": [{"device", "endpoint", "keys", "added"}]}``, written owner-only
(0600). An endpoint is a capability URL (anyone holding it can push to that browser): it never
goes into a log line or an exception message. Every call re-reads the file under a lock, so a
``dragonos device revoke`` from the CLI is seen by a running ``serve``.
"""
from __future__ import annotations

import logging
import re
import threading
from datetime import datetime, timezone
from pathlib import Path

import yaml

from dragonos import config
from dragonos.desk.devices import write_private

log = logging.getLogger("dragonos.push")

MAX_PER_DEVICE = 5
MAX_ENDPOINT = 2048
MAX_KEY = 256
KEY_RE = re.compile(r"[A-Za-z0-9_-]+={0,2}")
KEY_NAMES = ("p256dh", "auth")

_warned = False   # "push.yml unreadable" is logged once per process


class SubscriptionError(ValueError):
    """A subscription body the desk refuses. The message never names the endpoint."""


def default_path() -> Path:
    return config.config_dir() / "push.yml"


def clean_subscription(body: object) -> dict:
    """``{"endpoint", "keys": {"p256dh", "auth"}}`` from a browser's ``PushSubscription.toJSON()``;
    every other field is dropped. Anything malformed is a SubscriptionError."""
    if not isinstance(body, dict):
        raise SubscriptionError("subscription must be a JSON object")
    endpoint = body.get("endpoint")
    if not isinstance(endpoint, str) or not endpoint.startswith("https://"):
        raise SubscriptionError("endpoint must be an https:// URL")
    if len(endpoint) > MAX_ENDPOINT:
        raise SubscriptionError(f"endpoint longer than {MAX_ENDPOINT} characters")
    keys = body.get("keys")
    if not isinstance(keys, dict):
        raise SubscriptionError("keys must be an object with p256dh and auth")
    clean_keys = {}
    for name in KEY_NAMES:
        value = keys.get(name)
        if (not isinstance(value, str) or not 1 <= len(value) <= MAX_KEY
                or not KEY_RE.fullmatch(value)):
            raise SubscriptionError(f"keys.{name} must be 1-{MAX_KEY} base64url characters")
        clean_keys[name] = value
    return {"endpoint": endpoint, "keys": clean_keys}


def _valid_row(row: object) -> bool:
    if not isinstance(row, dict):
        return False
    if not all(isinstance(row.get(k), str) for k in ("device", "endpoint", "added")):
        return False
    try:
        clean_subscription(row)
    except SubscriptionError:
        return False
    return True


class PushStore:
    """The subscriptions in ``path`` (push.yml)."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()

    # -- storage --------------------------------------------------------
    def _rows(self) -> list[dict]:
        global _warned
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        try:
            data = yaml.safe_load(text)
            rows = (data or {}).get("subscriptions", []) if isinstance(data, dict | None) else None
            if not isinstance(rows, list) or not all(_valid_row(row) for row in rows):
                raise ValueError("wrong shape")
        except (OSError, ValueError, yaml.YAMLError, AttributeError):
            if not _warned:
                _warned = True
                log.warning("push: push.yml unreadable, treated as empty")
            return []
        return [{"device": r["device"], "endpoint": r["endpoint"],
                 "keys": {k: r["keys"][k] for k in KEY_NAMES}, "added": r["added"]} for r in rows]

    def _save(self, rows: list[dict]) -> None:
        write_private(self.path, yaml.safe_dump({"subscriptions": rows}, sort_keys=False))

    @staticmethod
    def _sub(row: dict) -> dict:
        return {"endpoint": row["endpoint"], "keys": dict(row["keys"])}

    # -- writes ---------------------------------------------------------
    def add(self, device: str, sub: dict) -> None:
        """Store ``sub`` for ``device``. An endpoint already stored (on any device) is replaced and
        moves to ``device``; past MAX_PER_DEVICE the device's oldest subscription goes."""
        sub = clean_subscription(sub)
        added = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        with self._lock:
            rows = [r for r in self._rows() if r["endpoint"] != sub["endpoint"]]
            rows.append({"device": device, "endpoint": sub["endpoint"], "keys": sub["keys"],
                         "added": added})
            mine = [r for r in rows if r["device"] == device]
            for old in mine[:max(0, len(mine) - MAX_PER_DEVICE)]:   # file order: oldest first
                rows.remove(old)
            self._save(rows)

    def _remove_where(self, match) -> int:
        with self._lock:
            rows = self._rows()
            keep = [r for r in rows if not match(r)]
            gone = len(rows) - len(keep)
            if gone:
                self._save(keep)
            return gone

    def remove(self, device: str, endpoint: str) -> bool:
        """Remove ``device``'s subscription at ``endpoint``; another device's is left alone."""
        return self._remove_where(
            lambda r: r["device"] == device and r["endpoint"] == endpoint) > 0

    def remove_endpoint(self, endpoint: str) -> bool:
        """Remove the subscription at ``endpoint`` whatever its device (the push service said gone)."""
        return self._remove_where(lambda r: r["endpoint"] == endpoint) > 0

    def drop_device(self, name: str) -> int:
        """Remove every subscription of device ``name``; the count removed."""
        return self._remove_where(lambda r: r["device"] == name)

    # -- reads ----------------------------------------------------------
    def all(self) -> list[tuple[str, dict]]:
        with self._lock:
            return [(r["device"], self._sub(r)) for r in self._rows()]

    def listing(self) -> list[tuple[str, str, str]]:
        """``(device, endpoint, added)`` per subscription, file order (``dragonos push list``)."""
        with self._lock:
            return [(r["device"], r["endpoint"], r["added"]) for r in self._rows()]

    def for_device(self, name: str) -> list[dict]:
        with self._lock:
            return [self._sub(r) for r in self._rows() if r["device"] == name]

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        with self._lock:
            for r in self._rows():
                out[r["device"]] = out.get(r["device"], 0) + 1
        return out
