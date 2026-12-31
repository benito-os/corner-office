"""v0.14.5: a waker summary card closes once every store item it is about has closed ."""
from __future__ import annotations

import json
from datetime import timedelta

from dragonos.store.items import Item
from dragonos.store.store import Store
from dragonos.waker import SOURCE, cards
from dragonos.waker.triage import parse_answer
from dragonos.waker.wake import _act

from tests.waker.test_waker_pr_guard import T0, _run, _waker_cards, env  # noqa: F401 - env is a fixture


def _rtn(store: Store, n: int, state: str = "needs-owner") -> Item:
    it = Item(id=f"RTN-{n}", kind="flag", state=state, title=f"Tidepool alert {n}", source="routine")
    store.save(it)
    return it


def _card(title: str, body: str = "", refs: list | None = None) -> dict:
    a = {"type": "card", "title": title, "body": body, "kind": "flag",
         "options": [{"id": "seen", "label": "Seen", "recommended": True}]}
    if refs is not None:
        a["refs"] = refs
    return a


def _done(store: Store, *ids: str) -> None:
    for i in ids:
        store.transition(i, "done", by="adapter:routine", note="recovered")


# -- refs ------------------------------------------------------------------------------------------------------

def test_parse_answer_keeps_valid_refs_only():
    a = parse_answer(json.dumps({"summary": "s", "actions": [
        _card("x", refs=["RTN-6", "RTN-6", 7, "bad id with spaces"])]}))["actions"][0]
    assert a["refs"] == ["RTN-6"]
    assert parse_answer(json.dumps({"summary": "s", "actions": [_card("x")]}))["actions"][0]["refs"] == []
    assert parse_answer(json.dumps({"summary": "s", "actions": [_card("x", refs="RTN-6")]}))["actions"][0]["refs"] == []


def test_parse_refs_keeps_known_non_waker_items(env):
    _, store = env
    _rtn(store, 6)
    store.save(Item(id="DW-1", kind="flag", state="needs-owner", title="w", source=SOURCE))
    text = "RTN-6 failed; RTN-99 unknown; DW-1 is a card; RTN-6 again"
    assert cards.parse_refs(store, text) == ["RTN-6"]
    assert cards.parse_refs(store, "RTN-6", self_id="RTN-6") == []


def test_card_records_explicit_refs_else_parsed(env):
    cfg, store = env
    for n in (6, 7, 8, 9):
        _rtn(store, n)
    _run(cfg, [_card("Tidepool is unhealthy", "three checks failed", refs=["RTN-6", "RTN-7", "RTN-8"]),
               _card("Tidepool photo upload failed", "see RTN-9")], T0)
    by_title = {it.title: it for it in _waker_cards(store)}
    assert by_title["Tidepool is unhealthy"].extra["refs"] == ["RTN-6", "RTN-7", "RTN-8"]
    assert by_title["Tidepool photo upload failed"].extra["refs"] == ["RTN-9"]


# -- close_resolved_cards --------------------------------------------------------------------------------------

def test_card_closes_when_every_ref_closes(env):
    cfg, store = env
    for n in (6, 7, 8):
        _rtn(store, n)
    _run(cfg, [_card("Tidepool is unhealthy", refs=["RTN-6", "RTN-7", "RTN-8"])], T0)
    (card,) = _waker_cards(store)
    _done(store, "RTN-6", "RTN-7")
    assert cards.close_resolved_cards(store) == []        # RTN-8 still open
    store.transition("RTN-8", "dropped", by="owner")
    lines = _run(cfg, [], T0 + timedelta(minutes=5))
    assert "woke" in lines[-1]
    assert store.get(card.id).state == "done"
    assert any("underlying items closed: RTN-6, RTN-7, RTN-8" in ln for ln in store.ledger_for(card.id))


def test_old_card_without_refs_closes_from_its_text(env):
    """Cards filed before 0.14.5 have no extra.refs: the ids in title and body stand in."""
    _, store = env
    _rtn(store, 9)
    card = cards.upsert(store, "t:old", title="Tidepool photo upload failed", body="RTN-9 says the upload failed")
    card.extra.pop("refs", None)
    store.save(card)
    _done(store, "RTN-9")
    assert cards.close_resolved_cards(store) == [f"card {card.id} done: RTN-9 closed"]
    assert store.get(card.id).state == "done"


def test_unknown_or_no_refs_never_close(env):
    _, store = env
    a = cards.upsert(store, "t:a", title="Disk nearly full on the box")
    b = cards.upsert(store, "t:b", title="x", refs=["RTN-404"])
    assert cards.close_resolved_cards(store) == []
    assert store.get(a.id).state == store.get(b.id).state == "needs-owner"


def test_status_cards_are_read_for_ids_only_with_refs(env):
    """The waker's own fail/pause cards quote triage text: ids in it never close them."""
    _, store = env
    _rtn(store, 9, state="done")
    fail = cards.upsert(store, "fail", title="Dragon waker: triage run failed", body="excerpt mentions RTN-9")
    assert cards.close_resolved_cards(store) == []
    assert store.get(fail.id).state == "needs-owner"


def test_closed_summary_is_not_filed_again(env):
    cfg, store = env
    _rtn(store, 9)
    _run(cfg, [_card("Tidepool photo upload failed", "RTN-9", refs=["RTN-9"])], T0)
    (card,) = _waker_cards(store)
    _done(store, "RTN-9")
    _run(cfg, [_card("Tidepool photo upload failed", "RTN-9", refs=["RTN-9"])], T0 + timedelta(minutes=5))
    assert store.get(card.id).state == "done"
    assert [it.id for it in _waker_cards(store)] == [card.id]   # no new card for the same, closed alert
    line = _act(cfg, store, None, cfg.waker.state_dir, parse_answer(json.dumps(
        {"summary": "s", "actions": [_card("Tidepool photo upload failed", "see RTN-9")]}))["actions"][0],
        T0, "2026-11-14", [], print)
    assert line.startswith("card refused: RTN-9 already closed")


def test_decision_card_citing_a_closed_item_is_neither_refused_nor_closed(env):
    """Review 0.14.5: only an acknowledge-only flag is read for ids; an ask that mentions a finished item as context
    is a live decision."""
    cfg, store = env
    _rtn(store, 12)
    _done(store, "RTN-12")
    ask = {"type": "card", "title": "Deploy to prod?", "body": "RTN-12 is done and its PR merged.", "kind": "ask",
           "options": [{"id": "yes", "label": "Deploy", "recommended": True}, {"id": "no", "label": "Wait",
                                                                               "recommended": False}]}
    line = _act(cfg, store, None, cfg.waker.state_dir, parse_answer(json.dumps(
        {"summary": "s", "actions": [ask]}))["actions"][0], T0, "2026-11-14", [], print)
    assert line.startswith("card DW-")
    (card,) = [it for it in _waker_cards(store) if it.title == "Deploy to prod?"]
    assert cards.card_refs(store, card) == [] and cards.close_resolved_cards(store) == []
    assert store.get(card.id).state == "needs-owner"
