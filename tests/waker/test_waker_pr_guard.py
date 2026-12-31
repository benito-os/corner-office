"""The waker does not file (or keep) a card about a GitHub PR whose adapter item is already done/dropped ."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from dragonos import config as cfgmod
from dragonos.config import WakerConfig
from dragonos.store.items import Item
from dragonos.store.store import Store
from dragonos.waker import SOURCE, cards
from dragonos.waker.state import Proc
from dragonos.waker.triage import parse_answer
from dragonos.waker.wake import _act, wake

T0 = datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)


def _gh(store: Store, repo: str, number: int, head: str, state: str, project: str | None = None) -> Item:
    name = repo.split("/", 1)[1]
    it = Item(id=f"GH-{name}-{number}@{head[:7]}", kind="task", state=state, title=f"Merge #{number}? x",
              source="github", project=project,
              extra={"tv_label": "GITHUB", "github": {"repo": repo, "number": number, "head": head}})
    store.save(it)
    return it


class Runner:
    def __init__(self, answer: dict):
        self.answer = answer

    def __call__(self, argv, *, input=None, cwd=None, env=None, timeout=None):
        return Proc(0, json.dumps({"is_error": False, "result": json.dumps(self.answer), "usage": {},
                                   "total_cost_usd": 0.0}))


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("DRAGONOS_CONFIG", str(tmp_path / "cfg" / "config.yml"))
    (tmp_path / "cfg").mkdir()
    (tmp_path / "cfg" / "config.yml").write_text(f"store: {(tmp_path / 'store').as_posix()}\n", encoding="utf-8")
    cfg = cfgmod.load(tmp_path / "cfg" / "config.yml")
    cfg.waker = WakerConfig(enabled=True, state_dir=tmp_path / "state", morning="")
    store = Store(tmp_path / "store")
    assert wake(cfg, runner=Runner({}), now=T0 - timedelta(minutes=5), out=lambda s: None) == 0   # baseline
    yield cfg, store
    store.close()


def _card(title: str, body: str = "", project: str | None = None) -> dict:
    return {"type": "card", "title": title, "body": body, "kind": "ask", "project": project,
            "options": [{"id": "yes", "label": "Yes", "recommended": True}]}


def _run(cfg, actions: list[dict], now) -> list[str]:
    lines: list[str] = []
    assert wake(cfg, runner=Runner({"summary": "s", "actions": actions}), now=now, out=lines.append,
                force=True) == 0
    return lines


def _waker_cards(store: Store) -> list[Item]:
    return [it for it in store.list_items() if it.source == SOURCE and it.extra.get("waker_key", "").startswith("t:")]


# -- finished_pr ------------------------------------------------------------------------------------------------

def test_finished_pr_matches_repo_and_number(env):
    _, store = env
    merged = _gh(store, "acme-labs/Tidepool", 31, "19166cbaaaa", "done")
    assert cards.finished_pr(store, "Merge Tidepool PR #31?").id == merged.id
    assert cards.finished_pr(store, "Merge it?", "see acme-labs/Tidepool#31").id == merged.id
    assert cards.finished_pr(store, "x", "see acme-labs/Tidepool#31") is None   # no merge/review ask
    assert cards.finished_pr(store, "Merge Tidepool PR #32?") is None        # another PR
    assert cards.finished_pr(store, "Merge OtherRepo PR #31?") is None          # another repo
    assert cards.finished_pr(store, "Merge PR #31?") is None                     # no repo named: not guessed
    assert cards.finished_pr(store, "Disk nearly full on the box") is None       # unrelated


def test_finished_pr_has_no_false_positives(env):
    """Review 0.14.4: a bare "#3", a follow-up about a merged PR, another named repo and an owner's "no" never match."""
    _, store = env
    _gh(store, "acme-labs/dragonos", 3, "aaaaaaa1111", "done", project="dragonos")
    _gh(store, "acme-labs/dragonos", 12, "bbbbbbb2222", "done", project="dragonos")
    _gh(store, "acme-labs/deploy-repo", 12, "ccccccc3333", "needs-owner", project="dragonos")
    assert cards.finished_pr(store, "Review dragonos plan step #3?", project="dragonos") is None
    assert cards.finished_pr(store, "dragonos PR #3 merged: tag v0.14.4?", project="dragonos") is None
    assert cards.finished_pr(store, "Merge deploy-repo PR #12?", project="dragonos") is None   # the named repo wins
    assert cards.finished_pr(store, "Merge dragonos PR #12?") is not None
    owner_no = _gh(store, "acme-labs/Tidepool", 50, "ddddddd4444", "dropped")
    owner_no.answer = {"option_id": "no"}
    store.save(owner_no)
    assert cards.finished_pr(store, "Merge Tidepool PR #50?") is None   # an owner "no": still open on GitHub
    _gh(store, "acme-labs/Tidepool", 51, "eeeeeee5555", "dropped")      # closed on GitHub (adapter)
    assert cards.finished_pr(store, "Merge Tidepool#51?") is not None


def test_finished_pr_by_project(env):
    _, store = env
    _gh(store, "acme-labs/Tidepool", 31, "19166cbaaaa", "dropped", project="tidepool")
    assert cards.finished_pr(store, "Merge PR #31?", project="tidepool") is not None
    assert cards.finished_pr(store, "Merge PR #31?", project="other") is None


def test_a_live_head_keeps_the_pr_open(env):
    _, store = env
    _gh(store, "acme-labs/Tidepool", 31, "aaaaaaa1111", "dropped")           # superseded head
    _gh(store, "acme-labs/Tidepool", 31, "bbbbbbb2222", "needs-owner")       # current head, open
    assert cards.finished_pr(store, "Merge Tidepool PR #31?") is None


# -- the wake --------------------------------------------------------------------------------------------------

def test_card_for_a_merged_pr_is_refused(env):
    cfg, store = env
    _gh(store, "acme-labs/Tidepool", 31, "19166cbaaaa", "done")
    lines = _run(cfg, [_card("Merge Tidepool PR #31?")], T0)
    assert "woke" in lines[-1]
    assert _waker_cards(store) == []
    line = _act(cfg, store, None, cfg.waker.state_dir, parse_answer(json.dumps(
        {"summary": "s", "actions": [_card("Merge Tidepool PR #31?")]}))["actions"][0], T0, "2026-11-14", [],
        print)
    assert line.startswith("card refused: GH-Tidepool-31@19166cb is already done")


def test_card_for_an_open_pr_and_unrelated_cards_are_filed(env):
    cfg, store = env
    _gh(store, "acme-labs/Tidepool", 31, "19166cbaaaa", "done")
    _gh(store, "acme-labs/Tidepool", 40, "cccccccdddd", "needs-owner")
    _run(cfg, [_card("Merge Tidepool PR #40?"), _card("Disk nearly full on the box")], T0)
    titles = sorted(it.title for it in _waker_cards(store))
    assert titles == ["Disk nearly full on the box", "Merge Tidepool PR #40?"]


def test_live_card_is_dropped_when_its_pr_merges(env):
    cfg, store = env
    pr = _gh(store, "acme-labs/Tidepool", 40, "cccccccdddd", "needs-owner")
    _run(cfg, [_card("Merge Tidepool PR #40?"), _card("Disk nearly full on the box")], T0)
    store.transition(pr.id, "done", by="adapter:github", note="github: merged outside DragonOS")
    _run(cfg, [], T0 + timedelta(minutes=5))
    by_title = {it.title: it for it in _waker_cards(store)}
    stale = by_title["Merge Tidepool PR #40?"]
    assert stale.state == "dropped"
    assert any(f"{pr.id} is already done" in ln for ln in store.ledger_for(stale.id))
    assert by_title["Disk nearly full on the box"].state == "needs-owner"


def test_work_on_a_card_for_a_finished_pr_is_refused(env):
    cfg, store = env
    pr = _gh(store, "acme-labs/Tidepool", 40, "cccccccdddd", "needs-owner")
    _run(cfg, [_card("Merge Tidepool PR #40?")], T0)
    (card,) = _waker_cards(store)
    store.transition(pr.id, "done", by="adapter:github", note="github: merged")
    lines = _run(cfg, [{"type": "work", "item": card.id, "plan": "merge", "note": "owner said yes"}],
                 T0 + timedelta(minutes=5))
    assert "woke" in lines[-1]
    assert store.get(card.id).state == "dropped"
    assert not [it for it in store.list_items() if it.source == SOURCE
                and str(it.extra.get("waker_key", "")).startswith("work:")]   # work.launch never ran
    line = _act(cfg, store, None, cfg.waker.state_dir,
                {"type": "work", "item": card.id, "plan": "merge", "note": "n"}, T0, "2026-11-14", [], print)
    assert line == f"work {card.id}: refused, {pr.id} is already done"
