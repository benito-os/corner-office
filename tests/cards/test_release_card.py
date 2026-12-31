"""Hubs Phase 6 in cards.py: the release face, ``extra.payloads``, stored cards ignored, VOICE_OK unchanged,
``text_options`` on the wire only for a release card."""
import datetime as dt

from dragonos import cards
from dragonos.release import build as rbuild
from dragonos.store.items import Item, Option
from tests.release import helpers as h

NOW = dt.datetime(2026, 11, 27, 12, tzinfo=dt.timezone.utc)


def _item():
    return rbuild.to_item(rbuild.build(h.facts(), h.app(), enabled=True, now=h.NOW, owner="acme-labs"))


def test_release_face_is_the_body():
    item = _item()
    j = cards.card_to_json(cards.card_for(item, project_name=None, now=NOW))
    assert j["face_details"] is True and j["details"] == "" and j["card_only"] is True
    assert j["text_options"] == ["changes"]
    assert [o["label"] for o in j["options"]] == ["Publish", "Hold", "Ask for changes"]


def test_stored_card_is_ignored_on_release_items():
    item = _item()
    item.extra["card"] = {"question": "Ship it now?", "why": "", "by": "owner",
                          "options": [{"id": "publish", "label": "Go"}, {"id": "hold", "label": "Hold"},
                                      {"id": "changes", "label": "Edit"}]}
    assert cards.stored_card_problem(item) == "stored cards are ignored on release items"
    card = cards.card_for(item, project_name=None, now=NOW)
    assert card.question == "Publish dragonos v0.18.0?" and card.by == "parser"


def test_voice_ok_unchanged_and_release_is_card_only():
    assert cards.VOICE_OK == frozenset({"code", "pr", "design", "mockup", "docs", "discussion"})
    assert cards.card_only_fields("approval", "release", False)


def test_extra_payloads_is_honoured_on_release_cards_only():
    item = Item(id="X-1", kind="ask", state="needs-owner", title="t", body="body text",
                options=[Option("yes", "Yes"), Option("no", "No")],
                extra={"proposed": "refund $900 to X", "payloads": {"yes": "nothing happens"}})
    assert cards.payload_text(item, "yes") == "Yes: refund $900 to X"   # a queue card's own proposal is shown
    assert cards.payload_text(item, "no") == "No: refund $900 to X"
    assert cards.payload_text(_item(), "hold") == "Hold: nothing is published; the card closes."


def test_other_cards_carry_no_text_options():
    item = Item(id="X-2", kind="ask", state="needs-owner", title="t", options=[Option("yes", "Yes")])
    assert "text_options" not in cards.card_to_json(cards.card_for(item, project_name=None, now=NOW))


def test_release_cards_pass_the_mail_filters():
    """Hubs 7b merged into 6: the mail exclusions are keyed on the mail sources only; a release card keeps its face."""
    from dragonos.maillinks import MAIL_SOURCES, is_mail_source
    from dragonos.waker import precheck
    item = _item()
    assert not is_mail_source(item.source) and item.source not in precheck.MAIL_SOURCES
    assert "release" not in MAIL_SOURCES
    j = cards.card_to_json(cards.card_for(item, project_name=None, now=NOW))
    assert j["text_options"] == ["changes"] and "read_only" not in j and j["face_details"] is True
