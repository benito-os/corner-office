"""Device tokens: ``<config dir>/devices.yml`` holds a scrypt hash per named device.

A token is shown once, by ``add``; only its hash is stored and nothing here logs it.
The file lives beside config.yml, not in the store, so the store can sync by git
without carrying credentials.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import yaml

from dragonos.lanes.dragon import DRAGON_HOST

KINDS = ("tv", "phone", "desk", "bridge", "laptop", "host", "hook", "hub")   # v0.14.0: + hook; Hubs Phase 9: + hub
# Hubs Phase 9 (offload design §1): a ``hub`` device is bound when minted to one hub slug (the hub hook's slug rule);
# its projects and repos are read from config ``hubs.map.<slug>`` at request time, never stored here.
HUB_SLUG_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,40}")
# v0.13.0: a ``host`` device's role, fixed when it is minted. ``vps`` (serve's own in-process lanes) is never
# a device: ``box`` is the box session host, ``laptop`` the lane host.
HOST_ROLES = ("box", "laptop")
# harden H3 (D2): the Dragon host's token is a host of this role with the dragon flag; one constant with the
# lanes' DRAGON_HOST (Task 14 minor: they were two "box" literals)
DRAGON_ROLE = DRAGON_HOST
VERIFY_FAIL_TTL = 60.0  # seconds a missed token is refused without another scrypt pass
MAX_FAILS = 1024        # remembered misses; past it the expired ones go, then all of them
NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
MIN_TOKEN = 24          # characters; a shorter token never verifies (Dragon's rule)
TOKEN_BYTES = 24        # secrets.token_urlsafe(24): 32 characters
SCRYPT_N, SCRYPT_R, SCRYPT_P = 16384, 8, 1
SALT_BYTES, KEY_BYTES = 16, 32
MAX_SCRYPT = 2          # verify passes at once: each scrypt pass holds 16 MiB
_SCRYPT_SLOTS = threading.BoundedSemaphore(MAX_SCRYPT)   # never taken with a registry lock held
log = logging.getLogger("dragonos.desk.devices")


@dataclass
class Device:
    name: str
    kind: str
    added: str
    role: str = ""   # a host's role (HOST_ROLES); "" for every other kind
    dragon: bool = False   # harden H3 (D2): the Dragon host's token (kind host, role box only)
    hub: str = ""   # Hubs Phase 9: the hub slug a ``hub`` device is bound to; "" for every other kind


class DeviceError(ValueError):
    """A refused add or revoke, or an unreadable devices.yml."""


def role_of(device) -> str | None:
    """The host role a device (or a principal: anything with ``kind`` and ``role``) acts as: a ``laptop``
    device is role ``laptop`` (as before 0.13.0), a ``host`` its role when it is one of ``HOST_ROLES``;
    None for every other kind and for a host row with an unknown role (fails closed)."""
    kind = getattr(device, "kind", None)
    if kind == "laptop":
        return "laptop"
    role = getattr(device, "role", "")
    return role if kind == "host" and role in HOST_ROLES else None


def write_private(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` atomically, owner read/write only where the OS honours modes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.unlink()
    except FileNotFoundError:
        pass
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _hash(token: str) -> str:
    salt = secrets.token_bytes(SALT_BYTES)
    key = hashlib.scrypt(token.encode("utf-8"), salt=salt, n=SCRYPT_N, r=SCRYPT_R,
                         p=SCRYPT_P, dklen=KEY_BYTES)
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt.hex()}${key.hex()}"


def _matches(token: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, key = stored.split("$")
        if scheme != "scrypt":
            return False
        want = bytes.fromhex(key)
        got = hashlib.scrypt(token.encode("utf-8"), salt=bytes.fromhex(salt), n=int(n),
                             r=int(r), p=int(p), dklen=len(want))
    except (ValueError, TypeError):   # a malformed hash never matches
        return False
    return hmac.compare_digest(got, want)


class DeviceRegistry:
    """Named device tokens; ``path=None`` keeps them in memory (tests, make_server's default)."""

    def __init__(self, path: Path | None, clock: Callable[[], float] = time.monotonic):
        self.path = Path(path) if path is not None else None
        self.clock = clock
        self._lock = threading.Lock()
        self._memory: list[dict] = []
        self._generation = 0          # the in-memory registry's stand-in for the file stamp
        self._cache: dict[str, Device] = {}   # sha256(token) -> device, while the stamp holds
        self._fails: dict[str, float] = {}    # sha256(token) -> clock() of its miss, likewise
        self._cache_stamp: object = None

    # -- storage --------------------------------------------------------
    def _stamp(self) -> object:
        if self.path is None:
            return self._generation
        try:
            st = self.path.stat()
        except FileNotFoundError:
            return None
        return (st.st_mtime_ns, st.st_size)

    def _rows(self) -> list[dict]:
        if self.path is None:
            return [dict(row) for row in self._memory]
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        except OSError as e:
            raise DeviceError(f"{self.path.as_posix()}: unreadable: {e}") from None
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError as e:
            raise DeviceError(f"{self.path.as_posix()}: not YAML: {e}") from None
        rows = (data or {}).get("devices", []) if isinstance(data, dict | None) else None
        if not isinstance(rows, list) or not all(
                isinstance(row, dict)
                and all(isinstance(row.get(k), str) for k in ("name", "kind", "added", "hash"))
                and isinstance(row.get("role", ""), str)
                and isinstance(row.get("dragon", False), bool)
                and isinstance(row.get("hub", ""), str)
                for row in rows):
            raise DeviceError(f"{self.path.as_posix()}: expected devices: "
                              "[{name, kind, added, hash[, role][, dragon][, hub]}]")
        return rows

    def _save(self, rows: list[dict]) -> None:
        if self.path is None:
            self._memory = rows
            self._generation += 1
            return
        write_private(self.path, yaml.safe_dump({"devices": rows}, sort_keys=False))

    @staticmethod
    def _device(row: dict) -> Device:
        # harden H3: the dragon flag counts only on a host of role box (a hand-edited row elsewhere is not one)
        dragon = row.get("dragon") is True and row["kind"] == "host" and row.get("role") == DRAGON_ROLE
        # Hubs Phase 9: the hub slug counts only on a hub row, and only when it is a slug (a hand-edited row elsewhere
        # is ignored; a hub row without a usable slug is bound to nothing, so every card route refuses it)
        hub = row.get("hub", "") if row["kind"] == "hub" else ""
        hub = hub if isinstance(hub, str) and HUB_SLUG_RE.fullmatch(hub) else ""
        return Device(name=row["name"], kind=row["kind"], added=row["added"], role=row.get("role", ""),
                      dragon=dragon, hub=hub)

    # -- API ------------------------------------------------------------
    def add(self, name: str, kind: str, role: str = "", dragon: bool = False, hub: str = "") -> str:
        """Register ``name`` and return its new token (the only time it is ever shown). Kind ``host``
        needs a ``role`` in ``HOST_ROLES``; every other kind refuses one. ``dragon`` (harden H3, D2): the Dragon
        host's token, only for kind ``host`` role ``box``. ``hub`` (Hubs Phase 9): kind ``hub`` needs a hub slug
        (``HUB_SLUG_RE``); every other kind refuses one."""
        if not isinstance(name, str) or not NAME_RE.fullmatch(name):
            raise DeviceError(f"bad device name {name!r}: 1-32 of a-z, 0-9 and -, "
                              "starting with a letter or digit")
        if kind not in KINDS:
            raise DeviceError(f"bad kind {kind!r}: one of {', '.join(KINDS)}")
        if kind == "host" and role not in HOST_ROLES:
            raise DeviceError(f"a host needs a role: one of {', '.join(HOST_ROLES)}")
        if kind != "host" and role:
            raise DeviceError(f"a {kind} takes no role (only a host does)")
        if dragon and (kind != "host" or role != DRAGON_ROLE):
            raise DeviceError(f"--dragon is for a host of role {DRAGON_ROLE} only")
        if kind == "hub" and not (isinstance(hub, str) and HUB_SLUG_RE.fullmatch(hub)):
            raise DeviceError("a hub device needs --hub <slug>: 1-41 of a-z, 0-9 and -, starting with a letter or "
                              "digit (the hub's DRAGON_HUB)")
        if kind != "hub" and hub:
            raise DeviceError(f"a {kind} takes no hub (only a hub device does)")
        with self._lock:
            rows = self._rows()
            if any(row["name"] == name for row in rows):
                raise DeviceError(f"device {name} exists; revoke it first")
            token = secrets.token_urlsafe(TOKEN_BYTES)
            # microseconds: a revoke and re-add within one second still differ (Session.added)
            added = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            row = {"name": name, "kind": kind, "added": added}
            if role:
                row["role"] = role   # only a host's row has one: older readers see the same rows
            if dragon:
                row["dragon"] = True   # only the Dragon host's row has the key
            if hub:
                row["hub"] = hub   # only a hub device's row has the key: older readers see the same rows
            rows.append({**row, "hash": _hash(token)})
            self._save(rows)
        return token

    def revoke(self, name: str) -> bool:
        """Remove ``name``; False when there was no such device."""
        with self._lock:
            rows = self._rows()
            kept = [row for row in rows if row["name"] != name]
            if len(kept) == len(rows):
                return False
            self._save(kept)
        return True

    def list(self) -> list[Device]:
        with self._lock:
            return [self._device(row) for row in self._rows()]

    def exists(self, name: str) -> bool:
        """True while ``name`` is registered; an unreadable file fails closed (False)."""
        with self._lock:
            try:
                return any(row["name"] == name for row in self._rows())
            except DeviceError as e:
                log.warning("devices: %s", e)
                return False

    def added_of(self, name: str) -> str | None:
        """``name``'s ``added`` stamp (a re-added device has a new one), or None when it is not
        registered; an unreadable file fails closed (None)."""
        with self._lock:
            try:
                rows = self._rows()
            except DeviceError as e:
                log.warning("devices: %s", e)
                return None
        return next((row["added"] for row in rows if row["name"] == name), None)

    def verify(self, token: str) -> Device | None:
        """The device ``token`` belongs to, or None. Fails closed on an unreadable file.

        The rows are read under the lock and scrypt runs outside it, so a slow check never
        holds up another caller; at most ``MAX_SCRYPT`` verify passes run at once. A hit is cached, and a miss refused for ``VERIFY_FAIL_TTL``
        seconds without scrypt, both until the file's stamp changes (an add shows at once)."""
        if not isinstance(token, str) or len(token) < MIN_TOKEN:
            return None
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with self._lock:
            stamp = self._stamp()
            if stamp != self._cache_stamp:
                self._cache, self._fails = {}, {}
                self._cache_stamp = stamp
            if digest in self._cache:
                return self._cache[digest]
            failed = self._fails.get(digest)
            if failed is not None and self.clock() - failed < VERIFY_FAIL_TTL:
                return None
            try:
                rows = self._rows()
            except DeviceError as e:
                log.warning("devices: %s", e)
                return None
        with _SCRYPT_SLOTS:   # bounds memory under many distinct bad tokens at once
            found = next((self._device(row) for row in rows if _matches(token, row["hash"])), None)
        with self._lock:
            if self._stamp() == stamp == self._cache_stamp:   # still the rows just checked
                if found is not None:
                    self._cache[digest] = found
                else:
                    self._remember_fail(digest)
        return found

    def _remember_fail(self, digest: str) -> None:
        now = self.clock()
        if len(self._fails) >= MAX_FAILS:
            self._fails = {d: t for d, t in self._fails.items() if now - t < VERIFY_FAIL_TTL}
            if len(self._fails) >= MAX_FAILS:
                self._fails = {}
        self._fails[digest] = now
