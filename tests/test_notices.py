"""v0.14.5: dragonos.notices.is_notice (count and push only decisions)."""
from __future__ import annotations

from dragonos.notices import decisions, is_notice
from dragonos.store.items import Item, Option


def _flag(**kw) -> Item:
    base = dict(id="F-1", kind="flag", state="needs-owner", title="FYI",
                options=[Option("ok", "OK", recommended=True)])
    base.update(kw)
    return Item(**base)


def test_one_recommended_option_flag_is_a_notice():
    assert is_notice(_flag())


def test_not_notices():
    assert not is_notice(_flag(kind="ask"))
    assert not is_notice(_flag(state="open"))
    assert not is_notice(_flag(options=[]))
    assert not is_notice(_flag(options=[Option("ok", "OK")]))
    assert not is_notice(_flag(options=[Option("ok", "OK", recommended=True), Option("no", "No")]))
    assert not is_notice(_flag(major=True))
    assert not is_notice(_flag(source="brief"))
    assert not is_notice(_flag(klass="money"))   # a class not on VOICE_OK: card-only
    # review 0.14.5: a lone recommended free-text option is a question, as the page's recOption reads it
    assert not is_notice(_flag(options=[Option("_text", "Reply", recommended=True)]))


def test_card_only_predicate_is_the_shared_one():
    from dragonos.cards import card_only
    item = _flag(klass="money")
    assert card_only(item) and not is_notice(item)


def test_decisions_keeps_order():
    a, b, c = _flag(id="A"), Item(id="B", kind="ask", state="needs-owner", title="b"), _flag(id="C", major=True)
    assert [i.id for i in decisions([a, b, c])] == ["B", "C"]
