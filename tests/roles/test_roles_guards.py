"""Hubs build Phase 8: role text (the Opportunities and Monday cards, the streak notice) is untrusted like mail. It
never reaches an agent (the orchestrator's item tools, lanes and their read tools, investigate, the waker's pre-check
and NOW.md, Dragon's answer_card), the TV, the Morning brief, a push or the store's files; the sources are reserved.
Each test fails when its guard is removed."""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import threading

import pytest

from dragonos.config import Config, RolesConfig
from dragonos.maillinks import MAIL_SOURCES, UNTRUSTED_SOURCES, is_mail_source
from dragonos.roles import ROLE_SOURCES, importer
from dragonos.store.items import Item, Option
from dragonos.store.store import ROW_ONLY_SOURCES, Store

from .test_roles_cards import BUSINESSES, DAY, HUBS, MONDAY_FIXTURE_DIR, cto_reply, fixture, put

TITLE = "Add a how-to page for importing existing records"   # role text on the juniper card


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "store")
    yield s
    s.close()


@pytest.fixture
def filed(store, tmp_path):
    hubs = tmp_path / "hubs"
    put(hubs, fixture("growth-officer-juniper.json"))
    put(hubs, cto_reply("juniper"))
    state = tmp_path / "state"
    state.mkdir()
    importer.run(store, RolesConfig(enabled=True, hubs_dir=hubs, monday_dir=MONDAY_FIXTURE_DIR, state_dir=state,
                                    businesses=BUSINESSES),
                 today=DAY, hubs=HUBS)
    from dragonos.roles import record
    record.streak_notices(store, fixture("hit-rate.json"))
    items = [i for i in store.list_items() if i.source in ROLE_SOURCES]
    assert {i.source for i in items} == set(ROLE_SOURCES)
    return items


def test_role_sources_are_untrusted_row_only_and_off_the_mail_switch():
    assert ROLE_SOURCES <= UNTRUSTED_SOURCES and MAIL_SOURCES <= UNTRUSTED_SOURCES
    assert not ROLE_SOURCES & MAIL_SOURCES       # mail's switch-off (gmail_queue.close_all) never drops a role card
    assert all(is_mail_source(s) for s in ROLE_SOURCES)
    assert ROLE_SOURCES <= ROW_ONLY_SOURCES
    from dragonos.waker import precheck, proactive
    assert precheck.UNTRUSTED == UNTRUSTED_SOURCES   # the waker's own copy (it stays slim); Phase 9: + hub
    assert ROLE_SOURCES <= proactive.NO_PIN_SOURCES
    from dragonos.investigate.tools import PRIVATE_SOURCES
    assert ROLE_SOURCES <= set(PRIVATE_SOURCES)


def test_role_items_never_reach_the_store_files(store, filed):
    store.save(Item(id="X-1", kind="ask", state="needs-owner", title="control"))
    names = {p.name for p in store.items_dir.glob("*.md")}
    assert names == {"X-1.md"}


def test_lane_read_tools_and_orchestrator_never_see_role_items(store, filed):
    from dragonos.lanes.records import LaneStore
    from dragonos.lanes.storetools import LocalAccess
    from dragonos.orchestrator.tools import Changes, build_handlers
    local = LocalAccess(store, None)
    assert local.list_items() == []
    handlers = build_handlers(store, LaneStore(store), Config(store=store.root), Changes())
    assert json.loads(asyncio.run(handlers["list_items"]({}))["content"][0]["text"]) == []
    for it in filed:
        with pytest.raises(ValueError, match="no item"):
            local.get_item(it.id)
        got = asyncio.run(handlers["get_item"]({"id": it.id}))["content"][0]["text"]
        assert got.startswith("error:") and TITLE not in got


def test_no_lane_for_a_role_item(store, filed):
    from dragonos.lanes.errors import LaneError, refuse_mail
    for it in filed:
        with pytest.raises(LaneError):
            refuse_mail(store, it.id)


def test_investigate_never_reads_role_items(store, filed):
    from dragonos.investigate.tools import Tools
    tools = Tools(Config(store=store.root), store)
    assert all(tools.store_item(it.id) == "no such item" for it in filed)


def test_waker_precheck_and_now_md_skip_role_items(store, filed):
    from dragonos.waker import precheck
    from dragonos.waker.wake import _oldest_text
    store.transition("OPP-juniper-2026-W49", "done", by="owner", note="desk: 1-accept")
    scan = precheck.scan(store.root / "store.db", {}, ledger_dir=None, now=dt.datetime.now(dt.timezone.utc))
    assert not [ch for ch in scan.changes if ch.get("item") in {it.id for it in filed}]
    assert TITLE not in json.dumps(scan.changes)
    assert all(_oldest_text(it) == it.id for it in filed)


def test_tv_queue_and_morning_brief_never_hold_role_items(store, filed):
    from dragonos.brief import render_brief
    from dragonos.lanes.records import LaneStore
    from dragonos.desk.events import EventHub
    from dragonos.voice.engine import VoiceEngine
    from tests.voice.test_engine_screen import FakeClock
    store.save(Item(id="X-1", kind="ask", state="needs-owner", title="control", klass="other", source="ops",
                    options=[Option("yes", "Yes", True), Option("no", "No")]))
    hub = EventHub()
    engine = VoiceEngine(store, hub, Config(store=store.root).voice, desk_lock=threading.Lock(), clock=FakeClock(),
                         state_dir=store.root.parent / "state")
    try:
        engine.refresh()
        ids = [q.id for q in engine.visible("tv-1")]
        assert "X-1" in ids and not {it.id for it in filed} & set(ids)
    finally:
        engine.close()
        hub.close()
    text = render_brief(store, LaneStore(store), "2026-11-30")
    assert "control" in text
    assert TITLE not in text and "Opportunities" not in text and "Monday card" not in text


def test_role_cards_never_push(store, filed):
    from dragonos.push import decide
    needs = store.list_items(state="needs-owner")
    assert decide(needs, set(), quiet=False) is None
    store.save(Item(id="X-1", kind="ask", state="needs-owner", title="control", options=[Option("a", "A")]))
    got = decide(store.list_items(state="needs-owner"), set(), quiet=False)
    assert got.item_id == "X-1" and got.count == 3          # two role cards count; neither pushes


def test_dragon_answer_card_never_lists_role_items(store, filed):
    from dragonos.desk.dragon_routes import DragonRoutesMixin

    class Host(DragonRoutesMixin):
        def __init__(self, s):
            self.store = s
            self.session_records = type("R", (), {"list": lambda self: []})()

    assert Host(store)._dragon_cards() == []


@pytest.mark.parametrize("source", sorted(ROLE_SOURCES))
def test_role_sources_are_reserved(tmp_path, source):
    from dragonos.adapters.plugin import AdapterError, load_adapter
    from dragonos.config import AdapterSpec
    mod = f"roleclaim_{source.replace('-', '_')}"
    (tmp_path / f"{mod}.py").write_text(f"SOURCE = {source!r}\ndef import_items(store, options, *, by):\n"
                                        "    return {}\n", encoding="utf-8")
    with pytest.raises(AdapterError, match="reserved"):
        load_adapter(AdapterSpec(mod, tmp_path.as_posix(), {}))


def test_payloads_are_read_only_on_release_and_role_cards():
    from dragonos.cards import PAYLOAD_SOURCES, payload_text
    from dragonos.roles import CARD_SOURCES
    assert CARD_SOURCES <= PAYLOAD_SOURCES and "release" in PAYLOAD_SOURCES
    extra = {"payloads": {"a": "the option's own action"}}
    own = Item(id="X-1", kind="ask", state="needs-owner", title="t", body="body text", source="roles-monday",
               options=[Option("a", "A")], extra=dict(extra))
    other = Item(id="X-2", kind="ask", state="needs-owner", title="t", body="body text", source="hub",
                 options=[Option("a", "A")], extra=dict(extra))
    assert payload_text(own, "a") == "A: the option's own action"
    assert payload_text(other, "a") == "A: body text"
