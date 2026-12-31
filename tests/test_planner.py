"""v0.18.0 planner (hubs spec §11): the derivation on a fixture store, one status at a time, its tie-breaks and as_of."""
from __future__ import annotations

import datetime as dt

import pytest

from dragonos import planner
from dragonos.store import store as storemod
from dragonos.store.items import Item, Option
from dragonos.store.projects import Project
from dragonos.store.store import Store

T0 = dt.datetime(2026, 11, 20, 12, 0, 0, tzinfo=dt.timezone.utc)


def _ts(t: dt.datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


class Clock:
    """The store's clock (``store._now``), set by hand."""

    def __init__(self, t: dt.datetime = T0):
        self.t = t

    def __call__(self) -> str:
        return _ts(self.t)


@pytest.fixture
def fx(tmp_path, monkeypatch):
    """A fixture store with three projects and the store's clock pinned (``fx.clock.t``)."""
    clock = Clock()
    monkeypatch.setattr(storemod, "_now", clock)
    store = Store(tmp_path / "store")
    store.save_project(Project(slug="alpha", path="/srv/repos/Alpha", name="Alpha"))
    store.save_project(Project(slug="beta", path="/srv/repos/beta-app", name="Beta",
                               paths={"laptop": "C:\\Users\\o\\BetaWin", "vps": "/srv/repos/beta-app"}))
    store.save_project(Project(slug="gamma", path="/srv/repos/gamma", name="Gamma"))
    store.clock = clock
    yield store
    store.close()


def _decision(store, iid, project, state="needs-owner"):
    store.save(Item(id=iid, kind="ask", state=state, title=iid, project=project,
                    options=[Option("yes", "Yes"), Option("no", "No")]))


def _notice(store, iid, project):
    store.save(Item(id=iid, kind="flag", state="needs-owner", title=iid, project=project,
                    options=[Option("ok", "OK", recommended=True)]))


def _rows(store, now, sessions=(), active_days=7):
    return {r["slug"]: r for r in planner.from_store(store, list(sessions), now, active_days=active_days)}


def _session(project, status="needs you", last_seen=T0):
    return {"host": "box", "session_id": "S", "project": project, "title": "", "status": status,
            "url": None, "last_seen": _ts(last_seen), "age_s": 0}


def test_stalled_when_nothing_recorded(fx):
    rows = _rows(fx, T0)
    assert {r["status"] for r in rows.values()} == {"stalled"}
    r = rows["alpha"]
    assert r["as_of"] is None and r["reason"] == "no merge or answered card recorded; commits not tracked"
    assert r["unknown"] == ["commit"] and r["sources"]["commit"] is None
    assert set(r) == {"slug", "name", "status", "reason", "as_of", "paused", "sources", "unknown", "cards",
                      "sessions"}


def test_waiting_on_open_decision_card_and_notices_excluded(fx):
    _notice(fx, "N-1", "alpha")
    assert _rows(fx, T0)["alpha"]["status"] == "stalled"   # a notice is not a decision
    fx.clock.t = T0 + dt.timedelta(hours=1)
    _decision(fx, "D-1", "alpha")
    r = _rows(fx, T0 + dt.timedelta(hours=2))["alpha"]
    assert (r["status"], r["reason"], r["cards"]) == ("waiting on you", "1 open card", 1)
    assert r["as_of"] == _ts(T0 + dt.timedelta(hours=1)) == r["sources"]["card"]
    _decision(fx, "D-2", "alpha", state="open")   # not needs-owner: not waiting
    _decision(fx, "D-3", "alpha", state="done")
    assert _rows(fx, T0)["alpha"]["cards"] == 1


def test_waiting_on_live_session_matched_by_basename(fx):
    # alpha by its path's basename, beta by a per-host path's basename (Windows form), gamma by slug
    rows = _rows(fx, T0, [_session("Alpha"), _session("betawin"), _session("gamma", status="running"),
                          _session("unrelated")])
    assert rows["alpha"]["status"] == rows["beta"]["status"] == "waiting on you"
    assert rows["alpha"]["reason"] == "a session needs you" and rows["alpha"]["sessions"] == 1
    assert rows["gamma"]["status"] == "stalled"   # a running session is not waiting on you
    assert _rows(fx, T0, [_session("beta-app")])["beta"]["status"] == "waiting on you"
    assert _rows(fx, T0, [_session("Beta")])["beta"]["status"] == "waiting on you"   # the name


def test_waiting_as_of_is_newest_of_card_and_session(fx):
    _decision(fx, "D-1", "alpha")   # T0
    later = T0 + dt.timedelta(minutes=30)
    r = _rows(fx, later, [_session("alpha", last_seen=later), _session("Alpha", last_seen=T0)])["alpha"]
    assert r["reason"] == "1 open card; 2 sessions need you"
    assert r["as_of"] == _ts(later) and r["sources"]["card"] == _ts(T0)


def test_active_on_answered_card_and_merge(fx):
    _decision(fx, "D-1", "alpha")
    fx.clock.t = T0 + dt.timedelta(hours=1)
    fx.transition("D-1", "done", by="owner", note="desk: yes", answer={"option_id": "yes", "text": ""},
                  expect_state="needs-owner")
    r = _rows(fx, T0 + dt.timedelta(days=1))["alpha"]
    assert (r["status"], r["reason"], r["as_of"]) == ("active", "card answered", _ts(T0 + dt.timedelta(hours=1)))
    # a merge (the GitHub adapter's ledger line) on a PR item of beta
    fx.save(Item(id="GH-beta-4@abc1234", kind="task", state="done", title="Merge #4?", project="beta",
                 source="github", klass="pr", extra={"github": {"repo": "o/beta", "number": 4, "head": "abc1234"}}))
    fx.clock.t = T0 + dt.timedelta(hours=2)
    fx.ledger("GH-beta-4@abc1234", by="adapter:github", note="github: merged abc1234def0")
    r = _rows(fx, T0 + dt.timedelta(days=1))["beta"]
    assert (r["status"], r["reason"], r["as_of"]) == ("active", "PR merged", _ts(T0 + dt.timedelta(hours=2)))
    assert r["sources"]["merge"] == r["as_of"] and r["sources"]["answer"] is None


def test_owner_rows_that_are_not_answers_do_not_count(fx):
    _decision(fx, "D-1", "alpha", state="open")
    fx.ledger("D-1", by="owner", note="extra: handoff")                     # not from needs-owner
    fx.transition("D-1", "dropped", by="dragonos", note="closed")           # not the owner
    fx.ledger_free("alpha", by="owner", note=planner.paused_note(False, "phone"))          # a resume is not activity
    assert _rows(fx, T0)["alpha"]["status"] == "stalled"


def test_active_days_edge(fx):
    _decision(fx, "D-1", "alpha")
    fx.transition("D-1", "done", by="owner", note="desk: yes", expect_state="needs-owner")   # at T0
    assert _rows(fx, T0 + dt.timedelta(days=7))["alpha"]["status"] == "active"   # exactly 7 days: still active
    r = _rows(fx, T0 + dt.timedelta(days=7, seconds=1))["alpha"]
    assert (r["status"], r["as_of"]) == ("stalled", _ts(T0))
    assert r["reason"] == "no merge or answered card in 7 d; commits not tracked"
    assert _rows(fx, T0 + dt.timedelta(days=2, seconds=1), active_days=2)["alpha"]["status"] == "stalled"
    assert _rows(fx, T0 + dt.timedelta(days=2), active_days=2)["alpha"]["status"] == "active"


def test_paused_wins_and_as_of_is_the_pause_line(fx):
    _decision(fx, "D-1", "alpha")
    p = fx.get_project("alpha")
    p.paused = True
    fx.save_project(p)
    fx.clock.t = T0 + dt.timedelta(hours=3)
    fx.ledger_free("alpha", by="owner", note=planner.paused_note(True, "desk"))
    r = _rows(fx, T0 + dt.timedelta(hours=4), [_session("alpha")])["alpha"]
    assert (r["status"], r["reason"], r["paused"]) == ("paused", "paused by you", True)
    assert r["as_of"] == _ts(T0 + dt.timedelta(hours=3)) == r["sources"]["paused"]
    assert r["cards"] == 1 and r["sessions"] == 1   # still counted, not deciding


def test_paused_by_hand_edit_has_no_as_of(fx):
    p = fx.get_project("gamma")
    p.paused = True
    fx.save_project(p)
    r = _rows(fx, T0)["gamma"]
    assert (r["status"], r["as_of"]) == ("paused", None)


def test_waiting_beats_active(fx):
    _decision(fx, "D-1", "alpha")
    fx.transition("D-1", "done", by="owner", note="desk: yes", expect_state="needs-owner")
    _decision(fx, "D-2", "alpha")
    r = _rows(fx, T0)["alpha"]
    assert r["status"] == "waiting on you" and r["sources"]["answer"] == _ts(T0)


def test_sort_order_waiting_stalled_active_paused(fx):
    fx.save_project(Project(slug="delta", path="/srv/repos/delta", name="delta"))
    _decision(fx, "D-1", "gamma")                                                     # gamma waiting
    _decision(fx, "D-2", "alpha")
    fx.transition("D-2", "done", by="owner", note="desk: yes", expect_state="needs-owner")   # alpha active
    p = fx.get_project("beta"); p.paused = True; fx.save_project(p)                    # beta paused
    rows = planner.from_store(fx, [], T0)
    assert [(r["slug"], r["status"]) for r in rows] == [
        ("gamma", "waiting on you"), ("delta", "stalled"), ("alpha", "active"), ("beta", "paused")]


def test_derive_is_pure_on_plain_inputs():
    projects = [Project(slug="a", path="/x/a", name="A")]
    items = [Item(id="I-1", kind="ask", state="done", title="t", project="a")]
    ledger = [{"ts": "2026-11-26T00:00:00Z", "key": "I-1", "by": "owner", "from_state": "needs-owner",
               "to_state": "done", "note": "phone: yes"},
              {"ts": "not a time", "key": "I-1", "by": "owner", "from_state": "needs-owner", "note": ""},
              {"ts": "2026-11-27T00:00:00Z", "key": "nobody", "by": "owner", "from_state": "needs-owner", "note": ""},
              "junk"]
    now = dt.datetime(2026, 11, 27, 12, 0, 0)   # naive: taken as UTC
    [row] = planner.derive(projects, items, ledger, [{"project": None, "status": "needs you"}], now)
    assert (row["status"], row["as_of"]) == ("active", "2026-11-26T00:00:00Z")


def test_not_activity_items_never_make_a_project_active(fx):
    """v0.18.0: Seen on the waker's stale notice (``extra.not_activity``) is not an answered card."""
    store = fx
    store.save(Item(id="DW-1", kind="flag", state="needs-owner", title="stale", project="alpha",
                    source="dragon-waker", options=[Option("seen", "Seen", recommended=True)],
                    extra={"not_activity": True}))
    store.transition("DW-1", "done", by="owner", note="desk: seen", answer={"option_id": "seen"})
    _notice(store, "N-1", "beta")
    store.transition("N-1", "done", by="owner", note="desk: ok", answer={"option_id": "ok"})
    # only the waker's own items may opt out: another source's not_activity is ignored
    store.save(Item(id="Q-9", kind="ask", state="needs-owner", title="q", project="gamma", source="decision-queue",
                    options=[Option("yes", "Yes", recommended=True)], extra={"not_activity": True}))
    store.transition("Q-9", "done", by="owner", note="desk: yes", answer={"option_id": "yes"})
    rows = _rows(store, T0 + dt.timedelta(hours=1))
    assert rows["alpha"]["status"] == planner.STALLED and rows["alpha"]["sources"]["answer"] is None
    assert rows["beta"]["status"] == planner.ACTIVE and rows["gamma"]["status"] == planner.ACTIVE


# -- audit fixes: what counts as an answer, a merge and a commit; cards and sessions mapped by path ----------------
def test_owner_note_or_extra_on_an_open_card_is_not_an_answer(fx):
    _notice(fx, "N-1", "alpha")
    fx.ledger("N-1", by="owner", note="a note on an unanswered notice")   # needs-owner -> needs-owner by owner
    _decision(fx, "D-1", "beta")
    fx.set_extra("D-1", {"handoff": {"next": "x"}}, by="owner")            # needs-owner -> needs-owner by owner
    fx.transition("D-1", "dropped", by="dragonos", note="dropped by an agent")
    rows = _rows(fx, T0)
    assert rows["alpha"]["status"] == "stalled" and rows["alpha"]["sources"]["answer"] is None
    assert rows["beta"]["status"] == "stalled" and rows["beta"]["sources"]["answer"] is None
    assert fx.ledger_latest(by="owner", from_state="needs-owner", moved=True) == []


def test_merge_needs_the_adapter_and_its_note(fx):
    fx.save(Item(id="GH-a-1@abc1234", kind="task", state="done", title="m", project="alpha", source="github"))
    fx.ledger("GH-a-1@abc1234", by="dragonos", note="github: merged? no")
    fx.ledger("GH-a-1@abc1234", by="dragonos", note="github: merged abc1234")      # not the adapter
    fx.ledger("GH-a-1@abc1234", by="adapter:github", note="github: merged abc1234 extra")   # not its note
    assert _rows(fx, T0)["alpha"]["status"] == "stalled"
    fx.ledger("GH-a-1@abc1234", by="adapter:github", note="github: merged outside DragonOS")
    assert _rows(fx, T0)["alpha"]["reason"] == "PR merged"


def test_commit_push_line_makes_active_and_known(fx):
    fx.ledger_free("alpha", by="adapter:github", note=planner.commit_note("o/alpha", _ts(T0 - dt.timedelta(days=1))))
    fx.ledger_free("beta", by="adapter:github", note=planner.commit_note("o/beta", _ts(T0 - dt.timedelta(days=30))))
    fx.ledger_free("gamma", by="dragonos", note=planner.commit_note("o/gamma", _ts(T0)))   # not the adapter
    rows = _rows(fx, T0)
    a = rows["alpha"]
    assert (a["status"], a["reason"], a["as_of"], a["unknown"]) == (
        "active", "commit pushed", _ts(T0 - dt.timedelta(days=1)), [])
    b = rows["beta"]
    assert (b["status"], b["reason"], b["unknown"]) == ("stalled", "no commit, merge or answered card in 7 d", [])
    assert rows["gamma"]["unknown"] == ["commit"] and rows["gamma"]["reason"].endswith("commits not tracked")


def test_bridge_card_maps_to_project_by_cwd(fx):
    def ask(iid, cwd):
        fx.save(Item(id=iid, kind="ask", state="needs-owner", title=iid, source="laptop",
                     options=[Option("allow", "Allow"), Option("deny", "Deny")], extra={"cwd": cwd}))
    ask("Q-1", "/srv/repos/Alpha/src/pkg")            # under alpha's path
    ask("Q-2", "c:\\users\\o\\betawin\\docs")         # under beta's laptop path (Windows, any case)
    ask("Q-3", "/home/o/wt/gamma-p4")                  # a worktree outside gamma's folder: the name's stem
    ask("Q-4", "/elsewhere/unrelated")
    rows = _rows(fx, T0)
    assert [rows[s]["cards"] for s in ("alpha", "beta", "gamma")] == [1, 1, 1]
    assert {r["status"] for r in rows.values()} == {"waiting on you"}


def test_names_and_worktree_suffixes():
    ps = [Project(slug="dragonos", path="/r/dragonos", name="DragonOS"),
          Project(slug="dragonos-web", path="/r/dragonos-web", name="DragonOS web"),
          Project(slug="ab", path="/r/ab", name="ab")]
    assert planner.slugs_for_name(ps, "DragonOS") == ["dragonos"]
    assert planner.slugs_for_name(ps, "dragonos-p4") == ["dragonos"]
    assert planner.slugs_for_name(ps, "dragonos-web_wt") == ["dragonos-web"]   # the longest stem wins
    assert planner.slugs_for_name(ps, "ab-x") == []                          # stems under 3 characters never match
    assert planner.slugs_for_name(ps, "dragonosx") == [] and planner.slugs_for_name(ps, "") == []
    assert planner.slugs_for_path(ps, "/r/dragonos-web/src") == ["dragonos-web"]   # deepest folder, not the stem
    assert planner.slugs_for_path(ps, "/wt/dragonos.2") == ["dragonos"]


def test_live_session_worktree_folder(fx):
    assert _rows(fx, T0, [_session("alpha-p4")])["alpha"]["status"] == "waiting on you"


def test_from_store_cache_follows_writes(fx):
    assert _rows(fx, T0)["alpha"]["status"] == "stalled"
    assert _rows(fx, T0)["alpha"]["status"] == "stalled"   # a cached read
    _decision(fx, "D-1", "alpha")
    assert _rows(fx, T0)["alpha"]["status"] == "waiting on you"
    fx.transition("D-1", "done", by="owner", note="desk: yes", expect_state="needs-owner")
    assert _rows(fx, T0)["alpha"]["status"] == "active"


def test_active_days_is_capped():
    projects = [Project(slug="a", path="/x/a", name="A")]
    items = [Item(id="I-1", kind="ask", state="done", title="t", project="a")]
    ledger = [{"ts": "2025-01-01T00:00:00Z", "key": "I-1", "by": "owner", "from_state": "needs-owner",
               "to_state": "done", "note": ""}]
    now = dt.datetime(2026, 11, 27, tzinfo=dt.timezone.utc)
    [row] = planner.derive(projects, items, ledger, [], now, active_days=10_000)
    assert row["status"] == "stalled" and "in 365 d" in row["reason"]
