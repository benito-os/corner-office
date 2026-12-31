"""Log redaction: no device token ever reaches a log line.

Ported from Dragon v1 ``dragon/server.py`` (``redact``, ``RedactFilter``) unchanged.
"""
from __future__ import annotations

import logging
import re

_TOKEN_QS = re.compile(r"(?i)(token=)[^&\s\"']+")
_BEARER = re.compile(r"(?i)(bearer\s+)[^\s\"']+")


def redact(text: str, secrets: tuple[str, ...] = ()) -> str:
    """``text`` with ``?token=`` values, Bearer values and the given secrets replaced by ***. A secret is
    replaced only as a whole token (not inside a longer word: a test token "dev" leaves "device" alone)."""
    for sec in secrets:
        if sec:
            text = re.sub(rf"(?<![A-Za-z0-9_\-]){re.escape(sec)}(?![A-Za-z0-9_\-])", "***", text)
    text = _TOKEN_QS.sub(r"\1***", text)
    return _BEARER.sub(r"\1***", text)


class RedactFilter(logging.Filter):
    """Handler filter: no token ever reaches a log line (ours or websockets' own request logging)."""

    def __init__(self, secrets: tuple[str, ...] = ()) -> None:
        super().__init__()
        self.secrets = tuple(x for x in secrets if x)

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:  # noqa: BLE001 - a bad format string is not ours to fix here
            return True
        clean = redact(msg, self.secrets)
        if clean != msg:
            record.msg, record.args = clean, None
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = redact(record.exc_text, self.secrets)
        if record.stack_info:
            record.stack_info = redact(record.stack_info, self.secrets)
        return True
