"""Desk noise: the producers that filed them.

1. a reworded triage card about the same items rewrites the live card (dedupe on refs, not only the title hash);
2. a copy of a question that already waits on the owner (a decision-queue line, a ready PR) is refused, and a new
   needs-owner decision-queue item is not handed to the triage as ``new-item``;
3. a waker card with no refs ages out after ``waker.card_max_age_days`` without change;
4. one cap card (key ``cap``, rewritten), and alerts expire after ``alert_expire_days`` unless re-raised.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from dragonos import alerts
from dragonos import config as cfgmod
from dragonos.cli import expire_noise
from dragonos.store.items import Item, Option
from dragonos.store.store import Store
from dragonos.waker import SOURCE, cards
from dragonos.waker.triage import parse_answer
from dragonos.waker.wake import _act, wake

from tests.waker.test_waker_pr_guard import T0, Runner, _run, _waker_cards, env  # noqa: F401 - env is a fixture


def _queue(store: Store, n: int, state: str = "needs-owner") -> Item:
    it = Item(id=f"PLOT-{n}", kind="ask", state=state, title=f"Plot question {n}", source="decision-queue",
              options=[Option("yes", "Yes", recommended=True), Option("no", "No")])
    store.save(it)
    return it


def _routine(store: Store, n: int, state: str = "needs-owner") -> Item:
    it = Item(id=f"RTN-{n}", kind="flag", state=state, title=f"Tidepool alert {n}", source="box-routine")
    store.save(it)
    return it


def _ask(title: str, body: str = "", refs: list | None = None) -> dict:
    a = {"type": "card", "title": title, "body": body, "kind": "ask",
         "options": [{"id": "yes", "label": "Yes", "recommended": True}]}
    if refs is not None:
        a["refs"] = refs
    return a


def _live_waker(store: Store) -> list[Item]:
    return [it for it in store.list_items() if it.source == SOURCE and it.state in cards.LIVE]


# -- 1. dedupe on refs -----------------------------------------------------------------------------------------

def test_reworded_card_about_the_same_items_rewrites_the_live_card(env):
    cfg, store = env
    _routine(store, 6)
    _run(cfg, [_ask("Tidepool unhealthy: restart?", refs=["RTN-6"])], T0)
    _run(cfg, [_ask("Tidepool still unhealthy - restart it?", refs=["RTN-6"])], T0 + timedelta(minutes=5))
    (card,) = _waker_cards(store)
    assert card.title == "Tidepool still unhealthy - restart it?"
    assert card.extra["refs"] == ["RTN-6"]


def test_cards_about_different_items_stay_apart(env):
    cfg, store = env
    _routine(store, 6)
    _routine(store, 7)
    _run(cfg, [_ask("Restart Tidepool?", refs=["RTN-6"]), _ask("Rotate the key?", refs=["RTN-7"])], T0)
    assert len(_waker_cards(store)) == 2


# -- 2. copies of questions that already wait on the owner ----------------------------------------------------------

def test_card_copying_a_queue_question_is_refused(env):
    cfg, store = env
    _queue(store, 9)
    _run(cfg, [_ask("Decide the plot question?", refs=["PLOT-9"])], T0)
    assert _waker_cards(store) == []
    a = parse_answer(json.dumps({"summary": "s", "actions": [_ask("Decide it?", refs=["PLOT-9"])]}))["actions"][0]
    assert _act(cfg, store, None, None, a, T0, "2026-11-14", [], print) == \
        "card refused: PLOT-9 already waits on the owner (Decide it?)"


def test_card_naming_a_waiting_question_in_its_text_is_refused(env):
    cfg, store = env
    _queue(store, 10)
    _run(cfg, [_ask("PLOT-10 still waits: answer it?", "PLOT-10 asks which port.")], T0)
    assert _waker_cards(store) == []


def test_card_about_an_answered_queue_item_is_still_filed(env):
    cfg, store = env
    _queue(store, 11, state="open")
    _run(cfg, [_ask("Follow up on PLOT-11?", refs=["PLOT-11"])], T0)
    assert len(_waker_cards(store)) == 1


def test_new_queue_question_is_not_news_for_the_triage(env):
    cfg, store = env
    _queue(store, 12)
    lines: list[str] = []
    assert wake(cfg, runner=Runner({"summary": "s", "actions": []}), now=T0, out=lines.append) == 0
    assert lines[-1] == "waker: nothing new"
    store.save(Item(id="NOTE-1", kind="task", state="open", title="a new task", source="laptop"))
    lines.clear()
    assert wake(cfg, runner=Runner({"summary": "s", "actions": []}), now=T0 + timedelta(minutes=5),
                out=lines.append) == 0
    assert "woke" in lines[-1]


def test_triage_prompt_says_not_to_copy_waiting_questions():
    from dragonos.waker.triage import prompt_text
    text = prompt_text("triage.md", None)
    assert "already waits on the owner" in text


# -- 3. waker cards without refs age out ----------------------------------------------------------------------------

def test_card_without_refs_ages_out_after_n_days(env):
    _, store = env
    card = cards.upsert(store, "unreadable", title="Dragon waker: triage run failed", body="x")
    later = datetime.now(timezone.utc)
    assert cards.age_out(store, 7, later + timedelta(days=6)) == []
    lines = cards.age_out(store, 7, later + timedelta(days=8))
    assert lines == [f"card {card.id} dropped: no change in 7 days"]
    assert store.get(card.id).state == "dropped"
    assert any("aged out" in ln and "card_max_age_days" in ln for ln in store.ledger_for(card.id))


def test_age_rule_spares_cards_with_refs_the_pause_card_and_zero(env):
    _, store = env
    _routine(store, 6)
    with_refs = cards.upsert(store, "t:abc", title="about RTN-6", refs=["RTN-6"])
    paused = cards.upsert(store, "paused", title="Dragon waker paused", kind="ask",
                          options=[Option("resume", "Resume", recommended=True)])
    bare = cards.upsert(store, "unreadable", title="failed")
    much_later = datetime.now(timezone.utc) + timedelta(days=30)
    assert cards.age_out(store, 0, much_later) == []
    cards.age_out(store, 7, much_later)
    assert store.get(with_refs.id).state == "needs-owner"
    assert store.get(paused.id).state == "needs-owner"
    assert store.get(bare.id).state == "dropped"


# -- 4. one cap card; alerts expire --------------------------------------------------------------------------------

def test_cap_card_is_one_card_rewritten_across_days(env):
    cfg, store = env
    cfg.waker.max_per_hour = 1
    for day in range(2):
        start = T0 + timedelta(days=day)
        _run(cfg, [], start)                    # one wake: the hour cap is reached
        lines = _run(cfg, [], start + timedelta(minutes=1))
        assert "over the cap" in lines[-1]
    caps = [it for it in store.list_items() if it.source == SOURCE and str(it.extra.get("waker_key")).startswith("cap")]
    assert len(caps) == 1
    assert caps[0].extra["waker_key"] == "cap"


def test_alert_expires_after_n_days_unless_re_raised(tmp_path):
    store = Store(tmp_path / "store")
    old = _routine(store, 1)
    busy = _routine(store, 2)
    store.transition(busy.id, "in-progress", by="dragonos", note="investigate")
    ask = _queue(store, 1)
    now = datetime.now(timezone.utc)
    assert alerts.expire(store, 7, now + timedelta(days=6)) == []
    assert alerts.expire(store, 0, now + timedelta(days=30)) == []
    assert alerts.expire(store, 7, now + timedelta(days=8)) == [old.id]
    assert store.get(old.id).state == "dropped"
    assert any("expired" in ln and "alert_expire_days" in ln for ln in store.ledger_for(old.id))
    assert store.get(busy.id).state == "in-progress"
    assert store.get(ask.id).state == "needs-owner"


def test_expire_noise_uses_config_defaults(env):
    cfg, store = env
    _routine(store, 3)
    bare = cards.upsert(store, "unreadable", title="failed")
    later = datetime.now(timezone.utc) + timedelta(days=8)
    lines = expire_noise(store, cfg, later)
    assert store.get("RTN-3").state == "dropped"
    assert store.get(bare.id).state == "dropped"
    assert len(lines) == 2


# -- config ----------------------------------------------------------------------------------------------------

def _load(tmp_path, extra: str):
    p = tmp_path / "c.yml"
    p.write_text(f"store: {(tmp_path / 's').as_posix()}\n{extra}", encoding="utf-8")
    return cfgmod.load(p)


def test_config_defaults_and_keys(tmp_path):
    cfg = _load(tmp_path, "")
    assert (cfg.waker.card_max_age_days, cfg.alert_expire_days) == (7, 7)
    cfg = _load(tmp_path, "alert_expire_days: 0\nwaker:\n  card_max_age_days: 3\n")
    assert (cfg.waker.card_max_age_days, cfg.alert_expire_days) == (3, 0)
    with pytest.raises(ValueError):
        _load(tmp_path, "waker:\n  card_max_age_days: -1\n")
    with pytest.raises(ValueError):
        _load(tmp_path, "alert_expire_days: soon\n")


def test_config_round_trip_keeps_changed_keys_only(tmp_path):
    cfg = _load(tmp_path, "alert_expire_days: 3\nwaker:\n  card_max_age_days: 2\n")
    cfgmod.save(cfg, tmp_path / "out.yml")
    text = (tmp_path / "out.yml").read_text(encoding="utf-8")
    assert "alert_expire_days: 3" in text and "card_max_age_days: 2" in text
    cfgmod.save(_load(tmp_path, ""), tmp_path / "plain.yml")
    plain = (tmp_path / "plain.yml").read_text(encoding="utf-8")
    assert "alert_expire_days" not in plain and "card_max_age_days" not in plain
