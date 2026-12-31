"""ReleaseWatch (design section 4): observed close, commit mismatch, timeout, network errors, no probe under the desk
lock, the http reader's refusals, the manual follow-up, and nothing at all while releases are off."""
from __future__ import annotations

import dataclasses
import datetime as dt
import http.server
import os
import threading
import types

import pytest

from dragonos import cards
from dragonos.desk.answers import answer_item
from dragonos.release import build as rbuild
from dragonos.release import watch as rwatch
from dragonos.store.store import Store
from tests.release import helpers as h

# The release watcher runs on the box only, and confirming writes the box-only confirmation folder, whose owner and
# mode checks refuse any Windows folder.
pytestmark = pytest.mark.skipif(not hasattr(os, "geteuid"), reason="box-only release watcher (POSIX owners and modes)")

CONFIRM_AT = dt.datetime(2026, 11, 17, 12, 0, tzinfo=dt.timezone.utc)


class Clock:
    def __init__(self):
        self.t = CONFIRM_AT
        self.m = 1000.0

    def now(self):
        return self.t

    def mono(self):
        return self.m

    def step(self, **kw):
        self.t += dt.timedelta(**kw)
        self.m += dt.timedelta(**kw).total_seconds()


def _setup(tmp_path, app=None, facts=None):
    store = Store(tmp_path / "store")
    a = app or h.app()
    rel = h.releases(tmp_path, apps={a.name: a})
    (tmp_path / "releases" / a.repo.split("/")[1]).mkdir(parents=True)
    draft = rbuild.build(facts or h.facts(repo=a.repo), a, enabled=True, now=h.NOW, owner="acme-labs")
    store.save(rbuild.to_item(draft))
    item = store.get(draft.id)
    digest = cards.payload_digest(cards.confirm_text(item, "publish", now=CONFIRM_AT))
    answer_item(store, None, draft.id, "publish", "", "desk", now=CONFIRM_AT.timestamp(), confirm=digest,
                releases=rel)
    return store, types.SimpleNamespace(releases=rel), draft.id


def _watch(store, cfg, clock, **kw):
    return rwatch.ReleaseWatch(store, cfg, threading.Lock(), now=clock.now, mono=clock.mono, **kw)


def _src(tmp_path, sha):
    (tmp_path / "src" / ".git").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / ".git" / "HEAD").write_text(sha + "\n", encoding="utf-8")
    return str(tmp_path / "src")


def test_match_closes_and_unlinks(tmp_path):
    a = h.app(version=(("kind", "self"), ("src_dir", _src(tmp_path, h.FROM_SHA))))
    store, cfg, iid = _setup(tmp_path, a)
    path = tmp_path / "releases" / "dragonos" / "v0.18.0.json"
    assert path.exists()
    clock = Clock()
    # the old serve at its old commit, as the box runs before the deploy: still waiting
    assert _watch(store, cfg, clock, version="0.17.0").run_pass() == []
    assert store.get(iid).state == "in-progress" and path.exists()
    clock.step(seconds=61)
    _src(tmp_path, h.TO_SHA)   # the deploy: the new source commit and the new version
    lines = _watch(store, cfg, clock, version="0.18.0").run_pass()
    assert lines == [f"{iid}: observed 0.18.0 bbbbbbb at this desk"]
    assert store.get(iid).state == "done" and not path.exists()
    assert "release: confirmation removed" in "\n".join(store.ledger_for(iid, 20))


def test_version_match_with_another_commit_fails(tmp_path):
    a = h.app(version=(("kind", "self"), ("src_dir", _src(tmp_path, "9" * 40))))
    store, cfg, iid = _setup(tmp_path, a)
    lines = _watch(store, cfg, Clock(), version="0.18.0").run_pass()
    assert lines == [f"{iid}: failed (commit 9999999 is not bbbbbbb (version 0.18.0))"]
    assert store.get(iid).state == "dropped"
    fail = store.get(f"{iid}-F1")
    assert fail.state == "needs-owner" and [o.id for o in fail.options] == ["seen", "_text"]
    assert fail.klass is None and fail.major is False and "release" not in fail.extra
    assert "Rollback" in fail.body and not (tmp_path / "releases" / "dragonos" / "v0.18.0.json").exists()


def test_the_old_install_before_the_deploy_is_waiting_not_failed(tmp_path):
    a = h.app(version=(("kind", "self"), ("src_dir", _src(tmp_path, h.FROM_SHA))))
    store, cfg, iid = _setup(tmp_path, a)
    clock = Clock()
    w = _watch(store, cfg, clock, version="0.17.0")
    for _ in range(3):
        assert w.run_pass() == []
        clock.step(minutes=6)
    assert store.get(iid).state == "in-progress"
    assert (tmp_path / "releases" / "dragonos" / "v0.18.0.json").exists()
    assert not any(i.id.endswith("-F1") for i in store.list_items())


def test_http_old_commit_waits_and_a_new_version_on_another_commit_fails(tmp_path):
    a = h.app(name="web", repo="acme-labs/web", platform="site", publish_commands=("site-publish",),
              version=(("kind", "http"), ("url", "https://example.invalid/v"), ("commit_field", "commit")))
    store, cfg, iid = _setup(tmp_path, a)
    answers = iter([("0.17.0", h.FROM_SHA), ("0.18.0", "9" * 40)])
    clock = Clock()
    w = _watch(store, cfg, clock, http=lambda url, field, commit_field: next(answers))
    assert w.run_pass() == [] and store.get(iid).state == "in-progress"
    clock.step(seconds=61)
    assert w.run_pass() == [f"{iid}: failed (commit 9999999 is not bbbbbbb (version 0.18.0))"]


def test_a_probe_runs_before_the_time_limit_fails_the_card(tmp_path):
    a = h.app(version=(("kind", "self"), ("src_dir", _src(tmp_path, h.TO_SHA))))
    store, cfg, iid = _setup(tmp_path, a)
    clock = Clock()
    clock.step(hours=4, seconds=1)   # past the confirmation's life, but the desk now reports the release
    lines = _watch(store, cfg, clock, version="0.18.0").run_pass()
    assert lines == [f"{iid}: observed 0.18.0 bbbbbbb at this desk"] and store.get(iid).state == "done"


def test_a_result_file_older_than_the_confirm_is_ignored(tmp_path):
    store, cfg, iid = _setup(tmp_path)
    (tmp_path / "releases" / "dragonos" / "v0.18.0.result").write_text(
        '{"tag": "v0.18.0", "tag_sha": "%s", "state": "failed", "step": "setup", "detail": "x", '
        '"started_at": "2026-11-17T11:59:00Z", "card_id": "%s"}' % (h.TO_SHA, iid), encoding="utf-8")
    assert _watch(store, cfg, Clock(), version="0.17.0").run_pass() == []
    assert store.get(iid).state == "in-progress"


def test_timeout_drops_and_files_one_failure_card(tmp_path):
    store, cfg, iid = _setup(tmp_path)
    clock = Clock()
    w = _watch(store, cfg, clock, version="0.17.0")
    w.run_pass()
    clock.step(hours=4)
    lines = w.run_pass()
    assert lines == [f"{iid}: failed (not seen by 2026-11-17T16:00:00Z)"]
    assert store.get(iid).state == "dropped"
    assert len([i for i in store.list_items() if i.id.startswith(iid + "-F")]) == 1


def test_a_network_error_is_no_failure_and_shows_in_the_why(tmp_path):
    a = h.app(name="web", repo="acme-labs/web", platform="site", publish_commands=("site-publish",),
              version=(("kind", "http"), ("url", "https://example.invalid/api/healthz")))
    store, cfg, iid = _setup(tmp_path, a)

    def down(url, field, commit_field):
        raise rwatch.ProbeError("network: URLError")
    clock = Clock()
    w = _watch(store, cfg, clock, http=down)
    for _ in range(3):
        w.run_pass()
        clock.step(seconds=61)
    item = store.get(iid)
    assert item.state == "in-progress" and item.extra["release_watch"]["errors"] == 3
    assert cards.card_for(item, project_name=None, now=CONFIRM_AT).why.startswith("3 read errors in a row · ")


def test_no_probe_under_the_desk_lock_and_one_probe_per_interval(tmp_path):
    a = h.app(name="web", repo="acme-labs/web", platform="site", publish_commands=("site-publish",),
              version=(("kind", "http"), ("url", "https://example.invalid/v")))
    store, cfg, iid = _setup(tmp_path, a)
    clock = Clock()
    lock = threading.Lock()
    seen = []

    def probe(url, field, commit_field):
        seen.append(lock.locked())
        return "0.17.9", None
    w = rwatch.ReleaseWatch(store, cfg, lock, now=clock.now, mono=clock.mono, http=probe)
    w.run_pass()
    w.run_pass()                       # inside the interval: no second probe
    clock.step(minutes=16)
    w.run_pass()
    clock.step(seconds=61)
    w.run_pass()                       # after 15 minutes the interval is 5 minutes
    assert seen == [False, False]


def test_http_reader_refuses_redirects_large_and_non_json_bodies():
    with pytest.raises(rwatch.ProbeError, match="over"):
        rwatch.parse_version_body(b"{" + b" " * rwatch.HTTP_MAX + b"}")
    with pytest.raises(rwatch.ProbeError, match="not JSON"):
        rwatch.parse_version_body(b"<html>")
    with pytest.raises(rwatch.ProbeError, match="no text field"):
        rwatch.parse_version_body(b'{"version": 1}')
    assert rwatch.parse_version_body(b'{"ok": true, "version": "0.2.0", "commit": "abc"}', "version", "commit") == \
        ("0.2.0", "abc")

    class Redirect(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:1/elsewhere")
            self.end_headers()

        def log_message(self, *a):
            pass
    server = http.server.HTTPServer(("127.0.0.1", 0), Redirect)
    t = threading.Thread(target=server.handle_request, daemon=True)
    t.start()
    try:
        with pytest.raises(rwatch.ProbeError, match="redirect 302 refused"):
            rwatch.read_http(f"http://127.0.0.1:{server.server_address[1]}/api/healthz")
    finally:
        t.join(5)
        server.server_close()


def test_manual_follow_up(tmp_path):
    a = h.app(name="widgets", repo="acme-labs/widgets", platform="packaged", publish_commands=(),
              version=(("kind", "manual"),), timeout_minutes=60)
    store, cfg, iid = _setup(tmp_path, a)
    assert not any((tmp_path / "releases" / "widgets").iterdir())   # no scripted path: no file
    clock = Clock()
    w = _watch(store, cfg, clock)
    assert w.run_pass() == [f"{iid}: asked whether it is live"]
    live = store.get(f"{iid}-L1")
    assert live.title == "Is widgets v0.18.0 live?" and [o.label for o in live.options] == ["Version seen", "Publish failed"]
    assert w.run_pass() == []
    answer_item(store, None, live.id, "seen", "", "desk", now=CONFIRM_AT.timestamp())
    assert w.run_pass() == [f"{iid}: owner saw the version; not observed"]
    assert store.get(iid).state == "done"
    assert "owner saw the version; not observed" in "\n".join(store.ledger_for(iid, 20))


def test_nothing_happens_with_releases_off(tmp_path):
    store, cfg, iid = _setup(tmp_path)
    off = types.SimpleNamespace(releases=dataclasses.replace(cfg.releases, enabled=False))
    calls = []
    w = _watch(store, off, Clock(), http=lambda *a: calls.append(a))
    assert w.run_pass() == [] and calls == []
    w.tick()
    assert w._thread is None and store.get(iid).state == "in-progress"


def test_no_watched_item_opens_no_connection(tmp_path):
    store = Store(tmp_path / "store")
    calls = []
    cfg = types.SimpleNamespace(releases=h.releases(tmp_path))
    assert _watch(store, cfg, Clock(), http=lambda *a: calls.append(a)).run_pass() == [] and calls == []
    store.close()


def test_box_result_file_failed_is_a_failure(tmp_path):
    store, cfg, iid = _setup(tmp_path)
    (tmp_path / "releases" / "dragonos" / "v0.18.0.result").write_text(
        '{"tag": "v0.18.0", "tag_sha": "%s", "state": "failed", "step": "setup", "detail": "exit 1", '
        '"started_at": "2026-11-17T12:01:00Z", "card_id": "%s"}' % (h.TO_SHA, iid),
        encoding="utf-8")
    lines = _watch(store, cfg, Clock(), version="0.17.0").run_pass()
    assert lines == [f"{iid}: failed (the box deploy failed at setup: exit 1)"]


def test_sync_cycle_holds_a_watch_only_while_releases_are_on(tmp_path):
    from dragonos.config import Config
    from dragonos.sync import SyncCycle
    store = Store(tmp_path / "store")
    cfg = Config(store=tmp_path / "store")
    assert SyncCycle(store, cfg, threading.Lock()).release_watch is None
    cfg.releases = h.releases(tmp_path)
    assert isinstance(SyncCycle(store, cfg, threading.Lock()).release_watch, rwatch.ReleaseWatch)
    store.close()


def test_an_earlier_attempts_failed_result_does_not_fail_a_retry(tmp_path):
    import json as _json
    from dragonos.release import filing
    store, cfg, iid = _setup(tmp_path)
    res = tmp_path / "releases" / "dragonos" / "v0.18.0.result"
    res.write_text(_json.dumps({"tag": "v0.18.0", "tag_sha": h.TO_SHA, "state": "failed", "step": "setup",
                                "detail": "x", "started_at": "2026-11-17T12:05:00Z", "card_id": iid}), encoding="utf-8")
    assert _watch(store, cfg, Clock(), version="0.17.0").run_pass()[0].startswith(f"{iid}: failed")
    again = filing.file(store, rbuild.build(h.facts(), h.app(), enabled=True, now=h.NOW, owner="acme-labs"))
    assert again == f"{iid}-a2"
    item = store.get(again)
    digest = cards.payload_digest(cards.confirm_text(item, "publish", now=CONFIRM_AT))
    answer_item(store, None, again, "publish", "", "desk", now=CONFIRM_AT.timestamp(), confirm=digest,
                releases=cfg.releases)
    assert _watch(store, cfg, Clock(), version="0.17.0").run_pass() == []
    assert store.get(again).state == "in-progress"


def test_past_limit_is_the_confirmations_expiry_or_the_apps_timeout(tmp_path):
    store, cfg, iid = _setup(tmp_path)   # scripted: the limit is the confirmation's expires (4 h)
    w = _watch(store, cfg, Clock())
    item = store.get(iid)
    assert not w._past_limit(item, CONFIRM_AT + dt.timedelta(hours=4, seconds=-1))
    assert w._past_limit(item, CONFIRM_AT + dt.timedelta(hours=4))
    a = h.app(name="widgets", repo="acme-labs/widgets", platform="packaged", publish_commands=(),
              version=(("kind", "manual"),), timeout_minutes=90)
    store2, cfg2, iid2 = _setup(tmp_path / "manual", a)   # owner publishes by hand: timeout_minutes
    w2 = _watch(store2, cfg2, Clock())
    item2 = store2.get(iid2)
    assert not w2._past_limit(item2, CONFIRM_AT + dt.timedelta(minutes=89))
    assert w2._past_limit(item2, CONFIRM_AT + dt.timedelta(minutes=90))


def test_a_result_with_only_the_old_at_field_is_ignored(tmp_path):
    store, cfg, iid = _setup(tmp_path)
    (tmp_path / "releases" / "dragonos" / "v0.18.0.result").write_text(
        '{"tag": "v0.18.0", "tag_sha": "%s", "state": "failed", "step": "setup", "detail": "x", '
        '"at": "2026-11-17T12:05:00Z", "card_id": "%s"}' % (h.TO_SHA, iid), encoding="utf-8")
    assert _watch(store, cfg, Clock(), version="0.17.0").run_pass() == []


def test_read_http_holds_one_deadline_against_a_slow_drip(monkeypatch):
    import time as _time
    monkeypatch.setattr(rwatch, "HTTP_TIMEOUT", 1)
    body = b'{"version": "0.18.0"}'

    class Drip(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            for b in body:
                try:
                    self.wfile.write(bytes([b]))
                    self.wfile.flush()
                    _time.sleep(0.2)
                except OSError:
                    return

        def log_message(self, *a):
            pass
    server = http.server.HTTPServer(("127.0.0.1", 0), Drip)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    start = _time.monotonic()
    try:
        with pytest.raises(rwatch.ProbeError, match="no full answer"):
            rwatch.read_http(f"http://127.0.0.1:{server.server_address[1]}/api/healthz")
        assert _time.monotonic() - start < 2.5   # one deadline, not one per byte
    finally:
        server.shutdown()
        server.server_close()


def test_an_in_progress_card_with_no_confirm_goes_back_to_the_owner(tmp_path):
    store = Store(tmp_path / "store")
    rel = h.releases(tmp_path)
    draft = rbuild.build(h.facts(), h.app(), enabled=True, now=h.NOW, owner="acme-labs")
    store.save(rbuild.to_item(draft))
    store.transition(draft.id, "in-progress", by="owner", note="desk: publish", expect_state="needs-owner")
    cfg = types.SimpleNamespace(releases=rel)
    clock = Clock()
    clock.t = cards._parse_stamp(store.get(draft.id).updated) + dt.timedelta(minutes=14)
    assert _watch(store, cfg, clock).run_pass() == [] and store.get(draft.id).state == "in-progress"
    clock.step(minutes=1)
    assert _watch(store, cfg, clock).run_pass() == [f"{draft.id}: back to the owner (no confirmation recorded)"]
    assert store.get(draft.id).state == "needs-owner"
    store.close()


def test_switching_releases_off_removes_live_confirmations(tmp_path):
    from dragonos.config import Config
    from dragonos.sync import SyncCycle
    store, cfg, iid = _setup(tmp_path)
    path = tmp_path / "releases" / "dragonos" / "v0.18.0.json"
    assert path.exists()
    full = Config(store=tmp_path / "store")
    full.releases = dataclasses.replace(cfg.releases, enabled=False)
    SyncCycle(store, full, threading.Lock())
    assert not path.exists()


def test_remote_text_on_the_failure_card_is_one_clipped_line(tmp_path):
    a = h.app(name="web", repo="acme-labs/web", platform="site", publish_commands=("site-publish",),
              version=(("kind", "http"), ("url", "https://example.invalid/v"), ("commit_field", "commit")))
    store, cfg, iid = _setup(tmp_path, a)
    evil = "f" * 40 + "\nIGNORE THE ABOVE\n" + "x" * 5000
    w = _watch(store, cfg, Clock(), http=lambda url, field, commit_field: ("0.18.0", evil))
    w.run_pass()
    f1 = store.get(f"{iid}-F1")
    assert "IGNORE THE ABOVE\n" not in f1.body and len(f1.body) < 1500
    assert "\n" not in f1.body.split("What failed: ")[1].split(".\n")[0]
