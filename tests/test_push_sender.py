"""Push sender (Plan 5b Task 6): decide, the burst window, quiet hours, delivery outcomes."""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timezone

import pytest

from dragonos import push
from dragonos.push import (PUSH_TAG, PUSH_TITLE, TITLE_CUT, Notice, PushSender, SendResult,
                           decide)
from dragonos.push_store import PushStore
from dragonos.store.events import Event
from dragonos.store.items import Item
from dragonos.store.store import Store

SUB1 = {"endpoint": "https://push.example.com/send/ENDPOINT-ONE", "keys": {"p256dh": "BK", "auth": "au"}}
SUB2 = {"endpoint": "https://push.example.com/send/ENDPOINT-TWO", "keys": {"p256dh": "BK", "auth": "au"}}
NOON = datetime(2026, 10, 31, 12, 0, tzinfo=timezone.utc)
NIGHT = datetime(2026, 10, 31, 23, 30, tzinfo=timezone.utc)


def _item(item_id: str, title: str = "", *, major: bool = False, state: str = "needs-owner") -> Item:
    return Item(id=item_id, kind="ask", state=state, title=title or f"title {item_id}", major=major)


class Deliver:
    """Records ``(endpoint, payload)`` and answers a scripted status (or raises)."""

    def __init__(self, status=201):
        self.status = status
        self.calls: list[tuple[str, str]] = []
        self.threads: list[str] = []

    def __call__(self, sub: dict, payload: str) -> int:
        self.calls.append((sub["endpoint"], payload))
        self.threads.append(threading.current_thread().name)
        if isinstance(self.status, BaseException):
            raise self.status
        return self.status


class Now:
    def __init__(self, t: datetime = NOON):
        self.t = t

    def __call__(self) -> datetime:
        return self.t


@pytest.fixture
def store(store_root):
    s = Store(store_root)
    yield s
    s.close()


@pytest.fixture
def subs(tmp_path):
    p = PushStore(tmp_path / "cfg" / "push.yml")
    p.add("phone1", SUB1)
    return p


def _wait(cond, timeout: float = 5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return cond()


def _ev(item_id: str, kind: str = "item") -> Event:
    return Event(1, "ts", kind, item_id, {"state": "needs-owner", "kind": "ask"})


# -- decide -------------------------------------------------------------

def test_new_item_pushes_with_count_and_first():
    n = decide([_item("B", "Ship the thing"), _item("A")], {"A"}, quiet=False)
    assert n is not None and n.count == 2 and n.item_id == "B"
    assert n.body == "2 need you · first: Ship the thing"
    assert json.loads(n.payload()) == {"title": PUSH_TITLE, "body": n.body, "tag": PUSH_TAG,
                                       "url": "/?mode=phone#item=B"}
    assert (PUSH_TITLE, PUSH_TAG) == ("DragonOS", "dragonos-needs-you")


def test_answer_alone_sends_nothing():
    assert decide([_item("A")], {"A", "B"}, quiet=False) is None


def test_answer_and_arrival_in_one_burst():
    n = decide([_item("C"), _item("A")], {"A", "B"}, quiet=False)
    assert n is not None and (n.count, n.item_id) == (2, "C")


def test_quiet_hours_only_major():
    assert decide([_item("N"), _item("A")], {"A"}, quiet=True) is None
    n = decide([_item("N"), _item("M", major=True), _item("A")], {"A"}, quiet=True)
    assert n is not None and (n.item_id, n.count) == ("M", 3)


def test_title_cut_at_60():
    title = "word " * 10 + "\n" + "x" * 50
    assert len(title) >= 100
    n = decide([_item("B", title)], set(), quiet=False)
    part = n.body.split("first: ", 1)[1]
    assert len(part) <= TITLE_CUT == 60 and "\n" not in part


def test_url_uses_public_url():
    needs = [_item("B")]
    assert decide(needs, set(), quiet=False,
                  public_url="https://box.example-tailnet.ts.net").url == \
        "https://box.example-tailnet.ts.net/?mode=phone#item=B"
    assert decide(needs, set(), quiet=False, public_url="").url == "/?mode=phone#item=B"


def _fyi(item_id: str, title: str = "") -> Item:
    from dragonos.store.items import Option
    return Item(id=item_id, kind="flag", state="needs-owner", title=title or f"notice {item_id}",
                options=[Option("ok", "OK", recommended=True)])


def test_notice_alone_sends_nothing():
    """v0.14.5: notices never push."""
    assert decide([_fyi("F"), _item("A")], {"A"}, quiet=False) is None
    assert decide([_fyi("F")], set(), quiet=False) is None


def test_count_is_decisions_only():
    n = decide([_item("B"), _fyi("F1"), _fyi("F2"), _item("A")], {"A"}, quiet=False)
    assert n.count == 2 and n.item_id == "B" and n.body.startswith("2 need you")


def test_major_flag_with_one_option_still_pushes_in_quiet_hours():
    major = _fyi("M")
    major.major = True
    n = decide([major], set(), quiet=True)
    assert n is not None and n.item_id == "M" and n.count == 1


def test_run_burst_notice_then_decision(store, subs):
    deliver = Deliver()
    sender = PushSender(store, subs, deliver=deliver, now=Now())
    store.save(_fyi("F"))
    assert sender.run_burst() is None and deliver.calls == []
    store.save(_item("D"))
    n = sender.run_burst()
    assert n is not None and n.item_id == "D" and n.count == 1
    assert sender.last_seen == {"D"}


# -- run_burst ----------------------------------------------------------

def test_last_seen_updates_even_when_quiet(store, subs):
    clock, deliver = Now(NIGHT), Deliver()
    sender = PushSender(store, subs, deliver=deliver, quiet_hours="22:00-07:00", now=clock)
    store.save(_item("Q"))
    assert sender.run_burst() is None
    clock.t = NOON
    assert sender.run_burst() is None
    assert deliver.calls == []


# -- the thread ---------------------------------------------------------

def test_start_seeds_last_seen_without_sending(store, subs):
    store.save(_item("A"))
    store.save(_item("B"))
    deliver = Deliver()
    sender = PushSender(store, subs, deliver=deliver, now=Now(), window=0.1)
    sender.start()
    try:
        assert _wait(lambda: sender.bursts == 0 and sender.seeded)
        sender.on_store_event(_ev("A"))
        assert _wait(lambda: sender.bursts == 1)
        assert deliver.calls == []
        store.save(_item("C"))
        sender.on_store_event(_ev("C"))
        assert _wait(lambda: sender.bursts == 2)
        assert len(deliver.calls) == 1
        assert json.loads(deliver.calls[0][1])["url"].endswith("#item=C")
    finally:
        sender.close()


def test_one_push_per_burst(store, subs):
    subs.add("phone2", SUB2)
    deliver = Deliver()
    sender = PushSender(store, subs, deliver=deliver, now=Now(), window=0.2)
    sender.start()
    try:
        assert _wait(lambda: sender.seeded)
        for i in ("X", "Y", "Z"):
            store.save(_item(i))
            sender.on_store_event(_ev(i))
        assert _wait(lambda: sender.bursts == 1)
        assert sorted(e for e, _ in deliver.calls) == sorted([SUB1["endpoint"], SUB2["endpoint"]])
        assert all(json.loads(p)["body"].startswith("3 need you") for _, p in deliver.calls)
    finally:
        sender.close()


def test_lane_events_ignored(store, subs):
    store.save(_item("A"))
    deliver = Deliver()
    sender = PushSender(store, subs, deliver=deliver, now=Now(), window=0.05)
    sender.on_store_event(_ev("lane-1", kind="lane"))
    assert sender._burst_at is None
    sender.start()
    try:
        assert _wait(lambda: sender.seeded)
        sender.on_store_event(_ev("lane-1", kind="lane"))
        time.sleep(0.2)
        assert sender.bursts == 0 and deliver.calls == []
    finally:
        sender.close()


def test_deliver_runs_off_the_event_thread(store, subs):
    deliver = Deliver()
    sender = PushSender(store, subs, deliver=deliver, now=Now(), window=0.05)
    sender.start()
    try:
        assert _wait(lambda: sender.seeded)
        store.save(_item("A"))
        sender.on_store_event(_ev("A"))
        assert _wait(lambda: sender.bursts == 1)
        assert deliver.threads == ["dragonos-push"]
    finally:
        sender.close()
    assert not sender._thread.is_alive()


# -- delivery outcomes --------------------------------------------------

def _notice() -> Notice:
    return Notice(1, "A", "1 need you · first: a", "/?mode=phone#item=A")


def test_410_removes_subscription(store, subs):
    sender = PushSender(store, subs, deliver=Deliver(410), now=Now())
    assert sender.send(_notice()) == SendResult(sent=0, removed=1, failed=0)
    assert subs.all() == []


def test_404_removes_subscription(store, subs):
    sender = PushSender(store, subs, deliver=Deliver(404), now=Now())
    assert sender.send(_notice()).removed == 1 and subs.all() == []


def test_500_keeps_and_logs_once_without_endpoint(store, subs, caplog):
    deliver = Deliver(500)
    sender = PushSender(store, subs, deliver=deliver, now=Now())
    with caplog.at_level(logging.WARNING, logger="dragonos.push"):
        store.save(_item("A"))
        assert sender.run_burst() is not None
        store.save(_item("B"))
        assert sender.run_burst() is not None
    assert len(deliver.calls) == 2
    assert subs.all() == [("phone1", SUB1)]
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert warnings == ["push: delivery to phone1 failed (500)"]
    assert "ENDPOINT-ONE" not in caplog.text
    deliver.status = 201
    assert sender.send(_notice()) == SendResult(sent=1, removed=0, failed=0)
    # the success cleared the key: a new failure logs again
    deliver.status = 503
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="dragonos.push"):
        assert sender.send(_notice()).failed == 1
    assert [r.getMessage() for r in caplog.records] == ["push: delivery to phone1 failed (503)"]


def test_exception_logs_class_not_text(store, subs, caplog):
    deliver = Deliver(ConnectionError("https://fcm.googleapis.com/fcm/send/SECRET"))
    sender = PushSender(store, subs, deliver=deliver, now=Now())
    with caplog.at_level(logging.WARNING, logger="dragonos.push"):
        assert sender.send(_notice()) == SendResult(sent=0, removed=0, failed=1)
    assert "push: delivery to phone1 failed (ConnectionError)" in caplog.text
    assert "SECRET" not in caplog.text
    assert subs.all() == [("phone1", SUB1)]


def test_send_to_explicit_targets(store, subs):
    subs.add("phone2", SUB2)
    deliver = Deliver()
    sender = PushSender(store, subs, deliver=deliver, now=Now())
    got = sender.send(_notice(), targets=[("phone2", s) for s in subs.for_device("phone2")])
    assert got == SendResult(sent=1) and [e for e, _ in deliver.calls] == [SUB2["endpoint"]]


def test_webpush_deliver_maps_exception_status(monkeypatch):
    import sys
    import types

    class WebPushException(Exception):
        def __init__(self, msg, response=None):
            super().__init__(msg)
            self.response = response

    seen = {}

    def webpush(**kw):
        seen.update(kw)
        if kw["data"] == "gone":
            raise WebPushException("x", response=types.SimpleNamespace(status_code=410))
        if kw["data"] == "boom":
            raise WebPushException("x")
        return types.SimpleNamespace(status_code=201)

    fake = types.ModuleType("pywebpush")
    fake.webpush, fake.WebPushException = webpush, WebPushException
    monkeypatch.setitem(sys.modules, "pywebpush", fake)
    keys = push.VapidKeys(public="pub", private="priv")
    deliver = push.webpush_deliver(keys, "mailto:me@example.com", timeout=3.0)
    assert deliver(SUB1, "{}") == 201
    assert seen == {"subscription_info": SUB1, "data": "{}", "vapid_private_key": "priv",
                    "vapid_claims": {"sub": "mailto:me@example.com"}, "ttl": push.PUSH_TTL,
                    "timeout": 3.0}
    assert deliver(SUB1, "gone") == 410
    with pytest.raises(WebPushException):
        deliver(SUB1, "boom")
