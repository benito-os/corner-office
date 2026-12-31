"""HTTP client for the DragonOS desk (bridge -> desk only; the desk never connects to the laptop).

Contract: docs/bridge-contract.md. stdlib urllib; loopback or tailnet URL.
"""
from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any


class DeskError(Exception):
    def __init__(self, status: int, body: str):
        super().__init__(f"dragon {status}: {body[:200]}")
        self.status = status
        self.body = body


class NotLive(DeskError):
    """409: no live TV session; the hook should fall through to normal terminal behaviour."""


@dataclass
class DeskClient:
    base_url: str
    token: str
    timeout: float = 10.0

    def _call(self, method: str, path: str, body: dict | None = None, timeout: float | None = None) -> tuple[int, Any]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(self.base_url.rstrip("/") + path, data=data, method=method)
        req.add_header("Authorization", f"Bearer {self.token}")
        req.add_header("Accept", "application/json")
        req.add_header("X-DragonOS-Bridge", "1")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:  # noqa: S310 (fixed base_url)
                raw = resp.read()
                return resp.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            if e.code == 409:
                raise NotLive(e.code, raw) from None
            raise DeskError(e.code, raw) from None

    # -- sessions
    def register_session(self, session: dict) -> None:
        self._call("PUT", f"/v1/sessions/{session['session_id']}", session)

    def unregister_session(self, session_id: str) -> None:
        try:
            self._call("DELETE", f"/v1/sessions/{session_id}")
        except (DeskError, OSError):  # OSError covers URLError and socket timeouts: best effort
            pass

    def post_event(self, session_id: str, event: dict) -> None:
        try:
            self._call("POST", f"/v1/sessions/{session_id}/events", event)
        except (DeskError, OSError):  # OSError covers URLError and socket timeouts: best effort
            pass

    # -- questions
    def post_question(self, question: dict, session: dict, expires_in: int) -> str:
        """202 -> question id. Raises NotLive (409) when no TV session is live."""
        _, body = self._call("POST", "/v1/questions", {"question": question, "session": session, "expires_in": expires_in})
        return str((body or {}).get("id") or question["id"])

    def wait_answer(self, question_id: str, deadline: float, poll: float = 25.0,
                    cancel: threading.Event | None = None) -> dict | None:
        """Long-poll until answered (dict), withdrawn/expired (None), deadline passed (None) or ``cancel`` set
        (None; checked between legs, so a leg in flight finishes first, unless the desk ends it with a 410)."""
        def pause(s: float) -> None:
            if cancel is not None:
                cancel.wait(s)
            else:
                time.sleep(s)

        while True:
            if cancel is not None and cancel.is_set():
                return None
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            wait = max(1, int(min(poll, left)))
            try:
                status, body = self._call("GET", f"/v1/questions/{question_id}/answer?wait={wait}", timeout=wait + 10)
            except DeskError as e:
                if e.status in (404, 410):
                    return None
                pause(min(5.0, max(0.5, left)))
                continue
            except (OSError, ValueError):  # desk unreachable / timed out / junk body: retry until the deadline
                pause(min(5.0, max(0.5, deadline - time.monotonic())))
                continue
            if status == 200 and body:
                return body
            # 204: not yet

    def withdraw(self, question_id: str, reason: str = "timeout") -> None:
        try:
            self._call("DELETE", f"/v1/questions/{question_id}?reason={reason}")
        except (DeskError, OSError):  # OSError covers URLError and socket timeouts: best effort
            pass

    # -- inbox (channel mode): unsolicited owner utterances for a session
    def poll_inbox(self, session_id: str, wait: int = 25) -> list[dict]:
        status, body = self._call("GET", f"/v1/sessions/{session_id}/inbox?wait={wait}", timeout=wait + 10)
        if status == 200 and body:
            return list(body.get("messages") or [])
        return []
