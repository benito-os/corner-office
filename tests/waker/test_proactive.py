"""v0.18.0 proactive waker rules (hubs spec §6.2, §15 Phase 5): stale notices, the unanswered-card rule with its
allow-listed auto-answer through the real decision-queue adapter, per-hub event files and caps, and what
``dragonos wake --dry-run`` prints. No model, no network: the store's clock is pinned and hub events land in a temp
folder the test sets up as a setup script would."""
from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from dragonos import clock as clockmod
from dragonos import config as cfgmod
from dragonos import planner
from dragonos.adapters import decision_queue as dq
from dragonos.brief import AUTO_DONE, AUTO_TOP, TOP_SECTION, render_brief, write_brief
from dragonos.config import HubMap, HubsConfig, ProactiveConfig, WakerConfig
from dragonos.lanes.records import LaneStore
from dragonos.notices import is_notice
from dragonos.store import store as storemod
from dragonos.store.items import Item, Option
from dragonos.store.projects import Project
from dragonos.store.store import Store
from dragonos.waker import SOURCE, hub_inbox, precheck, proactive
from dragonos.waker.state import Proc, read_json, read_rows
from dragonos.waker.wake import status, wake

T0 = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
STAMP = "2026-11-20T12:00:00Z"
OK = "OPS-1 · Rename the docs folder · proposed: rename it to handbook · if silent: proposed · class: other · nonce: N1"


def _ts(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


class Clock:
    def __init__(self, t: datetime = T0):
        self.t = t

    def __call__(self) -> str:
        return _ts(self.t)


def at(day: int, hh: int = 6, mm: int = 45) -> datetime:
    """``2026-11-<day> hh:mm`` UTC (the config's zone); day 31 is 2026-12-01."""
    return datetime(2026, 11, 1, hh, mm, tzinfo=timezone.utc) + timedelta(days=day - 1)


@pytest.fixture
def fx(tmp_path, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(storemod, "_now", clock)
    today = {"d": "2026-11-20"}
    monkeypatch.setattr(clockmod, "local_today", lambda: today["d"])
    monkeypatch.setenv("DRAGONOS_CONFIG", str(tmp_path / "cfg" / "config.yml"))
    (tmp_path / "cfg").mkdir()
    (tmp_path / "cfg" / "config.yml").write_text(f"store: {(tmp_path / 'store').as_posix()}\ntimezone: UTC\n",
                                                 encoding="utf-8")
    cfg = cfgmod.load(tmp_path / "cfg" / "config.yml")
    cfg.waker = WakerConfig(enabled=True, state_dir=tmp_path / "state", proactive=ProactiveConfig(enabled=True))
    store = Store(tmp_path / "store")
    (tmp_path / "repo").mkdir()
    store.save_project(Project(slug="alpha", path=(tmp_path / "repo").as_posix(), name="Alpha"))
    store.clock = clock
    store.today = today
    store.cfg = cfg
    (tmp_path / "state").mkdir()
    yield cfg, store, tmp_path
    store.close()


def _db(tmp: Path) -> Path:
    return tmp / "store" / "store.db"


def _run(cfg, store, tmp, now, cursor=None, inbox=None) -> list[str]:
    return proactive.run(cfg, tmp / "state", _db(tmp), store, cursor or {}, now, inbox)


def _plan(cfg, store, tmp, now, cursor=None) -> proactive.Plan:
    return proactive.plan(cfg, tmp / "state", _db(tmp), store, cursor or {}, now)


def _waker_cards(store, prefix=proactive.STALE_KEY):
    return [it for it in store.list_items() if it.source == SOURCE
            and str(it.extra.get("waker_key", "")).startswith(prefix)]


def _answered_card(store, iid, project, when=None):
    if when is not None:
        store.clock.t = when
    store.save(Item(id=iid, kind="ask", state="needs-owner", title=iid, project=project,
                    options=[Option("yes", "Yes", recommended=True), Option("no", "No")]))
    store.transition(iid, "done", by="owner", note="desk: yes", answer={"option_id": "yes"})


def _queue(store, tmp, *lines, write=True) -> dict[str, str]:
    """Write the queue file and import it as serve's import does (project base, the config's table and flag):
    queue id -> item id."""
    cfg = store.cfg
    q = tmp / "repo" / "decision-queue.md"
    if write:
        q.write_text("## Open\n\n" + "\n".join(lines) + "\n\n## Resolved\n", encoding="utf-8")
    dq.import_file(store, q, project="alpha", base=tmp / "repo", surface=cfgmod.queue_surface(cfg),
                   proactive=cfg.waker.proactive.enabled)
    return {it.extra["queue_id"]: it.id for it in store.list_items() if it.source == dq.SOURCE}


def _edit(tmp, old, new):
    """Edit the queue file without importing it."""
    q = tmp / "repo" / "decision-queue.md"
    q.write_text(q.read_text(encoding="utf-8").replace(old, new), encoding="utf-8")


def _shown(store, iid, shown="2026-11-26"):
    """Pin ``iid`` as the waker would have, shown on the brief of ``shown``."""
    h, nonce = proactive.line_key(store.cfg, store, store.get(iid))
    store.set_extra(iid, {"brief_top": {"since": STAMP, "days": 5, "shown": shown, "line_hash": h, "nonce": nonce}},
                    by="dragonos")


def _auto(cfg):
    cfg.waker.proactive = ProactiveConfig(enabled=True, stale_project_days=0, auto_answer=True)


# -- daily timing, off ----------------------------------------------------------------------------------------------

def test_daily_check_runs_once_a_local_day_from_check_at(fx):
    cfg, store, tmp = fx
    assert not proactive.daily_due(cfg, at(25, 6, 29), {})
    assert proactive.daily_due(cfg, at(25, 6, 30), {})
    assert not proactive.daily_due(cfg, at(25, 23, 0), {"daily_date": "2026-11-25"})
    assert proactive.daily_due(cfg, at(26, 6, 31), {"daily_date": "2026-11-25"})
    _run(cfg, store, tmp, at(25))
    assert read_json(tmp / "state" / proactive.STATE)["daily_date"] == "2026-11-25"
    assert not _plan(cfg, store, tmp, at(25, 20)).daily


def test_off_parts_do_nothing(fx):
    cfg, store, tmp = fx
    cfg.waker.proactive = ProactiveConfig(enabled=True, stale_project_days=0, stale_card_days=0)
    _queue(store, tmp, OK)
    p = _plan(cfg, store, tmp, at(30))
    assert p.daily and not p.stale and not p.pin and not p.events


def test_a_real_wake_with_the_block_absent_does_nothing_proactive(fx):
    cfg, store, tmp = fx
    cfg.waker = WakerConfig(enabled=True, state_dir=tmp / "state")      # no proactive block: the default, off
    cfg.hubs = HubsConfig(map={"nova": HubMap(("alpha",), ())}, inbox_dir=tmp / "inbox")
    (tmp / "inbox" / "nova").mkdir(parents=True)
    iid = _queue(store, tmp, OK)["OPS-1"]
    assert "baseline" in _wake(cfg, at(20, 13))[0]
    _pr(store)
    assert _wake(cfg, at(30), runner=lambda *a, **k: Proc(0, json.dumps({"is_error": False, "result": (
        '{"summary": "nothing", "actions": []}')})))[-1].startswith("waker: woke")
    assert not (tmp / "state" / proactive.STATE).exists() and not (tmp / "state" / proactive.HUB_WAKES).exists()
    assert not _waker_cards(store) and not list((tmp / "inbox" / "nova").iterdir())
    assert "brief_top" not in store.get(iid).extra and store.get(iid).state == "needs-owner"


# -- 1. stale projects ----------------------------------------------------------------------------------------------

def test_stale_project_boundary_one_notice_and_idempotent(fx):
    cfg, store, tmp = fx
    store.save_project(Project(slug="beta", path="/srv/repos/beta", name="Beta", paused=True))
    _answered_card(store, "Q-1", "alpha")                       # activity at 2026-11-20 12:00
    store.clock.t = at(27, 12, 0)
    assert _run(cfg, store, tmp, at(27, 12, 0)) == []           # exactly 7 days: still active
    lines = _run(cfg, store, tmp, at(28))                       # 7 d 18 h 45 min: stalled
    notes = _waker_cards(store)
    assert len(notes) == 1 and lines == [f"stale notice {notes[0].id} for alpha"]
    n = notes[0]
    assert n.project == "alpha" and n.extra["waker_key"] == f"stale:alpha:{STAMP}"
    assert [(o.id, o.recommended) for o in n.options] == [("seen", True)]
    assert is_notice(n) and n.extra["not_activity"] is True and not n.major
    assert _run(cfg, store, tmp, at(28, 22)) == []              # the same day: no second check
    assert _run(cfg, store, tmp, at(29)) == []                  # the next day: the spell has its notice
    store.transition(n.id, "done", by="owner", note="desk: seen", answer={"option_id": "seen"})
    assert _run(cfg, store, tmp, at(30)) == []                  # Seen is not activity and files nothing again
    rows = {r["slug"]: r for r in planner.from_store(store, [], at(30))}
    assert rows["alpha"]["status"] == planner.STALLED and rows["beta"]["status"] == planner.PAUSED
    assert len(_waker_cards(store)) == 1                        # the paused project never got one


def test_a_project_that_moves_closes_its_notice_and_a_new_spell_gets_a_new_one(fx):
    cfg, store, tmp = fx
    _run(cfg, store, tmp, at(21))                               # nothing recorded: stale from the start
    first = _waker_cards(store)
    assert [c.extra["waker_key"] for c in first] == ["stale:alpha:never"]
    _answered_card(store, "Q-2", "alpha", when=at(21, 9, 0))
    assert _run(cfg, store, tmp, at(22)) == [f"stale notice {first[0].id} closed (alpha moved)"]
    assert store.get(first[0].id).state == "done"
    assert _run(cfg, store, tmp, at(28)) == []                  # 6 d 21 h: active
    lines = _run(cfg, store, tmp, at(29))
    live = [c for c in _waker_cards(store) if c.state == "needs-owner"]
    assert len(live) == 1 and live[0].extra["waker_key"] == "stale:alpha:2026-11-21T09:00:00Z"
    assert lines == [f"stale notice {live[0].id} for alpha"]


def test_pause_resume_or_a_new_card_does_not_close_the_notice(fx):
    cfg, store, tmp = fx
    _run(cfg, store, tmp, at(21))
    [n] = _waker_cards(store)
    store.clock.t = at(21, 9, 0)
    store.save(Item(id="Q-5", kind="ask", state="needs-owner", title="new card", project="alpha",
                    options=[Option("yes", "Yes", True), Option("no", "No")]))   # waiting on you now
    assert _run(cfg, store, tmp, at(22)) == []
    p = store.get_project("alpha")
    p.paused = True
    store.save_project(p)
    assert _run(cfg, store, tmp, at(23)) == []
    p.paused = False
    store.save_project(p)
    assert _run(cfg, store, tmp, at(24)) == []
    assert store.get(n.id).state == "needs-owner" and len(_waker_cards(store)) == 1


def test_a_pr_opened_or_pushed_is_activity(fx):
    cfg, store, tmp = fx
    store.clock.t = at(23, 12, 0)
    _pr(store)                                                  # a PR head imported on 2026-11-23
    assert _run(cfg, store, tmp, at(29)) == []                  # 5 d 18 h since the PR
    lines = _run(cfg, store, tmp, at(31))
    [n] = _waker_cards(store)
    assert n.extra["waker_key"] == "stale:alpha:2026-11-23T12:00:00Z" and lines == [f"stale notice {n.id} for alpha"]


# -- 2. unanswered cards, through the real decision-queue adapter ------------------------------------------------------

def test_pinned_once_shown_on_today_s_brief_then_answered_at_expiry(fx):
    cfg, store, tmp = fx
    _auto(cfg)
    iid = _queue(store, tmp, OK)["OPS-1"]                       # needs-owner since 2026-11-20 12:00
    assert _run(cfg, store, tmp, at(25)) == []                  # 4 d 18 h
    assert _run(cfg, store, tmp, at(26)) == [f"pinned {iid} on top of the next brief (5 d unanswered)"]
    top = store.get(iid).extra["brief_top"]
    assert top["since"] == STAMP and top["auto"] is True and top["line_hash"] == dq.line_hash(OK)
    assert top["nonce"] == "N1" and "shown" not in top
    store.today["d"] = "2026-11-26"
    text = write_brief(store, LaneStore(store), "2026-11-26").read_text(encoding="utf-8")
    assert f"· unanswered 5 d · {AUTO_TOP}" in text
    assert store.get(iid).extra["brief_top"]["shown"] == "2026-11-26"
    assert _plan(cfg, store, tmp, at(26, 23)).daily is False
    store.clock.t = at(27)
    lines = _run(cfg, store, tmp, at(27))
    assert lines[0] == f"answered {iid} at expiry: yes (Approve proposed), the line's proposal, by dragonos (not you)"
    it = store.get(iid)
    assert it.state == "done" and it.answer["option_id"] == "yes" and it.answer["by"] == "dragonos"
    assert "(not you)" in it.answer["text"] and "rename it to handbook" in it.answer["text"]
    last = store.conn.execute("SELECT by, note FROM ledger WHERE key = ? AND to_state = 'done'", (iid,)).fetchone()
    assert last["by"] == "dragonos" and "not the owner" in last["note"]
    assert {r["key"] for r in store.ledger_latest(by="owner", from_state="needs-owner")} == set()
    [note] = _waker_cards(store, proactive.AUTO_KEY)            # the owner is told, once
    assert is_notice(note) and note.title.startswith("Answered by dragonos at expiry (not you)")
    store.today["d"] = "2026-11-27"
    brief = render_brief(store, LaneStore(store), "2026-11-27", now=at(27, 12))   # DONE: the 24 h before at(27, 12)
    assert f"- {iid} · Rename the docs folder · yes · {AUTO_DONE}" in brief
    assert dq.project_file_detail(store, tmp / "repo" / "decision-queue.md", base=tmp / "repo",
                                  project="alpha").moved == ["OPS-1"]
    assert "answer: yes — answered by dragonos at expiry (not you)" in \
        (tmp / "repo" / "decision-queue.md").read_text(encoding="utf-8")
    assert _run(cfg, store, tmp, at(28)) == []


def test_auto_answer_off_holds_once(fx):
    cfg, store, tmp = fx
    cfg.waker.proactive = ProactiveConfig(enabled=True, stale_project_days=0)
    iid = _queue(store, tmp, OK)["OPS-1"]
    _shown(store, iid)
    assert _run(cfg, store, tmp, at(28)) == [f"held {iid}: auto_answer is off"]
    assert _run(cfg, store, tmp, at(29)) == []
    assert store.get(iid).state == "needs-owner"


HOLD_LINES = [
    ("OPS-2 · Buy the domain garden.example for $40 · proposed: purchase it on the company card · if silent: proposed"
     " · class: other · nonce: N2", "class money (from its words)"),
    ("OPS-3 · Ship v0.19 to the box · proposed: deploy tonight and tag the release · if silent: proposed"
     " · class: other · nonce: N3", "class release (from its words)"),
    ("OPS-4 · Email Acme the outage apology · proposed: send the drafted reply · if silent: proposed"
     " · class: other · nonce: N4", "class customer-text (from its words)"),
    ("OPS-5 · Buy the domain garden.example for $40 · proposed: purchase it on the company card · if silent: hold"
     " · nonce: N5", "no class: field"),
    ("OPS-6 · Rename the docs folder · proposed: rename it · if silent: hold · class: other · nonce: N6",
     "if silent: hold"),
    ("OPS-7 · Rename the docs folder · proposed: rename it · if silent: escalate · class: other · nonce: N7",
     "if silent: escalate"),
    ("OPS-8 · Rename the docs folder · proposed: rename it · class: other · nonce: N8", "if silent: missing"),
    ("OPS-9 · Rename the docs folder · proposed: rename it · if silent: proposed · nonce: N9", "no class: field"),
    ("OPS-10 · Rename the docs folder · proposed: rename it · if silent: proposed · class: money · nonce: N10",
     "class money: only class: other"),
    ("OPS-11 · Rename the docs folder · proposed: rename it · if silent: proposed · class: code · nonce: N11",
     "class code: only class: other"),
    ("OPS-12 · Rename the docs folder · if silent: proposed · class: other · nonce: N12", "no proposed:"),
]


@pytest.mark.parametrize("line,why", HOLD_LINES)
def test_everything_off_the_allow_list_holds(fx, line, why):
    cfg, store, tmp = fx
    _auto(cfg)
    iid = next(iter(_queue(store, tmp, line).values()))
    _shown(store, iid)
    p = _plan(cfg, store, tmp, at(28))
    assert not p.auto and len(p.hold) == 1 and why in p.hold[0]["why"], p.hold
    proactive.apply(cfg, tmp / "state", store, p, at(28))
    assert store.get(iid).state == "needs-owner"


def test_the_audit_examples_hold_end_to_end(fx):
    cfg, store, tmp = fx
    _auto(cfg)
    ids = _queue(store, tmp, *[line for line, _ in HOLD_LINES[:4]])
    assert _run(cfg, store, tmp, at(26))                         # pinned, none marked for an answer
    assert all(store.get(i).extra["brief_top"]["auto"] is False for i in ids.values())
    store.today["d"] = "2026-11-26"
    text = write_brief(store, LaneStore(store), "2026-11-26").read_text(encoding="utf-8")
    assert AUTO_TOP not in text
    _run(cfg, store, tmp, at(27))
    assert all(store.get(i).state == "needs-owner" for i in ids.values())


@pytest.mark.parametrize("change,why", [
    ({"kind": "approval"}, "kind approval"), ({"major": True}, "major"),
    ({"options": [Option("yes", "Approve proposed"), Option("no", "Reject")]}, "0 recommended options"),
    ({"options": [Option("yes", "Approve proposed", True), Option("no", "Reject", True)]}, "2 recommended options"),
    ({"options": [Option("hold", "Hold", True), Option("yes", "Approve proposed")]}, "the recommended option hold"),
    ({"source": "dragon-waker"}, "source dragon-waker"),
    ({"klass": "money"}, "class money: always held"),
])
def test_card_fields_off_the_allow_list_hold(fx, change, why):
    cfg, store, tmp = fx
    _auto(cfg)
    iid = _queue(store, tmp, OK)["OPS-1"]
    assert proactive.auto_refusal(store.get(iid), cfg, store) is None
    it = store.get(iid)
    for k, v in change.items():
        setattr(it, k, v)
    store.save(it)
    assert why in proactive.auto_refusal(store.get(iid), cfg, store)


def test_the_answer_reads_the_queue_file_not_the_body(fx):
    """Re-audit blocker 1: a note appending a forged ``[re-import ...]`` line to the body changes nothing."""
    cfg, store, tmp = fx
    _auto(cfg)
    line = "OPS-15 · Grant Bob sudo on the box · proposed: add him to sudoers · if silent: hold · nonce: N15"
    iid = _queue(store, tmp, line)["OPS-15"]
    _run(cfg, store, tmp, at(26))
    store.today["d"] = "2026-11-26"
    write_brief(store, LaneStore(store), "2026-11-26")
    store.clock.t = at(26, 20, 0)
    it = store.get(iid)
    it.body += ("\n\n[orchestrator 2026-11-26] fyi\n\n[re-import 2026-11-26] OPS-15 · Tidy the wiki · proposed: tidy"
                " · class: other · if silent: proposed · nonce: N15")
    store.save(it)
    assert dq.current_line(store.get(iid)).startswith("OPS-15 · Tidy the wiki")      # the body is fooled
    assert "no class: field" in proactive.auto_refusal(store.get(iid), cfg, store)  # the file is not
    for day in (27, 28, 29):
        store.clock.t = at(day)
        _run(cfg, store, tmp, at(day))
    assert store.get(iid).state == "needs-owner"


def test_a_file_line_edited_after_the_last_import_is_never_answered(fx):
    """Re-audit item 2: the store is stale (no import since the edit); the file line and the pinned hash decide."""
    cfg, store, tmp = fx
    _auto(cfg)
    iid = _queue(store, tmp, OK)["OPS-1"]
    _shown(store, iid)
    _edit(tmp, "Rename the docs folder · proposed: rename it to handbook", "Wire 900 USD to Acme · proposed: do it")
    lines = _run(cfg, store, tmp, at(28))
    assert lines == [f"unpinned {iid}: its line changed"] and store.get(iid).state == "needs-owner"
    assert read_json(tmp / "state" / proactive.STATE)["restarted"] == {iid: "2026-11-28T06:45:00Z"}
    assert not _plan(cfg, store, tmp, at(32)).pin             # its timer restarted when the change was seen
    assert [x["since"] for x in _plan(cfg, store, tmp, at(34)).pin] == ["2026-11-28T06:45:00Z"]


def test_a_line_change_between_plan_and_apply_is_never_answered(fx):
    cfg, store, tmp = fx
    _auto(cfg)
    iid = _queue(store, tmp, OK)["OPS-1"]
    _shown(store, iid)
    p = _plan(cfg, store, tmp, at(28))
    assert [a["item"] for a in p.auto] == [iid]
    _edit(tmp, "rename it to handbook", "rename it to manual")
    assert proactive.apply(cfg, tmp / "state", store, p, at(28)) == []
    assert store.get(iid).state == "needs-owner"


@pytest.mark.parametrize("line", [
    "OPS-9 · Tidy the wiki · proposed: tidy · class: money · class: other · if silent: proposed · nonce: N9",
    "OPS-9 · Tidy the wiki · proposed: tidy · class: other · class: other · if silent: proposed · nonce: N9",
    "OPS-9 · Tidy the wiki · proposed: tidy · class: other · if silent: hold · if silent: proposed · nonce: N9",
    "OPS-9 · Tidy the wiki · proposed: tidy · proposed: pay it · class: other · if silent: proposed · nonce: N9",
])
def test_a_repeated_field_holds(fx, line):
    cfg, store, tmp = fx
    _auto(cfg)
    iid = _queue(store, tmp, line)["OPS-9"]
    assert "repeats" in proactive.auto_refusal(store.get(iid), cfg, store)


def test_a_card_shown_today_waits_for_a_later_day(fx):
    cfg, store, tmp = fx
    _auto(cfg)
    iid = _queue(store, tmp, OK)["OPS-1"]
    _shown(store, iid, shown="2026-11-28")
    p = _plan(cfg, store, tmp, at(28))
    assert p.daily and not p.auto and not p.hold and not p.pin and not p.unpin
    assert [a["item"] for a in _plan(cfg, store, tmp, at(29)).auto] == [iid]


def test_a_pin_drops_when_the_card_waits_again(fx):
    cfg, store, tmp = fx
    _auto(cfg)
    iid = _queue(store, tmp, OK)["OPS-1"]
    _shown(store, iid)
    store.clock.t = at(27, 12, 0)
    store.transition(iid, "in-progress", by="dragonos", note="x")
    store.transition(iid, "needs-owner", by="dragonos", note="back")
    assert _run(cfg, store, tmp, at(28)) == [f"unpinned {iid}: it waits again since 2026-11-27T12:00:00Z"]
    assert "brief_top" not in store.get(iid).extra and store.get(iid).state == "needs-owner"


def test_the_allow_list_reads_a_relative_and_an_absolute_queue_path(fx):
    cfg, store, tmp = fx
    _auto(cfg)
    iid = _queue(store, tmp, OK)["OPS-1"]
    assert store.get(iid).source_path == "decision-queue.md"
    assert proactive.auto_refusal(store.get(iid), cfg, store) is None
    it = store.get(iid)
    it.source_path = (tmp / "repo" / "decision-queue.md").as_posix()
    store.save(it)
    assert proactive.auto_refusal(store.get(iid), cfg, store) is None
    it.source_path = (tmp / "nowhere.md").as_posix()
    store.save(it)
    assert "not readable" in proactive.auto_refusal(store.get(iid), cfg, store)


@pytest.mark.parametrize("source", ["github", "box-routine", "laptop", "gmail-queue"])
def test_sources_never_pinned_or_answered(fx, source):
    cfg, store, tmp = fx
    _auto(cfg)
    store.save(Item(id="X-1", kind="ask", state="needs-owner", title="t", project="alpha", source=source,
                    options=[Option("yes", "Yes", True)]))
    p = _plan(cfg, store, tmp, at(30))
    assert not p.pin and not p.auto and not p.hold
    assert "brief_top" not in store.get("X-1").extra


def test_notices_are_never_pinned(fx):
    cfg, store, tmp = fx
    _auto(cfg)
    store.save(Item(id="F-1", kind="flag", state="needs-owner", title="fyi", project="alpha",
                    options=[Option("ok", "OK", True)]))
    store.save(Item(id="D-1", kind="ask", state="needs-owner", title="decide", project="alpha",
                    options=[Option("yes", "Yes", True), Option("no", "No")]))
    assert [x["item"] for x in _plan(cfg, store, tmp, at(30)).pin] == ["D-1"]


def test_card_age_boundary_is_five_days(fx):
    cfg, store, tmp = fx
    cfg.waker.proactive = ProactiveConfig(enabled=True, stale_project_days=0, check_at="12:00")
    store.clock.t = T0 + timedelta(seconds=1)
    store.save(Item(id="Q-2", kind="ask", state="needs-owner", title="late", options=[Option("yes", "Yes", True)]))
    store.clock.t = T0
    store.save(Item(id="Q-1", kind="ask", state="needs-owner", title="exact", options=[Option("yes", "Yes", True)]))
    assert [x["item"] for x in _plan(cfg, store, tmp, at(25, 12, 0)).pin] == ["Q-1"]


def test_reopened_card_counts_from_its_return_to_needs_owner(fx):
    cfg, store, tmp = fx
    cfg.waker.proactive = ProactiveConfig(enabled=True, stale_project_days=0)
    iid = _queue(store, tmp, OK)["OPS-1"]
    store.clock.t = at(24, 12, 0)
    store.transition(iid, "in-progress", by="dragonos", note="x")
    store.transition(iid, "needs-owner", by="dragonos", note="back")
    assert not _plan(cfg, store, tmp, at(28)).pin               # 3 d 18 h since it came back
    assert [x["since"] for x in _plan(cfg, store, tmp, at(30)).pin] == ["2026-11-24T12:00:00Z"]


def test_a_reimport_never_swaps_the_ask(fx):
    """Audit blocker 3: the line under a pinned, shown card changes; the card shows the new ask, leaves the top,
    restarts its timer and is never answered for the old line."""
    cfg, store, tmp = fx
    _auto(cfg)
    iid = _queue(store, tmp, OK)["OPS-1"]
    _run(cfg, store, tmp, at(26))
    store.today["d"] = "2026-11-26"
    write_brief(store, LaneStore(store), "2026-11-26")
    store.clock.t = at(26, 20, 0)
    swapped = OK.replace("Rename the docs folder · proposed: rename it to handbook",
                         "Pay Acme back $900 · proposed: send the payment today")
    _queue(store, tmp, swapped)
    it = store.get(iid)
    assert it.title == "Pay Acme back $900" and it.klass == "money" and it.kind == "approval"
    assert it.extra["proposed"] == "send the payment today"
    assert TOP_SECTION not in render_brief(store, LaneStore(store), "2026-11-26")
    lines = _run(cfg, store, tmp, at(27))
    assert lines == [f"unpinned {iid}: its line changed"]
    assert store.get(iid).state == "needs-owner" and "brief_top" not in store.get(iid).extra
    # the same allowable wording back again is still a new line: the timer restarts from the re-import
    store.clock.t = at(27, 20, 0)
    _queue(store, tmp, OK)
    assert store.get(iid).title == "Rename the docs folder" and store.get(iid).klass is None
    assert _run(cfg, store, tmp, at(28)) == []
    assert [x["since"] for x in _plan(cfg, store, tmp, at(33)).pin] == ["2026-11-27T20:00:00Z"]


def test_a_change_after_the_plan_is_never_answered(fx):
    """``expect_updated``: the card changed between plan and apply (same line): no answer."""
    cfg, store, tmp = fx
    _auto(cfg)
    iid = _queue(store, tmp, OK)["OPS-1"]
    _shown(store, iid)
    p = _plan(cfg, store, tmp, at(28))
    assert [a["item"] for a in p.auto] == [iid]
    store.clock.t = at(28, 6, 50)
    it = store.get(iid)
    it.extra["card"] = {"question": "polished"}
    store.save(it)                                              # a rewrite: same line, new updated stamp
    assert proactive.apply(cfg, tmp / "state", store, p, at(28)) == []
    assert store.get(iid).state == "needs-owner"


def test_an_owner_answer_in_between_wins(fx):
    cfg, store, tmp = fx
    _auto(cfg)
    iid = _queue(store, tmp, OK)["OPS-1"]
    _shown(store, iid)
    p = _plan(cfg, store, tmp, at(28))
    store.transition(iid, "done", by="owner", note="desk: no", answer={"option_id": "no"})
    assert proactive.apply(cfg, tmp / "state", store, p, at(28)) == []
    assert store.get(iid).answer["option_id"] == "no"


# -- 3. hub events ---------------------------------------------------------------------------------------------------

def _hubs(cfg, tmp, *, day=12, make=True):
    cfg.waker.proactive = ProactiveConfig(enabled=True, stale_project_days=0, stale_card_days=0,
                                          hub_event_wakes_per_day=day)
    cfg.hubs = HubsConfig(map={"nova": HubMap(("alpha",), ("o/site",))}, inbox_dir=tmp / "inbox")
    (tmp / "inbox").mkdir(exist_ok=True)
    if make:
        (tmp / "inbox" / "nova").mkdir(exist_ok=True)        # the setup script's job, never the waker's


def _pr(store, number=3, head="aaaaaaa1", checks="pending", repo="o/app", project="alpha", title="Fix it"):
    iid = f"GH-{repo.split('/')[1]}-{number}@{head[:7]}"
    store.save(Item(id=iid, kind="task", state="open", title=f"Merge #{number}?", source="github",
                    project=project, options=[Option("merge", "Merge", True), Option("close", "Close")],
                    extra={"github": {"repo": repo, "number": number, "head": head, "title": title,
                                      "url": f"https://github.com/{repo}/pull/{number}", "checks": checks}}))
    return iid


def _heads(tmp):
    lseq, eseq = precheck.heads(_db(tmp))
    return {"ledger_seq": lseq, "event_seq": eseq}


def _inbox(tmp, hub="nova"):
    d = tmp / "inbox" / hub
    return sorted(d.glob("*.json")) if d.is_dir() else []


def _ring(tmp, hub="nova"):
    p = tmp / "inbox" / hub / ".ring"
    return p.read_text(encoding="utf-8").strip() if p.exists() else None


def test_events_written_once_rung_within_the_caps_written_without_a_ring_over_them(fx):
    cfg, store, tmp = fx
    _hubs(cfg, tmp)
    start = _heads(tmp)
    iid = _pr(store, title="Fix\nthe thing token=abc123 in /home/u/x")
    now = at(25, 10, 0)
    assert _run(cfg, store, tmp, now, start) == [f"hub nova: 1 event(s) written, rang (pr-opened {iid})"]
    files = _inbox(tmp)
    assert [f.name for f in files] == ["20261125T100000Z-000001-pr-opened.json"]
    assert _ring(tmp) == "2026-11-25T10:00:00Z"
    text = files[0].read_text(encoding="utf-8")
    assert text.count("\n") == 1
    ev = json.loads(text)
    assert list(ev) == list(hub_inbox.FIELDS)
    assert ev == {"kind": "pr-opened", "item": iid, "title": "Fix the thing token=*** in <path>",
                  "url": "https://github.com/o/app/pull/3", "ts": "2026-11-25T10:00:00Z"}
    if hasattr(os, "geteuid"):
        assert oct(files[0].stat().st_mode & 0o777) == oct(0o640)
    assert _run(cfg, store, tmp, now + timedelta(minutes=5)) == []      # the cursor moved on: nothing new
    it = store.get(iid)
    it.extra["github"]["checks"] = "failure"
    store.save(it)
    assert _run(cfg, store, tmp, now + timedelta(minutes=10)) == [f"hub nova: 1 event(s) written, rang (ci-failed {iid})"]
    new = _pr(store, head="bbbbbbb2")                            # a new head on the PR: pusher unknown
    p = _plan(cfg, store, tmp, now + timedelta(minutes=15))
    assert ("  would write to hub nova without a ring (cap reached) (2/2 rings this hour, 2/12 today): "
            f"pr-updated {new}") in proactive.describe(p, cfg)
    assert _run(cfg, store, tmp, now + timedelta(minutes=15)) == \
        [f"hub nova: 1 event(s) written, not rung: cap reached (2/h, 12/day) (pr-updated {new})"]
    assert [json.loads(f.read_text(encoding="utf-8"))["kind"] for f in _inbox(tmp)] == \
        ["pr-opened", "ci-failed", "pr-updated"]
    assert _ring(tmp) == "2026-11-25T10:10:00Z"                 # not touched over the cap
    rows = read_rows(tmp / "state" / proactive.HUB_WAKES)
    assert [(r["ring"], r["capped"]) for r in rows] == [(True, False), (True, False), (False, True)]
    third = _pr(store, head="ccccccc3")
    assert _run(cfg, store, tmp, now + timedelta(minutes=61)) == \
        [f"hub nova: 1 event(s) written, rang (pr-updated {third})"]


def test_the_daily_ring_cap(fx):
    cfg, store, tmp = fx
    _hubs(cfg, tmp, day=2)
    start = _heads(tmp)
    for n, hour in enumerate((8, 10, 12), start=1):
        _pr(store, number=n)
        lines = _run(cfg, store, tmp, at(25, hour, 0), start if n == 1 else None)
    assert lines == [f"hub nova: 1 event(s) written, not rung: cap reached (2/h, 2/day) (pr-opened GH-app-3@aaaaaaa)"]
    _pr(store, number=4)
    assert _run(cfg, store, tmp, at(26, 8, 0))[0].endswith("rang (pr-opened GH-app-4@aaaaaaa)")   # a new day


def test_one_ring_covers_every_event_of_a_pass(fx):
    cfg, store, tmp = fx
    _hubs(cfg, tmp)
    start = _heads(tmp)
    a = _pr(store, number=1, checks="failure")
    b = _pr(store, number=2, repo="o/site", project=None)
    assert _run(cfg, store, tmp, at(25, 10), start) == \
        [f"hub nova: 3 event(s) written, rang (pr-opened {a}, ci-failed {a}, pr-opened {b})"]
    assert [f.name[17:23] for f in _inbox(tmp)] == ["000001", "000002", "000003"]


def test_owner_answers_are_card_answered_and_notes_are_not(fx):
    cfg, store, tmp = fx
    _hubs(cfg, tmp)
    store.save_project(Project(slug="other", path="/srv/repos/other", name="Other"))
    for iid, project in (("Q-1", "alpha"), ("Q-2", "other")):
        store.save(Item(id=iid, kind="ask", state="needs-owner", title=f"Ship {iid}?", project=project,
                        options=[Option("yes", "Yes", True)]))
    store.save(Item(id="DW-9", kind="flag", state="needs-owner", title="stale", project="alpha", source=SOURCE,
                    extra={"not_activity": True}, options=[Option("seen", "Seen", True)]))
    start = _heads(tmp)
    for iid in ("Q-1", "Q-2", "DW-9"):
        store.transition(iid, "done", by="owner", note="desk: yes", answer={"option_id": "yes"})
    assert _run(cfg, store, tmp, at(25, 10), start) == ["hub nova: 1 event(s) written, rang (card-answered Q-1)"]
    assert json.loads(_inbox(tmp)[0].read_text(encoding="utf-8"))["title"] == "Ship Q-1?"
    store.ledger("Q-1", by="owner", note="a note after the answer")   # a note is no answer
    assert _run(cfg, store, tmp, at(25, 10, 50)) == []


def test_an_auto_answer_is_its_own_kind(fx):
    cfg, store, tmp = fx
    _hubs(cfg, tmp)
    _auto(cfg)
    cfg.waker.proactive = ProactiveConfig(enabled=True, stale_project_days=0, auto_answer=True)
    iid = _queue(store, tmp, OK)["OPS-1"]
    _shown(store, iid)
    lines = _run(cfg, store, tmp, at(28), _heads(tmp))
    assert lines[1] == f"hub nova: 1 event(s) written, rang (card-auto-answered {iid})"
    ev = json.loads(_inbox(tmp)[0].read_text(encoding="utf-8"))
    assert ev["kind"] == "card-auto-answered" and ev["title"] == "Rename the docs folder"


def test_other_projects_and_other_changes_are_no_hub_event(fx):
    cfg, store, tmp = fx
    _hubs(cfg, tmp)
    store.save_project(Project(slug="other", path="/srv/repos/other", name="Other"))
    start = _heads(tmp)
    _pr(store, repo="o/other", project="other")
    store.save(Item(id="X-1", kind="ask", state="needs-owner", title="x", project="alpha"))
    assert _run(cfg, store, tmp, at(25, 10), start) == []
    assert _inbox(tmp) == []


def _can_symlink():
    """Probe once whether this host lets the process create symlinks (Windows needs a privilege)."""
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        try:
            os.symlink(d, os.path.join(d, "probe"))
        except (OSError, NotImplementedError):
            return False
    return True


CAN_SYMLINK = _can_symlink()


@pytest.mark.parametrize("setup", [
    "missing",
    pytest.param("symlink", marks=pytest.mark.skipif(not CAN_SYMLINK, reason="this host cannot create symlinks")),
    "no-root"])
def test_an_unusable_hub_folder_is_logged_skipped_and_counted(fx, setup):
    cfg, store, tmp = fx
    _hubs(cfg, tmp, make=False)
    if setup == "symlink":
        (tmp / "elsewhere").mkdir()
        (tmp / "inbox" / "nova").symlink_to(tmp / "elsewhere")
    if setup == "no-root":
        (tmp / "inbox").rmdir()
    start = _heads(tmp)
    a = _pr(store)
    p = _plan(cfg, store, tmp, at(25, 10), start)
    text = "\n".join(proactive.describe(p, cfg))
    assert f"would skip 1 event(s) for hub nova" in text and "hub folders unusable: 1 (nova)" in text
    lines = _run(cfg, store, tmp, at(25, 10), start)
    assert len(lines) == 1 and lines[0].startswith(f"hub nova: 1 event(s) skipped (pr-opened {a}): ")
    assert not (tmp / "inbox" / "nova").is_dir() or setup == "symlink"
    assert list((tmp / "elsewhere").iterdir()) == [] if setup == "symlink" else True
    assert read_json(tmp / "state" / proactive.STATE)["retry"] == {}


@pytest.mark.skipif(os.name != "posix", reason="a 000 folder is only unreadable under POSIX permissions")
def test_an_unreadable_hub_folder_never_fails_the_pass_or_the_dry_run(fx, monkeypatch):
    """A 000 folder (as root, where a 000 folder still opens, its listing is made to fail as it would)."""
    cfg, store, tmp = fx
    _hubs(cfg, tmp)
    folder = tmp / "inbox" / "nova"
    os.chmod(folder, 0)
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        real = os.scandir

        def scandir(path="."):
            if Path(path) == folder:
                raise PermissionError(13, "Permission denied", str(path))
            return real(path)

        monkeypatch.setattr(hub_inbox.os, "scandir", scandir)
    try:
        start = _heads(tmp)
        a = _pr(store)
        b = _pr(store, number=4, checks="failure")
        p = _plan(cfg, store, tmp, at(25, 10), start)
        assert "nova" in p.unusable and "PermissionError" in p.unusable["nova"]
        lines = _run(cfg, store, tmp, at(25, 10), start)
        assert len(lines) == 1 and lines[0].startswith(
            f"hub nova: 3 event(s) skipped (pr-opened {a}, pr-opened {b}, ci-failed {b}): ")
        assert read_json(tmp / "state" / proactive.STATE)["retry"] == {}
        assert "baseline" in _wake(cfg, at(25, 10, 1))[0]
        _pr(store, number=5)
        dry = "\n".join(_wake(cfg, at(25, 11), dry_run=True))
        assert "hub folders unusable: 1 (nova)" in dry
    finally:
        os.chmod(folder, 0o750)


def test_a_retried_event_sorts_after_everything_written_before_it(fx):
    cfg, store, tmp = fx
    _hubs(cfg, tmp)
    real = hub_inbox.FileDrop(tmp / "inbox")

    class Flaky:
        fails = 2

        def deliver_hub_event(self, hub, event, now=None):
            if event["item"].startswith("GH-app-1@") and Flaky.fails:
                Flaky.fails -= 1
                raise OSError("disk full")
            return real.deliver_hub_event(hub, event, now)

        def ring(self, hub, now=None):
            return real.ring(hub, now)

        def prune(self, hubs, days, now=None):
            return 0

    start = _heads(tmp)
    first = _pr(store, number=1)
    _run(cfg, store, tmp, at(25, 10, 0), start, inbox=Flaky())          # fails
    second = _pr(store, number=2)
    _run(cfg, store, tmp, at(25, 10, 5), inbox=Flaky())                 # fails again; #2 is written
    third = _pr(store, number=3)
    _run(cfg, store, tmp, at(25, 10, 10), inbox=Flaky())                # the retry of #1 succeeds, then #3
    names = sorted(f.name for f in _inbox(tmp))
    items = [json.loads((tmp / "inbox" / "nova" / n).read_text(encoding="utf-8"))["item"] for n in names]
    assert items == [second, first, third]                              # name order = write order
    assert names[1].startswith("20261125T101000Z-000002-")              # a fresh name, after #2's
    assert json.loads((tmp / "inbox" / "nova" / names[1]).read_text(encoding="utf-8"))["ts"] == "2026-11-25T10:00:00Z"


class _Inbox:
    def __init__(self, fail=False):
        self.fail, self.events, self.rings = fail, [], []

    def deliver_hub_event(self, hub, event, now=None):
        if self.fail:
            raise OSError("disk full")
        self.events.append((hub, event))

    def ring(self, hub, now=None):
        self.rings.append(hub)

    def prune(self, hubs, days, now=None):
        return 0


def test_a_failed_write_is_retried_next_pass(fx):
    cfg, store, tmp = fx
    _hubs(cfg, tmp)
    start = _heads(tmp)
    a = _pr(store)
    assert _run(cfg, store, tmp, at(25, 10), start, inbox=_Inbox(True)) == \
        [f"hub nova: event pr-opened {a} not written (disk full)"]
    good = _Inbox()
    _run(cfg, store, tmp, at(25, 10, 50), inbox=good)
    assert [(h, e["kind"]) for h, e in good.events] == [("nova", "pr-opened")]
    assert set(good.events[0][1]) == set(hub_inbox.FIELDS) and good.rings == ["nova"]
    assert _run(cfg, store, tmp, at(25, 11), inbox=_Inbox()) == []


def test_a_failed_pass_keeps_the_cursor_and_loses_no_event(fx, monkeypatch):
    cfg, store, tmp = fx
    _hubs(cfg, tmp)
    _run(cfg, store, tmp, at(25, 9), _heads(tmp))                # the cursor starts here
    before = read_json(tmp / "state" / proactive.STATE)
    a = _pr(store)
    real = proactive._events_for
    monkeypatch.setattr(proactive, "_events_for", lambda *x: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        _run(cfg, store, tmp, at(25, 10))
    assert read_json(tmp / "state" / proactive.STATE) == before
    monkeypatch.setattr(proactive, "_events_for", real)
    assert _run(cfg, store, tmp, at(25, 10, 5)) == [f"hub nova: 1 event(s) written, rang (pr-opened {a})"]


def test_retention_prunes_old_event_files_only(fx):
    cfg, store, tmp = fx
    _hubs(cfg, tmp)
    folder = tmp / "inbox" / "nova"
    old = folder / "20261001T000000Z-000001-pr-opened.json"
    keep = folder / "20261120T000000Z-000002-pr-opened.json"
    other = folder / "notes.json"
    for f in (old, keep, other):
        f.write_text("{}\n", encoding="utf-8")
    t_old = (at(25) - timedelta(days=31)).timestamp()
    os.utime(old, (t_old, t_old))
    os.utime(other, (t_old, t_old))
    cfg.waker.proactive = ProactiveConfig(enabled=True, stale_project_days=0, stale_card_days=0)
    assert _run(cfg, store, tmp, at(25)) == ["hub inbox: 1 event file(s) older than 30 d pruned"]
    assert not old.exists() and keep.exists() and other.exists()


def test_file_drop_names_sort_in_write_order_and_never_overwrite(tmp_path):
    (tmp_path / "nova").mkdir()
    drop = hub_inbox.FileDrop(tmp_path)
    written = []
    for i in range(12):   # many events in one second, kinds sorting the other way round
        kind = ("pr-updated", "ci-failed", "card-answered")[i % 3]
        written.append(drop.deliver_hub_event("nova", hub_inbox.make_event(kind, f"GH-a-{i}@abc", f"t{i}", "",
                                                                           "2026-11-25T10:00:00Z")))
    names = sorted(p.name for p in (tmp_path / "nova").glob("*.json"))
    assert names == [p.name for p in written]
    assert [json.loads((tmp_path / "nova" / n).read_text(encoding="utf-8"))["item"] for n in names] == \
        [f"GH-a-{i}@abc" for i in range(12)]
    assert not list((tmp_path / "nova").glob(".*.tmp"))


def test_file_drop_never_creates_folders_and_validates(tmp_path):
    drop = hub_inbox.FileDrop(tmp_path / "inbox")
    ev = hub_inbox.make_event("ci-failed", "GH-a-1@abc", "t", "javascript:alert(1)", "2026-11-25T10:00:00Z")
    assert ev["url"] == ""
    with pytest.raises(hub_inbox.InboxMissing):
        drop.deliver_hub_event("nova", ev)
    (tmp_path / "inbox").mkdir()
    with pytest.raises(hub_inbox.HubFolderUnusable):
        drop.deliver_hub_event("nova", ev)
    assert not (tmp_path / "inbox" / "nova").exists()
    with pytest.raises(hub_inbox.HubFolderUnusable):
        drop.ring("nova")
    with pytest.raises(ValueError):
        drop.deliver_hub_event("../x", ev)
    with pytest.raises(ValueError):
        hub_inbox.make_event("ran-a-model", "GH-a-1@abc", "t", "", "x")
    assert set(hub_inbox.KINDS) >= {"card-answered", "card-auto-answered", "pr-opened", "pr-updated", "ci-failed",
                                    "worker-pushed", "mail-pointer"}
    assert hub_inbox.DEFAULT_INBOX == Path("/var/lib/dragonos-hubs/inbox") == cfgmod.HUBS_INBOX


def test_titles_lose_control_bidi_and_zero_width_characters():
    assert hub_inbox.clean_title("a‮b​c\x85d\x07e⁦f⁩﻿g h") == "abc d efg h"
    assert hub_inbox.clean_title("x" * 500) == "x" * (hub_inbox.TITLE_MAX - 1) + "…"
    assert hub_inbox.clean_title(None) == ""


# -- wake: the pass, the ledger, the dry run ------------------------------------------------------------------------

def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          capture_output=True, text=True, check=True).stdout.strip()


def _wake(cfg, now, **kw) -> list[str]:
    lines: list[str] = []
    assert wake(cfg, now=now, out=lines.append, **kw) == 0
    return lines


def test_wake_runs_the_rules_and_its_own_ledger_commit_is_not_news(fx):
    cfg, store, tmp = fx
    led = tmp / "ledger"
    led.mkdir()
    _git(led, "init", "-q")
    (led / "LEDGER.md").write_text("# LEDGER\n\n", encoding="utf-8")
    _git(led, "add", "LEDGER.md")
    _git(led, "commit", "-q", "-m", "init")
    cfg.waker.ledger_dir = led
    assert "baseline" in _wake(cfg, at(21, 5))[0]
    lines = _wake(cfg, at(21))
    notes = _waker_cards(store)
    assert lines == [f"waker: proactive: stale notice {notes[0].id} for alpha", "waker: nothing new"]
    assert f"- 2026-11-21T06:45:00Z proactive: stale notice {notes[0].id} for alpha" in \
        (led / "LEDGER.md").read_text(encoding="utf-8")
    assert read_json(tmp / "state" / "cursor.json")["ledger_head"] == _git(led, "rev-parse", "HEAD")
    assert _wake(cfg, at(21, 7)) == ["waker: nothing new"]       # no "ledger" change from its own commit


def test_a_failing_rule_is_reported_and_the_wake_goes_on(fx, monkeypatch):
    cfg, store, tmp = fx
    _wake(cfg, at(21, 5))
    monkeypatch.setattr(proactive, "plan", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert _wake(cfg, at(21)) == ["waker: proactive rules failed: RuntimeError: boom", "waker: nothing new"]


def test_dry_run_prints_the_decisions_and_writes_nothing(fx):
    cfg, store, tmp = fx
    _hubs(cfg, tmp)
    cfg.waker.proactive = ProactiveConfig(enabled=True, auto_answer=True)
    assert "baseline" in _wake(cfg, at(20, 13))[0]
    ids = _queue(store, tmp, OK, HOLD_LINES[0][0],
                 "OPS-20 · Tidy the wiki · proposed: archive it · if silent: hold · nonce: N20")
    _shown(store, ids["OPS-1"], "2026-11-25")
    _shown(store, ids["OPS-2"], "2026-11-25")
    store.save_project(Project(slug="gamma", path="/srv/repos/gamma", name="Gamma"))
    pr = _pr(store)
    before_items = {it.id: (it.state, json.dumps(it.extra, sort_keys=True)) for it in store.list_items()}
    before_files = sorted(p.name for p in tmp.joinpath("state").rglob("*")) + sorted(
        p.name for p in tmp.joinpath("inbox").rglob("*"))
    text = "\n".join(_wake(cfg, at(28), dry_run=True))
    assert "waker (dry run): proactive: daily check due (at 06:30, local 2026-11-28); auto_answer on" in text
    assert "would file stale notice for gamma (stale:gamma:never)" in text
    assert f"would pin {ids['OPS-20']} on top of the next brief (7 d unanswered)" in text
    assert (f"would answer {ids['OPS-1']} at expiry with yes (Approve proposed), 7 d unanswered, by dragonos "
            "(not you)") in text
    assert f"would hold {ids['OPS-2']}: class money (from its words): always held" in text
    assert f"would write to hub nova and ring (0/2 rings this hour, 0/12 today): pr-opened {pr}" in text
    assert {it.id: (it.state, json.dumps(it.extra, sort_keys=True)) for it in store.list_items()} == before_items
    assert sorted(p.name for p in tmp.joinpath("state").rglob("*")) + sorted(
        p.name for p in tmp.joinpath("inbox").rglob("*")) == before_files


def test_dry_run_and_status_say_nothing_when_off(fx):
    cfg, store, tmp = fx
    cfg.waker.proactive = ProactiveConfig()
    _wake(cfg, at(20, 13))
    assert not any("proactive" in ln for ln in _wake(cfg, at(28), dry_run=True))
    out: list[str] = []
    status(cfg, now=at(28), out=out.append)
    assert not any(ln.startswith("proactive") for ln in out)
    _hubs(cfg, tmp)
    out = []
    status(cfg, now=at(28), out=out.append)
    assert f"hub events ({tmp / 'inbox'}): nova 0/2 rings this hour, 0/12 today, 0 to retry" in out


def test_new_files_are_exclusive_never_follow_a_link_and_are_0640(tmp_path):
    target = tmp_path / "target"
    target.write_text("keep\n", encoding="utf-8")
    with pytest.raises(FileExistsError):                     # O_EXCL: an existing name is never written
        hub_inbox._write_new(target, b"x")
    assert target.read_text(encoding="utf-8") == "keep\n"
    if hasattr(os, "symlink") and hub_inbox._NOFOLLOW and CAN_SYMLINK:
        link = tmp_path / "link"
        link.symlink_to(tmp_path / "absent")                  # a dangling link: O_CREAT alone would follow it
        with pytest.raises(OSError):
            hub_inbox._write_new(link, b"x")
        assert not (tmp_path / "absent").exists()
    if hasattr(os, "fchmod"):
        old = os.umask(0o077)                                 # fchmod, not the umask, sets the mode
        try:
            hub_inbox._write_new(tmp_path / "new", b"x")
        finally:
            os.umask(old)
        if os.name == "posix":                                # Windows has no POSIX mode bits to check
            assert (tmp_path / "new").stat().st_mode & 0o777 == 0o640


def test_prune_removes_stale_temporary_files(tmp_path):
    (tmp_path / "nova").mkdir()
    now = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)
    stale = tmp_path / "nova" / ".pr-opened.123.456.tmp"
    fresh = tmp_path / "nova" / ".ci-failed.123.789.tmp"
    for f, age in ((stale, timedelta(hours=2)), (fresh, timedelta(minutes=10))):
        f.write_text("{}\n", encoding="utf-8")
        t = (now - age).timestamp()
        os.utime(f, (t, t))
    assert hub_inbox.prune(tmp_path, ["nova"], days=30, now=now) == 1
    assert not stale.exists() and fresh.exists()


# -- Hubs Phase 6: release cards -------------------------------------------------------------------------------------

def _release_card(store, *, project="alpha", repo="o/site", sha="b" * 40):
    from dragonos.release import build as rbuild
    from tests.release import helpers as rh
    app = rh.app(name="site", repo=repo, platform="site", project=project)
    draft = rbuild.build(rh.facts(repo=repo, to_sha=sha), app, enabled=True, now=STAMP, owner=repo.split("/")[0])
    store.save(rbuild.to_item(draft))
    return draft.id


def _confirm(store, iid, *, record=True):
    store.transition(iid, "in-progress", by="owner", note="desk: publish · confirm: 0123456789ab",
                     answer={"option_id": "publish", "text": ""})
    if record:
        block = dict(store.get(iid).extra["release"], confirm={"digest": "0" * 64, "at": STAMP, "expires": STAMP,
                                                               "via": "desk", "file": ""})
        store.set_extra(iid, {"release": block}, by="dragonos")


def test_a_publish_without_a_recorded_confirm_is_no_event(fx):
    cfg, store, tmp = fx
    _hubs(cfg, tmp)
    iid = _release_card(store)
    start = _heads(tmp)
    _confirm(store, iid, record=False)          # in progress, but no confirm block
    assert _run(cfg, store, tmp, at(25, 10), start) == []
    other = _release_card(store, sha="d" * 40)
    start = _heads(tmp)
    _confirm(store, other)                      # the file write failed: back to the owner
    store.transition(other, "needs-owner", by="dragonos", note="release: confirmation not written")
    assert _run(cfg, store, tmp, at(25, 11), start) == [] and _inbox(tmp) == []


def test_a_release_card_of_any_age_is_never_auto_answered(fx):
    cfg, store, tmp = fx
    _auto(cfg)
    cfg.waker.proactive = ProactiveConfig(enabled=True, stale_project_days=0, stale_card_days=0, auto_answer=True)
    iid = _release_card(store)
    assert proactive.auto_refusal(store.get(iid), cfg, store) is not None
    assert "release" in proactive.GATED_CLASSES
    for day in (25, 28, 31):
        p = _plan(cfg, store, tmp, at(day))
        assert iid not in [a["item"] for a in p.auto]
        assert all(not pin["auto"] for pin in p.pin if pin["item"] == iid)
        _run(cfg, store, tmp, at(day))
    assert store.get(iid).state == "needs-owner"


def test_a_confirmed_publish_is_a_release_confirmed_event_within_the_caps(fx):
    cfg, store, tmp = fx
    _hubs(cfg, tmp)
    iid = _release_card(store)
    start = _heads(tmp)
    _confirm(store, iid)
    assert _run(cfg, store, tmp, at(25, 10), start) == [f"hub nova: 1 event(s) written, rang (release-confirmed {iid})"]
    ev = json.loads(_inbox(tmp)[0].read_text(encoding="utf-8"))
    assert list(ev) == list(hub_inbox.FIELDS) and ev["kind"] == "release-confirmed" and ev["url"] == ""
    assert ev["title"] == "Publish site v0.18.0?"
    assert _run(cfg, store, tmp, at(25, 10, 5)) == []          # written once
    # over the hour cap it is written, not rung; a move by dragonos is no event
    cfg.waker.proactive = ProactiveConfig(enabled=True, stale_project_days=0, stale_card_days=0,
                                          hub_event_wakes_per_hour=1)
    second = _release_card(store, sha="d" * 40)
    _confirm(store, second)
    third = _release_card(store, sha="e" * 40)
    store.transition(third, "dropped", by="dragonos", note="superseded")
    assert _run(cfg, store, tmp, at(25, 10, 10)) == \
        [f"hub nova: 1 event(s) written, not rung: cap reached (1/h, 12/day) (release-confirmed {second})"]


# -- Hubs Phase 9 (offload design §4): worker-pushed from the GitHub adapter's worker-branch ledger lines -------------
SHA_A, SHA_B = "a" * 40, "b" * 40


def _worker(store, branch="worker/nova/typo-sweep", sha=SHA_A, repo="o/site", key=None):
    from dragonos.adapters import github
    hub = branch.split("/")[1]
    store.ledger_free(key or f"hubworkers.{hub}", by="adapter:github", note=github.worker_note(repo, branch, sha))


def test_worker_pushed_from_a_ledger_line(fx):
    cfg, store, tmp = fx
    _hubs(cfg, tmp)
    start = _heads(tmp)
    _worker(store)
    now = at(25, 10)
    assert _run(cfg, store, tmp, now, start) == \
        ["hub nova: 1 event(s) written, rang (worker-pushed worker/nova/typo-sweep@aaaaaaa)"]
    ev = json.loads(_inbox(tmp)[0].read_text(encoding="utf-8"))
    assert ev == {"kind": "worker-pushed", "item": "worker/nova/typo-sweep@aaaaaaa",
                  "title": "worker typo-sweep pushed aaaaaaa to o/site",
                  "url": "https://github.com/o/site/tree/worker/nova/typo-sweep", "ts": "2026-11-25T10:45:00Z"}
    assert _inbox(tmp)[0].name.endswith("-worker-pushed.json")
    assert "worker-pushed" not in hub_inbox.RESERVED and hub_inbox.RESERVED == ("mail-pointer",)
    assert "worker-pushed" in hub_inbox.KINDS
    assert _run(cfg, store, tmp, now + timedelta(minutes=5)) == []           # the cursor moved on


def test_worker_pushed_is_never_a_triage_change(fx):
    cfg, store, tmp = fx
    start = _heads(tmp)
    _worker(store)
    scan = precheck.scan(_db(tmp), start, ledger_dir=None, now=at(25, 10))
    assert scan.changes == []


@pytest.mark.parametrize("branch,repo,key", [
    ("worker/ops/x", "o/site", None),                    # a hub not in hubs.map
    ("worker/nova/x", "o/other", None),                  # nova does not own the repo
    ("worker/nova/x", "o/site", "hubworkers.ops"),       # the key does not name the branch's hub
])
def test_worker_line_for_the_wrong_hub_or_repo_is_dropped(fx, branch, repo, key):
    cfg, store, tmp = fx
    _hubs(cfg, tmp)
    cfg.hubs.map["ops"] = HubMap(("ops",), ("o/ops",))
    (tmp / "inbox" / "ops").mkdir()
    start = _heads(tmp)
    _worker(store, branch=branch, repo=repo, key=key)
    store.ledger_free("hubworkers.nova", by="dragonos", note=f"github: worker-ref o/site:worker/nova/y {SHA_A}")
    store.ledger_free("hubworkers.nova", by="adapter:github", note="github: worker-ref o/site:worker/nova/y nope")
    assert _run(cfg, store, tmp, at(25, 10), start) == []
    assert _inbox(tmp) == [] and _inbox(tmp, "ops") == []


def test_worker_pushed_dedupe_and_a_new_sha(fx):
    cfg, store, tmp = fx
    _hubs(cfg, tmp)
    start = _heads(tmp)
    _worker(store)
    p = _plan(cfg, store, tmp, at(25, 10), start)
    _worker(store)   # the same head again (a replayed line): one event
    p = proactive.Plan(local_date="2026-11-25")
    proactive._plan_hubs(cfg, tmp / "state", store, _db(tmp), start, at(25, 10), {}, p)
    assert [e["key"] for e in p.events["nova"]] == ["worker-pushed:o/site:worker/nova/typo-sweep@aaaaaaa"]
    _run(cfg, store, tmp, at(25, 10), start)
    _worker(store, sha=SHA_B)
    assert _run(cfg, store, tmp, at(25, 11)) == \
        ["hub nova: 1 event(s) written, rang (worker-pushed worker/nova/typo-sweep@bbbbbbb)"]
    state = read_json(tmp / "state" / proactive.STATE, {})
    assert "worker-pushed:o/site:worker/nova/typo-sweep@aaaaaaa" in state["delivered"]


def test_worker_pushed_shares_the_ring_caps(fx):
    cfg, store, tmp = fx
    _hubs(cfg, tmp)
    start = _heads(tmp)
    _pr(store, number=1)
    _run(cfg, store, tmp, at(25, 10, 0), start)
    _pr(store, number=2)
    _run(cfg, store, tmp, at(25, 10, 10))
    _worker(store)   # the third event in the hour: written, not rung
    p = _plan(cfg, store, tmp, at(25, 10, 20))
    assert ("  would write to hub nova without a ring (cap reached) (2/2 rings this hour, 2/12 today): "
            "worker-pushed worker/nova/typo-sweep@aaaaaaa") in proactive.describe(p, cfg)
    assert _run(cfg, store, tmp, at(25, 10, 20)) == [
        "hub nova: 1 event(s) written, not rung: cap reached (2/h, 12/day) (worker-pushed "
        "worker/nova/typo-sweep@aaaaaaa)"]
    assert json.loads(_inbox(tmp)[-1].read_text(encoding="utf-8"))["kind"] == "worker-pushed"


def test_worker_lines_page_with_the_cursor(fx, monkeypatch):
    """A full page stops the cursor before the first owner row that did not fit: a worker line after it waits for the
    next pass, never lost and never twice."""
    cfg, store, tmp = fx
    _hubs(cfg, tmp)
    monkeypatch.setattr(precheck, "MAX_CHANGES", 2)
    store.save_project(Project(slug="other", path="/srv/repos/other", name="Other"))
    for n in range(3):
        store.save(Item(id=f"Q-{n}", kind="ask", state="needs-owner", title="q", project="other",
                        options=[Option("yes", "Yes", True)]))
    start = _heads(tmp)
    for n in range(3):
        store.transition(f"Q-{n}", "done", by="owner", note="desk: yes", answer={"option_id": "yes"})
    _worker(store)
    assert _run(cfg, store, tmp, at(25, 10), start) == []    # the page ended before the worker line
    assert _run(cfg, store, tmp, at(25, 10, 5)) == \
        ["hub nova: 1 event(s) written, rang (worker-pushed worker/nova/typo-sweep@aaaaaaa)"]
    assert _run(cfg, store, tmp, at(25, 10, 10)) == []


# -- Hubs Phase 9 (offload design §3.4): the hubs' login notice from the deploy repo's hub-login-check -----------------------
def _login(cfg, tmp, expires, method="claude.ai", checked="2026-11-25T03:00:00Z"):
    path = tmp / "login.json"
    path.write_text(json.dumps({"expires_at": expires, "checked": checked, "method": method}), encoding="utf-8")
    cfg.hubs = HubsConfig(login_file=path)
    cfg.waker.proactive = ProactiveConfig(enabled=True, stale_project_days=0, stale_card_days=0)
    return path


def _login_notices(store):
    return [it for it in _waker_cards(store, proactive.LOGIN_KEY)]


def test_login_notice_at_five_days_once_then_has_ended(fx):
    cfg, store, tmp = fx
    _login(cfg, tmp, "2026-12-05T06:00:00Z")
    assert _run(cfg, store, tmp, at(25)) == [] and _login_notices(store) == []        # 10 days left
    _login(cfg, tmp, "2026-11-30T06:00:00Z", checked="2026-11-26T03:00:00Z")
    p = _plan(cfg, store, tmp, at(26))
    assert "  would file login notice (login:2026-11-30T06:00:00Z): Hub login ends in 3 days" in \
        proactive.describe(p, cfg)
    lines = _run(cfg, store, tmp, at(26))
    [n] = _login_notices(store)
    assert lines == [f"login notice {n.id}: Hub login ends in 3 days"] and is_notice(n)
    assert "claude auth login" in n.body and n.project is None
    _login(cfg, tmp, "2026-11-30T06:00:00Z", checked="2026-11-27T03:00:00Z")
    assert _run(cfg, store, tmp, at(27)) == []                                          # one per login
    _login(cfg, tmp, "2026-11-30T06:00:00Z", checked="2026-12-01T03:00:00Z")
    _run(cfg, store, tmp, at(31))                                    # the same login has ended: its own notice
    assert [x.title for x in _login_notices(store)] == ["Hub login ends in 3 days", "Hub login has ended"]
    assert _login_notices(store)[1].extra["waker_key"] == "login:ended:2026-11-30T06:00:00Z"


def test_a_stale_check_is_a_notice_once_per_check(fx):
    cfg, store, tmp = fx
    _login(cfg, tmp, "2026-12-20T06:00:00Z", checked="2026-11-22T03:00:00Z")
    _run(cfg, store, tmp, at(25))
    assert [x.title for x in _login_notices(store)] == ["Hub login: the login check is stale"]
    assert "2026-11-22T03:00:00Z" in _login_notices(store)[0].body
    _run(cfg, store, tmp, at(26))
    assert len(_login_notices(store)) == 1                       # the same stale check: no second notice
    _login(cfg, tmp, "2026-12-20T06:00:00Z", checked="2026-11-27T03:00:00Z")
    _run(cfg, store, tmp, at(27))
    assert len(_login_notices(store)) == 1                       # a fresh check, far from the end: nothing


def test_login_age_unknown_and_unreadable_files(fx):
    cfg, store, tmp = fx
    path = _login(cfg, tmp, None)
    _run(cfg, store, tmp, at(25))
    assert [x.title for x in _login_notices(store)] == ["Hub login: login age unknown"]
    _login(cfg, tmp, None, checked="2026-11-26T03:00:00Z")
    _run(cfg, store, tmp, at(26))
    assert len(_login_notices(store)) == 1
    store.transition(_login_notices(store)[0].id, "done", by="owner", note="desk: seen")
    soon = json.dumps({"expires_at": "2026-11-28T00:00:00Z", "checked": "2026-12-03T00:00:00Z"})
    for day, text in enumerate(("not json", json.dumps([1]), json.dumps({"expires_at": "soon", "checked": "x"}),
                                soon + " " * 5000, json.dumps({"expires_at": "2026-11-28T00:00:00Z"})), start=27):
        path.write_text(text, encoding="utf-8")
        p = _plan(cfg, store, tmp, at(day))
        assert p.daily and [x["key"] for x in p.login if not x["key"].startswith("login:stale:")] == [], text[:20]
        _run(cfg, store, tmp, at(day))
    path.unlink()
    assert _plan(cfg, store, tmp, at(33)).login == []
    path.write_text(soon, encoding="utf-8")
    assert [x["title"] for x in _plan(cfg, store, tmp, at(34)).login] == ["Hub login has ended"]
    cfg.hubs = HubsConfig()                                   # off: never read
    assert proactive.plan(cfg, tmp / "state", _db(tmp), store, {}, at(35)).login == []


def test_worker_pushed_capped_per_hub_per_pass_the_rest_next_pass(fx):
    cfg, store, tmp = fx
    _hubs(cfg, tmp)
    cfg.waker.proactive.hub_event_wakes_per_hour = 100
    start = _heads(tmp)
    for n in range(7):
        _worker(store, branch=f"worker/nova/w{n}")
    p = _plan(cfg, store, tmp, at(25, 10, 0), start)
    assert [e["item"] for e in p.events["nova"]] == [f"worker/nova/w{n}@aaaaaaa" for n in range(5)]
    assert "  would hold 2 worker-pushed event(s) for hub nova for the next pass (at most 5 a pass)" in \
        proactive.describe(p, cfg)
    lines = _run(cfg, store, tmp, at(25, 10, 0), start)
    assert lines[-1] == "hub nova: 2 worker-pushed event(s) held for the next pass (at most 5 a pass)"
    assert len(_inbox(tmp)) == 5
    lines = _run(cfg, store, tmp, at(25, 10, 5))
    assert lines == ["hub nova: 2 event(s) written, rang (worker-pushed worker/nova/w5@aaaaaaa, worker-pushed "
                     "worker/nova/w6@aaaaaaa)"]
    assert _run(cfg, store, tmp, at(25, 10, 10)) == [] and len(_inbox(tmp)) == 7


def test_retry_overflow_drops_the_oldest_and_logs_it(fx, monkeypatch, caplog):
    # Phase 9 re-audit nit: events past RETRY_MAX were dropped silently
    import logging as _logging
    cfg, store, tmp = fx
    _hubs(cfg, tmp)
    cfg.waker.proactive.hub_event_wakes_per_hour = 100
    monkeypatch.setattr(proactive, "RETRY_MAX", 1)
    start = _heads(tmp)
    for n in range(7):
        _worker(store, branch=f"worker/nova/w{n}")
    with caplog.at_level(_logging.WARNING, logger="dragonos.waker"):
        _run(cfg, store, tmp, at(25, 10, 0), start)
    assert any("hub nova: 1 held event(s) dropped, oldest first, over the 1 kept" in r.getMessage()
               for r in caplog.records)
    lines = _run(cfg, store, tmp, at(25, 10, 5))
    assert lines == ["hub nova: 1 event(s) written, rang (worker-pushed worker/nova/w6@aaaaaaa)"]
