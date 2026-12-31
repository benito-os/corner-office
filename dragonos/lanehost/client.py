"""The lane host's HTTP client for the box's desk (laptop Bearer token, stdlib urllib)."""
from __future__ import annotations

import json
import os
import re
import tempfile
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path
from urllib.parse import quote, urlencode

from dragonos.store.backup import _backups
from dragonos.lanes.dragon import LEASE_HEADER, LEASE_REFUSED
from dragonos.lanes.errors import errtext

_BACKUP_NAME_RE = re.compile(r"^store-\d{4}-\d{2}-\d{2}\.db$")
_CHUNK = 256 * 1024
WORK_SLACK_S = 10   # a long-poll's socket timeout: its wait plus this
HANDOFF_TIMEOUT_S = 450   # a handoff waits out the box lane's stop path (wrap-up turn and push)


class BoxError(Exception):
    """The box could not be reached, or answered 5xx / something unreadable: try again later."""


def lease_refused(e: BaseException) -> bool:
    """A 403 ``lease`` (harden H3): another Dragon host process holds the poll lease. Retryable: the write or poll
    goes through once this process holds it again."""
    return isinstance(e, BoxRefused) and e.status == 403 and isinstance(e.body, dict) \
        and e.body.get("error") == LEASE_REFUSED


class BoxRefused(Exception):
    """The box answered 4xx: retrying the same request will not help."""

    def __init__(self, status: int, body):
        super().__init__(f"box refused ({status}): {body}")
        self.status = status
        self.body = body


def _number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value == value \
        and value >= 0


def _usage(raw) -> dict[str, dict]:
    """A work reply's ``usage``: the rows whose today and ceiling are numbers >= 0 (a pre-0.12 box
    sends none: ``{}``)."""
    if not isinstance(raw, dict):
        return {}
    return {slug: {"today": float(row["today"]), "ceiling": float(row["ceiling"])}
            for slug, row in raw.items()
            if isinstance(slug, str) and isinstance(row, dict)
            and _number(row.get("today")) and _number(row.get("ceiling"))}


def _body(raw: bytes):
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return raw.decode("utf-8", "replace")


class BoxClient:
    def __init__(self, base_url: str, token: str, *, timeout: float = 35.0, lease: str | None = None):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        # Harden H3: the Dragon host's poll lease (``X-Host-Lease`` on every call; memory only); None elsewhere.
        self.lease = lease
        self._opener = urllib.request.build_opener()   # never the process-wide installed one
        # v0.12.0 D6: the last work reply's ``usage`` ({slug: {"today", "ceiling"}}, numbers only).
        self.usage: dict[str, dict] = {}

    # -- transport --------------------------------------------------------
    def _open(self, method: str, path: str, body=None, *, timeout: float | None = None,
              headers: dict | None = None):
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        lease = {LEASE_HEADER: self.lease} if self.lease else {}
        req = urllib.request.Request(self.base_url + path, data=data, method=method, headers={
            "Authorization": f"Bearer {self.token}", "Content-Type": "application/json",
            "Accept": "application/json", **lease, **(headers or {})})
        try:
            return self._opener.open(req, timeout=self.timeout if timeout is None else timeout)
        except urllib.error.HTTPError as e:
            with e:
                raw = e.read()
            if 400 <= e.code < 500:
                raise BoxRefused(e.code, _body(raw)) from None
            raise BoxError(f"box answered {e.code}: {_body(raw)}") from None
        except (urllib.error.URLError, OSError, ValueError) as e:   # refused, reset, timeout, bad URL
            raise BoxError(f"box unreachable: {errtext(e)}") from None

    def _json(self, method: str, path: str, body=None, *, timeout: float | None = None,
              headers: dict | None = None):
        with self._open(method, path, body, timeout=timeout, headers=headers) as r:
            try:
                raw = r.read()
            except OSError as e:
                raise BoxError(f"box connection lost: {errtext(e)}") from None
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise BoxError("box answered something that is not JSON") from None

    # -- routes -----------------------------------------------------------
    def work(self, wait: int, capabilities: list[str] | None = None, *, sessions: bool = False,
             memory: str | None = None, notes: list[str] | None = None, free: str | None = None,
             pull: str | None = None) -> list[dict]:
        """``GET /api/host/work?wait=<s>[&caps=a,b][&sessions=1]``: this host's work (start / deliver / stop),
        oldest lane first. ``capabilities`` reports this host's words (``[]`` sends ``caps=``); None omits it.
        ``sessions`` (v0.13.0) asks for the role's session work too (``{"sid", "action", "entry"[, "nonce"]}``).
        ``memory`` (Task 14): this host's Claude home desk line (``""`` clears it); ``notes``: new conflict lines
        for serve's ledger, once each. Harden K-1: ``free`` is this host's capacity figure (e.g. ``"1.1 GB"``,
        ``""`` clears it) and ``pull`` the UTC time of its last Claude home pull (``...Z``); None omits either."""
        wait = int(min(max(wait, 0), 30))
        query = f"wait={wait}" + ("" if capabilities is None else "&caps=" + ",".join(capabilities))
        if sessions:
            query += "&sessions=1"
        if memory is not None:
            query += "&memory=" + quote(memory, safe="")
        if free is not None:
            query += "&free=" + quote(free, safe="")
        if pull is not None:
            query += "&pull=" + quote(pull, safe="")
        for note in notes or ():
            query += "&note=" + quote(note, safe="")
        data = self._json("GET", f"/api/host/work?{query}", timeout=wait + WORK_SLACK_S)
        work = data.get("work") if isinstance(data, dict) else None
        if not isinstance(work, list):
            raise BoxError("box answered work without a work list")
        self.usage = _usage(data.get("usage"))
        return [w for w in work if isinstance(w, dict)]

    def item(self, item_id: str) -> dict:
        return self._json("GET", f"/api/items/{quote(item_id, safe='')}")

    def projects(self) -> list[dict]:
        data = self._json("GET", "/api/projects")
        if not isinstance(data, list):
            raise BoxError("box answered projects that are not a list")
        return data

    # -- v0.13.0 Task 9: the read routes of a host token (the read tools, ``lanes.storetools.HttpAccess``) --
    def items(self, **filters) -> list[dict]:
        """``GET /api/items[?state=&kind=&project=]``."""
        query = urlencode({k: v for k, v in filters.items() if k in ("state", "kind", "project") and v})
        data = self._json("GET", "/api/items" + (f"?{query}" if query else ""))
        if not isinstance(data, list):
            raise BoxError("box answered items that are not a list")
        return data

    def ledger(self, ref: str, limit: int = 50, *, project: bool = False) -> list[str]:
        """``GET /api/items/<id>/ledger?limit=`` (``project``: ``/api/projects/<slug>/ledger``): the lines."""
        base = "projects" if project else "items"
        data = self._json("GET", f"/api/{base}/{quote(ref, safe='')}/ledger?limit={int(limit)}")
        lines = data.get("lines") if isinstance(data, dict) else None
        if not isinstance(lines, list):
            raise BoxError("box answered a ledger without lines")
        return [str(line) for line in lines]

    def brief(self) -> dict:
        """``GET /api/brief``: ``{"date", "text"}``."""
        return self._json("GET", "/api/brief")

    def sessions(self) -> dict:
        """``GET /api/sessions``: ``{"pinned", "live", "recent", ...}``."""
        return self._json("GET", "/api/sessions")

    def session(self, sid: str, limit: int = 50) -> dict:
        """``GET /api/sessions/<sid>?limit=``: ``{"session", "entries", "partial"}``."""
        return self._json("GET", f"/api/sessions/{quote(sid, safe='')}?limit={int(limit)}")

    def accepted(self, since: int = 0) -> tuple[list[dict], int]:
        """Hook v3 I-1: ``GET /api/claude-home/accepted?since=``: serve's accepted home changes from line ``since``
        (``{sid, card_id, path, sha256, when}``) and the next line number."""
        data = self._json("GET", f"/api/claude-home/accepted?since={int(since)}")
        entries = data.get("accepted") if isinstance(data, dict) else None
        nxt = data.get("next") if isinstance(data, dict) else None
        if not isinstance(entries, list) or not isinstance(nxt, int) or isinstance(nxt, bool):
            raise BoxError("box answered an accepted list without accepted and next")
        return [e for e in entries if isinstance(e, dict)], nxt

    def propose(self, sid: str, proposals: dict) -> dict:
        """``POST /api/sessions/<sid>/proposals {items?, notes?, status?}``: one ``propose_record`` call into
        the session's record, all or none."""
        return self._json("POST", f"/api/sessions/{quote(sid, safe='')}/proposals", proposals)

    def dragon(self, tool: str, body: dict, nonce: str) -> dict:
        """v0.13.0 Task 10: ``POST /api/dragon/<tool>`` with the open owner turn's nonce (``X-Dragon-Nonce``,
        held in memory only); a refusal is ``BoxRefused`` with serve's body."""
        return self._json("POST", f"/api/dragon/{quote(tool, safe='')}", body,
                          headers={"X-Dragon-Nonce": nonce})

    def stream(self, sid: str, frames: list[dict]) -> dict:
        """v0.13.0 G4: ``POST /api/sessions/<sid>/stream {frames}``: a batch of the session's thread frames for
        serve's watchers (each frame carries its own ``run``/``seq``/``n`` where it has them; not stored)."""
        return self._json("POST", f"/api/sessions/{quote(sid, safe='')}/stream", {"frames": frames})

    def put_lane(self, item_id: str, record: dict) -> dict:
        """``PUT /api/lanes/<id>``: the box's copy of the lane record, as it saved it."""
        data = self._json("PUT", f"/api/lanes/{quote(item_id, safe='')}", record)
        return data.get("lane") if isinstance(data, dict) else data

    def transcript(self, item_id: str, entries: list[dict]) -> dict:
        """``POST /api/lanes/<id>/transcript``: the box's reply, ``{"appended": n, "last_seq":
        {run: n}}`` (D9). A pre-0.12 box answers no ``last_seq``: ``{}`` then; a bad one is dropped."""
        data = self._json("POST", f"/api/lanes/{quote(item_id, safe='')}/transcript",
                          {"entries": entries})
        return self._mirror_reply(data)

    @staticmethod
    def _mirror_reply(data) -> dict:
        if not isinstance(data, dict):
            return {"appended": 0, "last_seq": {}}
        raw = data.get("last_seq")
        last = {r: s for r, s in raw.items()
                if isinstance(r, str) and isinstance(s, int) and not isinstance(s, bool)} \
            if isinstance(raw, dict) else {}
        try:
            appended = int(data.get("appended", 0))
        except (TypeError, ValueError):
            appended = 0
        return {"appended": appended, "last_seq": last}

    def put_session(self, sid: str, record: dict) -> dict:
        """v0.13.0 Task 13: ``PUT /api/sessions/<sid>``: this host's session record; serve merges it with the
        fields it writes itself and answers its merged record."""
        data = self._json("PUT", f"/api/sessions/{quote(sid, safe='')}", record)
        return data.get("session") if isinstance(data, dict) else data

    def session_transcript(self, sid: str, entries: list[dict]) -> dict:
        """v0.13.0 Task 13: ``POST /api/sessions/<sid>/transcript``: as ``transcript`` for a session."""
        data = self._json("POST", f"/api/sessions/{quote(sid, safe='')}/transcript", {"entries": entries})
        return self._mirror_reply(data)

    def post_transcript(self, item_id: str, entries: list[dict]) -> int:
        """``POST /api/lanes/<id>/transcript``: the number of entries the box kept."""
        return self.transcript(item_id, entries)["appended"]

    def handoff(self, item_id: str, *, to: str | None = None, unpin: bool = False,
                note: dict | None = None) -> dict:
        """``POST /api/items/<id>/handoff``: ``to`` moves the lane, ``unpin`` clears the pin, ``note``
        (done/next/open/branch/head) writes the handoff note; exactly one of them."""
        body = {"note": note} if note is not None else {"unpin": True} if unpin else {"to": to}
        return self._json("POST", f"/api/items/{quote(item_id, safe='')}/handoff", body,
                          timeout=HANDOFF_TIMEOUT_S)

    def attach_image(self, item_id: str, data: bytes, *, alt: str = "", caption: str = "",
                     role: str = "") -> dict:
        """v0.16.0: ``POST /api/items/<id>/images`` (base64 body): ``{"image", "changed"}``."""
        import base64
        body = {"data": base64.b64encode(data).decode("ascii"), "alt": alt, "caption": caption, "role": role}
        return self._json("POST", f"/api/items/{quote(item_id, safe='')}/images", body, timeout=60)

    def needs(self, item_id: str, needs: list[str]) -> dict:
        """``POST /api/items/<id>/needs``: the item's needs become exactly ``needs``."""
        return self._json("POST", f"/api/items/{quote(item_id, safe='')}/needs",
                          {"needs": list(needs)})

    def fetch_backup(self, dest_dir: Path, keep: int = 7) -> Path | None:
        """``GET /api/backups/latest`` into ``dest_dir/store-<date>.db`` (atomically); keeps the newest
        ``keep`` backups there. None when the box has none yet (404)."""
        try:
            response = self._open("GET", "/api/backups/latest")
        except BoxRefused as e:
            if e.status == 404:
                return None
            raise
        with response:
            header = Message()
            header["Content-Disposition"] = response.headers.get("Content-Disposition", "")
            name = header.get_filename() or ""
            if not _BACKUP_NAME_RE.fullmatch(name):
                raise BoxError(f"box backup has an unexpected name: {name!r}")
            dest_dir = Path(dest_dir)
            dest_dir.mkdir(parents=True, exist_ok=True)
            target = dest_dir / name
            fd, tmp = tempfile.mkstemp(prefix=".store-", suffix=".tmp", dir=dest_dir)
            try:
                with os.fdopen(fd, "wb") as f:
                    while chunk := response.read(_CHUNK):
                        f.write(chunk)
                os.replace(tmp, target)
            except OSError as e:
                Path(tmp).unlink(missing_ok=True)
                raise BoxError(f"box backup download failed: {errtext(e)}") from None
            except BaseException:
                Path(tmp).unlink(missing_ok=True)
                raise
        for old in _backups(dest_dir)[:-keep] if keep > 0 else []:
            old.unlink(missing_ok=True)
        return target
