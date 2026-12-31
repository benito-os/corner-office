"""``ReleaseWatch`` (design section 4): closes a confirmed release card when the app reports the new version. A member
of serve's ``SyncCycle``, present only while ``releases.enabled``. It acts only on items of source ``release`` in
``in-progress`` with an ``extra.release.confirm`` block (state alone is never the signal); with none it does nothing
and opens no connection. No model runs here.

Version readers (by the block's ``version.kind``; addresses come from config only, never from a card or a repo):

- ``self``: the running serve's ``dragonos.__version__`` and the commit in ``<src_dir>/.git/HEAD`` when that is a plain
  40-hex line (no subprocess).
- ``http``: ``GET <url>``, https (http only to loopback or tailnet hosts, checked by config), 10 s, 64 KiB, no
  redirects, no credentials; a JSON object with ``field`` (default ``version``) and optional ``commit_field``.
- ``manual``: nothing is read. After Publish a second card asks "Is <app> <tag> live?" (Version seen, Publish failed);
  Version seen closes both, noted as seen by the owner, not observed (design O4: an exception to spec 8.3).

Match: ``done`` by dragonos, ``observed <version> <sha7> at <address>``, the confirmation removed. Failure (the box
wrapper's result file says failed, a commit that differs, or the time ran out): ``dropped`` with the reason, the
confirmation removed, one failure card ``<id>-F1`` filed. A network error is never a failure; the count of errors in
a row shows in the card's why. Cadence (N2): every ``poll_seconds`` for 15 minutes after the confirm, then every 5
minutes; one probe pass in flight; the network half runs outside the desk lock. All card wording is proposed (O7)."""
from __future__ import annotations

import datetime as _dt
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable

from dragonos.release import confirm as _confirm
from dragonos.release import model as _model
from dragonos.store.items import Item, Option

log = logging.getLogger("dragonos.release")

FAST_MINUTES = 15
UNCONFIRMED_MINUTES = 15   # proposed
SLOW_SECONDS = 300
HTTP_TIMEOUT = 10
HTTP_MAX = 64 * 1024
WATCH_KEY = "release_watch"      # extra: {errors, last, at}: what the last probe read
SEEN, FAILED = "seen", "failed"
LIVE_OPTIONS = (Option(SEEN, "Version seen", True), Option(FAILED, "Publish failed"))
FAIL_OPTIONS = (Option("seen", "Seen", True), Option("_text", "Reply"))
_HEX40 = re.compile(r"[0-9a-f]{40}")


class ProbeError(Exception):
    """The address could not be read (a network error, a redirect, a large or non-JSON body): never a failure."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):   # noqa: D401 - urllib's hook
        raise ProbeError(f"redirect {code} refused")


def read_http(url: str, field: str = "version", commit_field: str | None = None) -> tuple[str, str | None]:
    """(version, commit or None) from a JSON version address. Raises ``ProbeError``."""
    opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(url, method="GET", headers={"Accept": "application/json", "User-Agent": "dragonos"})
    deadline = time.monotonic() + HTTP_TIMEOUT   # one deadline for the whole read, not per socket operation
    try:
        with opener.open(req, timeout=HTTP_TIMEOUT) as resp:
            raw = b""
            while len(raw) <= HTTP_MAX:
                if time.monotonic() > deadline:
                    raise ProbeError(f"no full answer in {HTTP_TIMEOUT} s")
                chunk = resp.read1(min(8192, HTTP_MAX + 1 - len(raw)))   # what has arrived: the deadline holds
                if not chunk:
                    break
                raw += chunk
    except ProbeError:
        raise
    except urllib.error.HTTPError as e:
        raise ProbeError(f"HTTP {e.code}") from None
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise ProbeError(f"network: {type(e).__name__}") from None
    return parse_version_body(raw, field, commit_field)


def parse_version_body(raw: bytes, field: str = "version", commit_field: str | None = None) -> tuple[str, str | None]:
    if len(raw) > HTTP_MAX:
        raise ProbeError(f"body over {HTTP_MAX} bytes")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ProbeError("body is not JSON") from None
    if not isinstance(data, dict) or not isinstance(data.get(field), str):
        raise ProbeError(f"no text field {field}")
    commit = data.get(commit_field) if commit_field else None
    return data[field], commit if isinstance(commit, str) else None


def clip_remote(text: object, n: int = 80) -> str:
    """Text an app reported (its version or commit): one line, control and bidi characters gone, clipped."""
    from dragonos.release.evidence import clean
    return clean(text, n)


def read_self(src_dir: str | None, version: str) -> tuple[str, str | None]:
    """(this serve's version, the source commit when ``<src_dir>/.git/HEAD`` is a plain 40-hex line)."""
    commit = None
    if src_dir:
        try:
            head = (Path(src_dir) / ".git" / "HEAD").read_text(encoding="utf-8").strip()
        except OSError:
            head = ""
        commit = head if _HEX40.fullmatch(head) else None
    return version, commit


def remove_when_off(cfg) -> list[str]:
    """Releases switched off: every confirmation file in a configured repo folder is removed (a confirmation never
    outlives the switch). Called once when serve starts with ``releases.enabled`` false. The removed paths."""
    rel = cfg.releases
    if rel.enabled or not rel.apps:
        return []
    names = {app.repo.split("/")[-1] for app in rel.apps.values()}
    removed = _confirm.sweep(rel.confirm_dir, names, set(), _dt.datetime.now(_dt.timezone.utc))
    for path in removed:
        log.info("releases are off: removed %s", path)
    return removed


def _parse(text: object) -> _dt.datetime | None:
    return _confirm.parse_stamp(text)


class ReleaseWatch:
    def __init__(self, store, cfg, desk_lock: threading.Lock, *, version: str | None = None,
                 now: Callable[[], _dt.datetime] = lambda: _dt.datetime.now(_dt.timezone.utc),
                 mono: Callable[[], float] = time.monotonic, http: Callable = read_http):
        from dragonos import __version__
        self.store, self.cfg, self.lock = store, cfg, desk_lock
        self.version = version or __version__
        self.now, self.mono, self.http = now, mono, http
        self._last: dict[str, float] = {}
        self._thread: threading.Thread | None = None

    @property
    def releases(self):
        return self.cfg.releases

    # -- serve's hook ----------------------------------------------------------------------------------------------
    def tick(self) -> None:
        """Start one pass on its own thread unless one is in flight. Never raises."""
        if not self.releases.enabled or (self._thread is not None and self._thread.is_alive()):
            return
        self._thread = threading.Thread(target=self._safe_pass, name="dragonos-release-watch", daemon=True)
        self._thread.start()

    def _safe_pass(self) -> None:
        try:
            self.run_pass()
        except Exception as e:  # noqa: BLE001 - the watch never stops serve
            log.warning("release watch: pass failed: %s", e)

    # -- one pass --------------------------------------------------------------------------------------------------
    def _watched(self) -> list[Item]:
        return [i for i in self.store.list_items(state="in-progress")
                if _model.is_release(i) and isinstance(i.extra["release"].get("confirm"), dict)]

    def run_pass(self) -> list[str]:
        """One pass: the store half under the desk lock, the probes outside it. Lines saying what happened."""
        if not self.releases.enabled:
            return []
        now = self.now()
        lines: list[str] = []
        with self.lock:
            due = []
            for it in self._watched():
                outcome = self._decide(it, now)
                if outcome is not None:
                    self._apply(it, outcome, now, lines)
                elif self._is_due(it, now) or self._past_limit(it, now):
                    due.append(it)   # past the limit: one last probe before the card fails
            self._release_unconfirmed(now, lines)
            self._sweep(self._watched(), now, lines)   # after the closes above, which ledger their own removals
        if not due:
            return lines
        results = {it.id: self._probe(it) for it in due}   # the network: never under the desk lock
        with self.lock:
            for it in due:
                try:
                    fresh = self.store.get(it.id)
                except KeyError:
                    continue
                if fresh.state != "in-progress" or not _model.is_release(fresh):
                    continue
                outcome = self._judge(fresh, results[it.id])
                if outcome[0] in ("error", "waiting") and self._past_limit(fresh, now):
                    seen = outcome[1] if outcome[0] == "waiting" else None
                    outcome = ("fail", f"not seen by {_confirm.stamp(self._limit(fresh, now))}", seen)
                self._apply(fresh, outcome, now, lines)
        return lines

    def _release_unconfirmed(self, now: _dt.datetime, lines: list[str]) -> None:
        """A release card in progress with no confirm recorded (serve stopped between the two writes) never blocks
        its repo: after ``UNCONFIRMED_MINUTES`` it goes back to the owner, who answers it again."""
        for it in self.store.list_items(state="in-progress"):
            if not _model.is_release(it) or isinstance(it.extra["release"].get("confirm"), dict):
                continue
            since = _parse(it.updated)
            if since is not None and now - since < _dt.timedelta(minutes=UNCONFIRMED_MINUTES):
                continue
            self.store.transition(it.id, "needs-owner", by="dragonos",
                                  note="release: in progress with no confirmation recorded; back to the owner")
            lines.append(f"{it.id}: back to the owner (no confirmation recorded)")

    def _app(self, it: Item):
        return self.releases.apps.get(it.extra["release"].get("app"))

    def _is_due(self, it: Item, now: _dt.datetime) -> bool:
        block = it.extra["release"]
        if block.get("version", {}).get("kind") == "manual":
            return False
        at = _parse(block["confirm"].get("at")) or now
        interval = self.releases.poll_seconds if now - at < _dt.timedelta(minutes=FAST_MINUTES) else SLOW_SECONDS
        last = self._last.get(it.id)
        return last is None or self.mono() - last >= interval

    def _limit(self, it: Item, now: _dt.datetime) -> _dt.datetime:
        """When the release must be seen: the confirmation's expiry for a scripted app (nothing can publish after
        it), else the confirm time plus the app's ``timeout_minutes`` (N3)."""
        block, app = it.extra["release"], self._app(it)
        confirm = block["confirm"]
        at = _parse(confirm.get("at")) or now
        if block.get("allow"):
            return _parse(confirm.get("expires")) or at
        return at + _dt.timedelta(minutes=app.timeout_minutes if app else 1440)

    def _past_limit(self, it: Item, now: _dt.datetime) -> bool:
        return now >= self._limit(it, now)

    def _decide(self, it: Item, now: _dt.datetime) -> tuple | None:
        """An outcome that needs no probe: the box result file, the manual follow-up and its time limit. The time
        limit of a probed app is checked after its probe (``run_pass``), so a late match still closes."""
        block = it.extra["release"]
        result = self._result_file(block, it)
        if isinstance(result, dict) and result.get("state") == "failed":
            return ("fail", f"the box deploy failed at {result.get('step')}: {result.get('detail')}", None)
        if block.get("version", {}).get("kind") == "manual":
            follow = self._followup(it, "live")
            if follow is None:
                return ("ask-live", None, None)
            if follow.state == "done" and (follow.answer or {}).get("option_id") == SEEN:
                return ("seen", None, None)
            if follow.state == "done" and (follow.answer or {}).get("option_id") == FAILED:
                return ("owner-failed", "you answered Publish failed", None)
            if self._past_limit(it, now):
                return ("fail", f"not seen by {_confirm.stamp(self._limit(it, now))}", None)
        return None

    def _probe(self, it: Item) -> tuple:
        self._last[it.id] = self.mono()
        block, app = it.extra["release"], self._app(it)
        spec = app.version_spec() if app else {}
        try:
            if block["version"]["kind"] == "self":
                return ("read",) + read_self(spec.get("src_dir"), self.version)
            url = spec.get("url")
            if not url:
                raise ProbeError("no url in config")
            return ("read",) + tuple(self.http(url, spec.get("field") or "version", spec.get("commit_field")))
        except ProbeError as e:
            return ("error", str(e))
        except Exception as e:  # noqa: BLE001 - an odd reader error is still no failure
            return ("error", type(e).__name__)

    def _judge(self, it: Item, result: tuple) -> tuple:
        block = it.extra["release"]
        if result[0] == "error":
            return ("error", result[1], None)
        _, seen, commit = result
        seen = clip_remote(seen)
        commit = commit if isinstance(commit, str) and _HEX40.fullmatch(commit) else (clip_remote(commit) or None)
        if seen != block["version"]["expect"]:
            return ("waiting", seen, commit)   # the old release still runs (its old commit included): keep waiting
        if commit and commit != block["tag_sha"]:
            return ("fail", f"commit {commit[:7]} is not {block['tag_sha'][:7]} (version {seen})", seen)
        return ("match", seen, commit)

    # -- outcomes ----------------------------------------------------------------------------------------------------
    def _address(self, it: Item) -> str:
        app = self._app(it)
        return _model.address_of(app.version_spec() if app else {}, it.extra["release"].get("app", ""))

    def _apply(self, it: Item, outcome: tuple, now: _dt.datetime, lines: list[str]) -> None:
        kind = outcome[0]
        block = it.extra["release"]
        if kind == "match":
            commit = outcome[2]
            note = f"observed {outcome[1]} {commit[:7] if commit else '(no commit)'} at {self._address(it)}"
            self.store.transition(it.id, "done", by="dragonos", note=note)
            self._remove_file(it)
            lines.append(f"{it.id}: {note}")
        elif kind == "seen":
            self.store.transition(it.id, "done", by="dragonos", note="owner saw the version; not observed")
            self._remove_file(it)
            lines.append(f"{it.id}: owner saw the version; not observed")
        elif kind == "ask-live":
            self._file_live(it)
            lines.append(f"{it.id}: asked whether it is live")
        elif kind == "owner-failed":
            self.store.transition(it.id, "dropped", by="dragonos", note=f"publish failed: {outcome[1]}")
            self._remove_file(it)
            lines.append(f"{it.id}: dropped ({outcome[1]})")
        elif kind == "fail":
            self._fail(it, outcome[1], outcome[2])
            lines.append(f"{it.id}: failed ({outcome[1]})")
        else:   # error or waiting: the card stays; the why shows errors in a row
            watch = dict(it.extra.get(WATCH_KEY) or {})
            errors = int(watch.get("errors") or 0) + 1 if kind == "error" else 0
            update = {"errors": errors, "last": str(outcome[1])[:120], "at": _confirm.stamp(now)}
            if update != {k: watch.get(k) for k in update}:
                self.store.set_extra(it.id, {WATCH_KEY: update}, by="dragonos",
                                     note=f"release watch: {'error' if kind == 'error' else 'read'} {update['last']}")

    def _remove_file(self, it: Item) -> None:
        path = it.extra["release"].get("confirm", {}).get("file")
        if path and _confirm.unlink(path, self.releases.confirm_dir):
            self.store.ledger(it.id, by="dragonos", note=f"release: confirmation removed {path}")

    def _followup(self, it: Item, kind: str) -> Item | None:
        suffix = "L1" if kind == "live" else "F1"
        try:
            return self.store.get(f"{it.id}-{suffix}")
        except KeyError:
            return None

    def _file_live(self, it: Item) -> None:
        block = it.extra["release"]
        self.store.save(Item(id=f"{it.id}-L1", kind="ask", state="needs-owner",
                             title=f"Is {block['app']} {block['tag']} live?", project=it.project,
                             source=_model.SOURCE, options=list(LIVE_OPTIONS),
                             body=(f"You confirmed Publish of {block['repo']} {block['tag']} at {block['tag_sha'][:7]}. "
                                   f"{block['app']} has no version address, so DragonOS cannot see it. Answer when "
                                   "you have seen the new version, or that the publish failed."),
                             extra={_model.FOLLOWUP_KEY: {"of": it.id, "kind": "live",
                                                          "why": "no version address: you tell DragonOS"}}))

    def _fail(self, it: Item, reason: str, last: str | None) -> None:
        block = it.extra["release"]
        self.store.transition(it.id, "dropped", by="dragonos", note=f"release failed: {reason}")
        self._remove_file(it)
        live = self._followup(it, "live")
        if live is not None and live.state == "needs-owner":
            self.store.transition(live.id, "dropped", by="dragonos", note=f"release failed: {reason}")
        if self._followup(it, "fail") is not None:
            return   # one failure card per release
        watch = it.extra.get(WATCH_KEY) or {}
        seen = clip_remote(last or watch.get("last") or "nothing")
        self.store.save(Item(id=f"{it.id}-F1", kind="ask", state="needs-owner",
                             title=f"{block['app']} {block['tag']} did not go live", project=it.project,
                             source=_model.SOURCE, options=list(FAIL_OPTIONS),
                             body=(f"What failed: {reason}.\nLast value read: {seen}.\n\nRollback:\n"
                                   f"{block.get('rollback') or ''}"),
                             extra={_model.FOLLOWUP_KEY: {"of": it.id, "kind": "failed",
                                                          "why": f"release failed: {reason}"[:140]}}))

    def _result_file(self, block: dict, it: Item | None = None) -> dict | None:
        """The box wrapper's ``<tag>.result`` beside the confirmation (no .json suffix), when it is readable and
        written for this card (``card_id``) no earlier than its confirm: an earlier attempt's result is ignored."""
        name = block.get("repo", "").split("/")[-1]
        if not _model.safe_name(name) or not _model.TAG_RE.fullmatch(block.get("tag", "")):
            return None
        path = Path(self.releases.confirm_dir) / name / f"{block['tag']}.result"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or data.get("tag_sha") != block.get("tag_sha"):
            return None
        if it is not None and data.get("card_id") != it.id:
            return None   # the result of another card for the same tag (an earlier attempt)
        written, confirmed = _parse(data.get("started_at")), _parse((block.get("confirm") or {}).get("at"))
        if written is None or confirmed is None or written < confirmed:
            return None
        return data

    def _sweep(self, items: list[Item], now: _dt.datetime, lines: list[str]) -> None:
        keep = {str(i.extra["release"]["confirm"].get("file")) for i in items}
        names = {app.repo.split("/")[-1] for app in self.releases.apps.values()}
        for path in _confirm.sweep(self.releases.confirm_dir, names, keep, now, expire_kept=False):
            lines.append(f"swept {path}")
            log.info("release watch: removed %s", path)
