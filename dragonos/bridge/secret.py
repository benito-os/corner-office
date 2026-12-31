"""The daemon's local secret: hooks and the channel server send it in ``X-DragonOS-Daemon`` on every request.

Loopback alone is not authentication: a web page in the owner's browser can POST to 127.0.0.1 (a "simple"
request needs no CORS preflight) and DNS rebinding can read responses. The daemon therefore requires this
secret, which only processes running as the owner can read from ``<config dir>/daemon-secret``
(``DRAGONOS_DAEMON_SECRET_FILE`` overrides the path).
"""
from __future__ import annotations

import os
import secrets
from pathlib import Path

HEADER = "X-DragonOS-Daemon"
MIN_LEN = 32


def config_dir() -> Path:
    """Stdlib twin of ``dragonos.config.config_dir()`` (``DRAGONOS_CONFIG``'s folder, else ``~/.dragonos``): the
    hook path must not import dragonos.config, which needs yaml."""
    env = os.environ.get("DRAGONOS_CONFIG")
    return Path(env).parent if env else Path.home() / ".dragonos"


def secret_path() -> Path:
    return Path(os.environ.get("DRAGONOS_DAEMON_SECRET_FILE") or (config_dir() / "daemon-secret"))


def read_secret(path: Path | None = None) -> str | None:
    """The secret, or None if the file is missing, unreadable or too short (callers then fall through)."""
    try:
        s = (path or secret_path()).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return s if len(s) >= MIN_LEN else None


def load_or_create(path: Path | None = None) -> str:
    """Daemon side: read the secret, or create it (random, mode 0600 where the OS supports it)."""
    p = path or secret_path()
    existing = read_secret(p)
    if existing:
        return existing
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(p.parent, 0o700)
    except OSError:
        pass
    value = secrets.token_urlsafe(32)
    tmp = p.with_name(p.name + f".{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(value)
    os.replace(tmp, p)
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass
    return value
