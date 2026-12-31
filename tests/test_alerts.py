"""v0.15.0 actionable alerts: dragonos.alerts, the notices rule, the answers (Investigate, Ignore, Hand, Apply), the
waker's cards and serve's upgrade of older alerts."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from dragonos import alerts
from dragonos.config import Config, InvestigateConfig
from dragonos.desk import alert_answers
from dragonos.desk.answers import AnswerError, answer_item
from dragonos.lanes.errors import LaneBudget
from dragonos.notices import is_notice
from dragonos.store.items import Item, Option
from dragonos.store.store import Store
from dragonos.waker import cards

SEEN = [Option("seen", "Seen", recommended=True)]


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "store")
    yield s
    s.close()


def _alert(store: Store, iid="RTN-1", **kw) -> Item:
    base = dict(id=iid, kind="flag", state="needs-owner", title="Tidepool health: queue_full failing",
                body="Check failing.", source="box-routine", options=list(SEEN),
                extra={"routine": "tidepool-check", "routine_key": "tidepool-check:health.queue_full"})
    base.update(kw)
    it = Item(**base)
    store.save(it)
    return store.get(iid)


class FakeRunner:
    def __init__(self, cfg=None, fail: Exception | None = None):
        self.cfg = cfg
        self.started: list[str] = []
        self.fail = fail

    def start(self, item_id):
        if self.fail:
            raise self.fail
        self.started.append(item_id)

    def live_ids(self):
        return []

    def remote_role(self, item_id):
        return None

    def notify_owner_action(self, note):
        pass


def _cfg(tmp_path, enabled=True) -> Config:
    cfg = Config(store=tmp_path / "store")
    cfg.investigate = InvestigateConfig(enabled=enabled, state_dir=tmp_path / "inv")
    return cfg


# -- the module ---------------------------------------------------------------------------------------------------

def test_is_alert():
    def f(**kw):
        return Item(**{"id": "X-1", "kind": "flag", "state": "needs-owner", "title": "t", **kw})
    assert alerts.is_alert(f(source="box-routine"))
    assert alerts.is_alert(f(source="dragon-waker", options=list(SEEN)))
    assert not alerts.is_alert(f(source="dragon-waker", options=[Option("merge", "Merge"), Option("later", "L")]))
    assert alerts.is_alert(f(source="orchestrator", extra={"alert": True}))
    assert not alerts.is_alert(f(source="box-routine", extra={"alert": False}))
    assert not alerts.is_alert(f(source="box-routine", kind="ask"))
    assert not alerts.is_alert(f(source="brief"))
    assert not alerts.is_alert(f(source="laptop", extra={"alert": True}))


def test_actionable_options():
    opts = alerts.actionable(SEEN)
    assert [(o.id, o.recommended) for o in opts] == [("investigate", True), ("ignore", False)]
    assert opts[1].label == "Ignore 24 h"
    opts = alerts.actionable([Option("retry", "Retry", True), Option("ok", "OK")])
    assert [o.id for o in opts] == ["investigate", "ignore", "retry"] and not opts[2].recommended
    assert alerts.actionable(alerts.actionable(SEEN)) == alerts.actionable(SEEN)


def test_alert_key():
    it = Item(id="RTN-1", kind="flag", state="needs-owner", title="x", source="box-routine",
              extra={"routine_key": "r:failed"})
    assert alerts.alert_key(it) == "box-routine:r:failed"
    it = Item(id="Z-1", kind="flag", state="needs-owner", title="x", source="orchestrator", extra={"alert": True})
    assert alerts.alert_key(it).startswith("orchestrator:t:")


def test_upgrade_live_touches_only_alerts(store):
    a = _alert(store)
    _alert(store, "BR-1", source="brief")
    _alert(store, "Q-1", kind="ask")
    before = a.updated
    assert alerts.upgrade_live(store) == ["RTN-1"]
    a = store.get("RTN-1")
    assert [o.id for o in a.options] == ["investigate", "ignore"] and a.updated == before
    assert alerts.upgrade_live(store) == []


def test_notices_keep_alerts_with_their_pair(store):
    a = _alert(store, options=alerts.actionable(SEEN))
    assert is_notice(a)
    assert not is_notice(_alert(store, "RTN-2", options=alerts.actionable(SEEN), major=True))
    found = _alert(store, "RTN-3", options=[Option("hand-laptop", "Hand", True), Option("ignore", "Ignore")])
    assert not is_notice(found)   # a finding is a decision


# -- answers ------------------------------------------------------------------------------------------------------

def test_ignore_closes_and_mutes(store):
    a = _alert(store, options=alerts.actionable(SEEN))
    reply = answer_item(store, None, a.id, "ignore", "", "phone", expect_updated=a.updated)
    assert reply["state"] == "done"
    key = "box-routine:tidepool-check:health.queue_full"
    until = alerts.muted_until(store, key)
    assert until is not None and timedelta(hours=23) < until - datetime.now(timezone.utc) <= timedelta(hours=24)
    assert not alerts.is_muted(store, key, datetime.now(timezone.utc) + timedelta(hours=25))
    assert not alerts.is_muted(store, "box-routine:other:key")


def test_investigate_queues_and_touches_the_flag(store, tmp_path):
    a = _alert(store, options=alerts.actionable(SEEN))
    cfg = _cfg(tmp_path)
    reply = answer_item(store, FakeRunner(cfg), a.id, "investigate", "", "phone", expect_updated=a.updated)
    assert reply["investigating"] is True and reply["state"] == "in-progress"
    it = store.get(a.id)
    inv = it.extra["investigation"]
    assert inv["state"] == "queued" and inv["alert_body"] == "Check failing." and inv["attempt"] == 1
    assert it.options == [] and it.body.startswith("Investigating…")
    assert (tmp_path / "inv" / alert_answers.FLAG_NAME).exists()


def test_investigate_refused_when_off(store, tmp_path):
    a = _alert(store, options=alerts.actionable(SEEN))
    with pytest.raises(AnswerError) as e:
        answer_item(store, FakeRunner(_cfg(tmp_path, enabled=False)), a.id, "investigate", "", "phone")
    assert e.value.status == 409 and "off" in e.value.body["error"]
    assert store.get(a.id).state == "needs-owner"


def test_card_only_alert_still_needs_its_confirm(store, tmp_path):
    a = _alert(store, options=alerts.actionable(SEEN), major=True)
    with pytest.raises(AnswerError) as e:
        answer_item(store, FakeRunner(_cfg(tmp_path)), a.id, "investigate", "", "phone")
    assert e.value.body["error"] == "confirm"


def test_producer_keeps_an_investigated_card(store):
    it = cards.upsert(store, "cap:2026-11-14", title="Dragon waker hit its wake cap", body="b1")
    assert [o.id for o in it.options] == ["investigate", "ignore"]
    it.extra["investigation"] = {"state": "running"}
    store.save(it)
    again = cards.upsert(store, "cap:2026-11-14", title="Dragon waker hit its wake cap", body="b2")
    assert again.id == it.id and store.get(it.id).body == "b1"
    assert store.get(it.id).extra["alert_update"]["body"] == "b2"


def test_waker_card_mute(store):
    it = cards.upsert(store, "unreadable", title="Dragon waker: triage run failed", body="x")
    answer_item(store, None, it.id, "ignore", "", "phone")
    again = cards.upsert(store, "unreadable", title="Dragon waker: triage run failed", body="y")
    assert again.id == it.id and again.state == "done"   # muted: the ignored card stands for it
    assert len([i for i in store.list_items() if i.source == "dragon-waker"]) == 1


def _with_finding(store, fix="Send Content-Type: application/json in the scheduler POST", project="dragonos"):
    from dragonos.store.projects import Project
    store.save_project(Project(slug="dragonos", name="DragonOS", path="/tmp/x"))
    finding = {"what_broke": "Scheduled tasks stopped", "impact": "No billing checks", "likely_cause": "HTTP 415",
               "evidence": ["22:00 all HTTP 415"], "fix": fix, "confidence": "high"}
    return _alert(store, project=project, options=[Option("apply-fix", "Apply fix: x", True),
                                                   Option("hand-laptop", "Hand to laptop session"),
                                                   alerts.ignore_option()],
                  extra={"routine_key": "r:k", "investigation": {"state": "done", "finding": finding,
                                                                   "alert_title": "Health failing"}})


def test_hand_to_laptop_starts_a_pinned_task(store, tmp_path):
    a = _with_finding(store)
    runner = FakeRunner(_cfg(tmp_path))
    reply = answer_item(store, runner, a.id, "hand-laptop", "", "phone", expect_updated=a.updated)
    task = store.get(reply["handed_to"])
    assert runner.started == [task.id] and task.id.startswith("INV-")
    assert task.extra["host_pin"] == "laptop" and task.project == "dragonos" and task.kind == "task"
    assert "HTTP 415" in task.body and "Do not deploy" in task.body
    assert store.get(a.id).state == "done" and store.get(a.id).extra["handed_to"] == task.id


def test_apply_fix_names_the_fix(store, tmp_path):
    a = _with_finding(store)
    reply = answer_item(store, FakeRunner(_cfg(tmp_path)), a.id, "apply-fix", "", "phone")
    task = store.get(reply["handed_to"])
    assert task.title.startswith("Apply fix for RTN-1") and "Content-Type" in task.body


def test_hand_failure_keeps_the_alert(store, tmp_path):
    a = _with_finding(store)
    with pytest.raises(AnswerError) as e:
        answer_item(store, FakeRunner(_cfg(tmp_path), fail=LaneBudget("over budget")), a.id, "hand-laptop", "",
                    "phone")
    assert e.value.status == 429
    assert store.get(a.id).state == "needs-owner"
    assert [i.state for i in store.list_items() if i.id.startswith("INV-")] == ["dropped"]


def test_hand_needs_a_finding_and_a_project(store, tmp_path):
    a = _alert(store, options=alerts.actionable(SEEN))
    with pytest.raises(AnswerError):
        answer_item(store, FakeRunner(_cfg(tmp_path)), a.id, "hand-laptop", "", "phone")
    b = _with_finding(store, project=None)
    with pytest.raises(AnswerError) as e:
        answer_item(store, FakeRunner(_cfg(tmp_path)), b.id, "hand-laptop", "", "phone")
    assert "project" in e.value.body["error"]


def test_non_alert_answers_unchanged(store):
    it = Item(id="Q-1", kind="ask", state="needs-owner", title="q", options=[Option("investigate", "Investigate")])
    store.save(it)
    reply = answer_item(store, None, "Q-1", "investigate", "", "phone")
    assert reply["state"] == "done"


# -- review 0.15.0 fixes ------------------------------------------------------------------------------------------

def test_alert_action_must_be_on_the_card(store, tmp_path):
    a = _alert(store, options=[alerts.ignore_option(True)])
    with pytest.raises(AnswerError) as e:
        answer_item(store, FakeRunner(_cfg(tmp_path)), a.id, "investigate", "", "phone")
    assert "not on this card" in e.value.body["error"]


def test_bulk_seen_closes_an_alert_without_a_mute(store):
    a = _alert(store, options=alerts.actionable(SEEN))
    assert answer_item(store, None, a.id, "seen", "", "phone")["state"] == "done"
    assert not alerts.is_muted(store, alerts.alert_key(a))


def test_hand_claims_the_alert_before_the_lane(store, tmp_path):
    a = _with_finding(store)
    with pytest.raises(AnswerError) as e:
        answer_item(store, FakeRunner(_cfg(tmp_path)), a.id, "hand-laptop", "", "phone", expect_updated="stale")
    assert e.value.body["error"] == "stale"
    assert not [i for i in store.list_items() if i.id.startswith("INV-")]   # no lane, no task


def test_minor_mute_does_not_hide_a_major_filing(store):
    a = _alert(store, options=alerts.actionable(SEEN))
    answer_item(store, None, a.id, "ignore", "", "phone")
    key = alerts.alert_key(a)
    assert alerts.is_muted(store, key) and not alerts.is_muted(store, key, major=True)


def test_release_stale_investigations(store):
    now = datetime.now(timezone.utc)
    old = (now - timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
    fresh = (now - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    for iid, req in (("RTN-1", old), ("RTN-2", fresh)):
        _alert(store, iid, state="in-progress", options=[],
               extra={"routine_key": f"r:{iid}", "investigation": {"state": "queued", "requested": req,
                                                                   "alert_body": "orig"}})
    assert alerts.release_stale(store, now) == ["RTN-1"]
    it = store.get("RTN-1")
    assert it.state == "needs-owner" and it.body.startswith("Investigation failed: no investigator")
    assert [o.id for o in it.options] == ["investigate", "ignore"]
    assert store.get("RTN-2").state == "in-progress"
