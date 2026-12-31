"""Log redaction, ported from Dragon v1 tests/test_hardening.py (C1 / M2: logs)."""
from __future__ import annotations

import logging

from dragonos.desk.redact import RedactFilter, redact


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


def test_redact_helper():
    line = 'GET /?token=abc123&x=1 Authorization: Bearer zz9 said s3cret-long-value'
    out = redact(line, ("s3cret-long-value",))
    assert "abc123" not in out and "zz9" not in out and "s3cret-long-value" not in out
    assert "token=***&x=1" in out and "Bearer ***" in out


def test_redact_weak_secret_only_as_a_whole_token():
    assert redact("device dev (dev) dev-tools", ("dev",)) == "device *** (***) dev-tools"


def test_redact_covers_tracebacks_and_stack_info():
    secret = "S" * 30
    cap = _Capture()
    cap.setFormatter(logging.Formatter("%(message)s"))
    cap.addFilter(RedactFilter((secret,)))
    lg = logging.getLogger("dragonos.test-redact")
    lg.addHandler(cap)
    lg.propagate = False
    try:
        try:
            raise ValueError(f"bad url /?token={secret} and {secret}")
        except ValueError as e:
            lg.error("failed", exc_info=e)
        lg.warning("here", stack_info=True, extra={})
        rec = logging.LogRecord("x", logging.WARNING, __file__, 1, "s", None, None,
                                sinfo=f"stack {secret}")
        cap.handle(rec)
    finally:
        lg.removeHandler(cap)
        lg.propagate = True
    text = "\n".join(cap.lines)
    assert "ValueError" in text and "stack ***" in text
    assert secret not in text


def test_token_query_redacted_without_named_secrets():
    """serve installs RedactFilter() with no secrets: device tokens are only hashed on disk,
    so the ?token= and Bearer patterns are what keep them out of log lines."""
    cap = _Capture()
    cap.setFormatter(logging.Formatter("%(message)s"))
    cap.addFilter(RedactFilter())
    lg = logging.getLogger("dragonos.test-redact-plain")
    lg.addHandler(cap)
    lg.propagate = False
    try:
        lg.warning("desk: %s %s failed", "GET", "/?mode=tv&token=abcdefghijklmnopqrstuvwx")
    finally:
        lg.removeHandler(cap)
        lg.propagate = True
    assert cap.lines == ["desk: GET /?mode=tv&token=*** failed"]
