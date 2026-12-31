"""v0.12.2 G2 over HTTP: ``POST /api/items/<id>/later`` sets an item aside on the calling device (phone and desk
sessions; item JSON carries ``later: true`` for that device only), and ``POST /api/bulk`` answers (held, one
server-minted group), sets aside or undoes a group in one call. The engine runs on a fake clock."""
from __future__ import annotations

import re
import threading

import pytest
import yaml

from dragonos.config import Config
from dragonos.desk.events import EventHub
from dragonos.desk.server import make_server
from dragonos.store.items import Item, Option
from dragonos.store.store import Store
from dragonos.voice.engine import VoiceEngine

from tests.voice.test_engine_screen import FakeClock

from .test_hold_api import Desk, call

PLAIN = ("S-1", "S-2", "S-3")
CARD_ONLY = ("C-1", "C-2")


@pytest.fixture
def desk(tmp_path):
    store = Store(tmp_path / "store")
    for iid in PLAIN:
        store.save(Item(id=iid, kind="ask", state="needs-owner", title=f"thing {iid}",
                        options=[Option("yes", "Yes", True), Option("no", "No")]))
    for iid in CARD_ONLY:
        store.save(Item(id=iid, kind="approval", state="needs-owner", title=f"pay {iid}", klass="money",
                        options=[Option("approve", "Approve", True), Option("skip", "Skip")]))
    store.save(Item(id="P-1", kind="ask", state="in-progress", title="working on it",
                    options=[Option("yes", "Yes", True)]))
    store.save(Item(id="N-1", kind="ask", state="needs-owner", title="no options", options=[]))
    cfg = Config(store=store.root, port=0)
    hub, lock, clock = EventHub(), threading.Lock(), FakeClock()
    hub.bind_bus(store.bus)
    state_dir = tmp_path / "state"
    engine = VoiceEngine(store, hub, cfg.voice, desk_lock=lock, clock=clock, state_dir=state_dir)
    server = make_server(store, cfg, engine=engine)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    d = Desk()
    d.base, d.store, d.server, d.engine, d.clock = f"http://{host}:{port}", store, server, engine, clock
    d.state_dir = state_dir
    try:
        yield d
    finally:
        server.shutdown()
        engine.close()
        hub.close()
        server.server_close()
        thread.join(timeout=5)
        store.close()


def later(d, iid: str, cookie: str, value: bool = True, updated: str | None = "") -> tuple[int, dict]:
    stamp = d.store.get(iid).updated if updated == "" else updated
    return call(d, f"/api/items/{iid}/later", {"later": value, "updated": stamp}, cookie)


def later_map(d, cookie: str) -> dict[str, bool]:
    status, items = call(d, "/api/items?state=needs-owner", cookie=cookie)
    assert status == 200
    return {i["id"]: i.get("later", False) for i in items}


def test_later_sets_and_clears_on_this_device(desk, login):
    phone = login(desk.server, "phone", name="phone-1")
    assert later(desk, "S-1", phone) == (200, {"later": True})
    assert later_map(desk, phone)["S-1"] is True
    other = login(desk.server, "phone", name="phone-2")
    assert "later" not in call(desk, "/api/items/S-1", cookie=other)[1]
    assert later_map(desk, other)["S-1"] is False
    desk_cookie = login(desk.server, "desk")
    assert later_map(desk, desk_cookie)["S-1"] is False
    assert "S-1" in [q.id for q in desk.engine.visible("tv-1")]
    saved = yaml.safe_load((desk.state_dir / "devices" / "phone-1.yml").read_text(encoding="utf-8"))
    assert saved == {"set_aside": {"S-1": desk.store.get("S-1").updated}}
    assert call(desk, "/api/items/S-1", cookie=phone)[1]["later"] is True
    assert later(desk, "S-1", phone, value=False) == (200, {"later": False})
    assert later_map(desk, phone)["S-1"] is False
    saved = yaml.safe_load((desk.state_dir / "devices" / "phone-1.yml").read_text(encoding="utf-8"))
    assert saved == {"set_aside": {}}


def test_later_is_per_device(desk, login):
    one = login(desk.server, "phone", name="phone-1")
    two = login(desk.server, "phone", name="phone-2")
    assert later(desk, "S-1", one)[0] == 200
    assert later(desk, "S-2", two)[0] == 200
    assert desk.engine.later_ids("phone-1") == {"S-1"}
    assert desk.engine.later_ids("phone-2") == {"S-2"}
    assert later(desk, "S-1", two, value=False) == (200, {"later": False})   # phone-2 clears only its own
    assert desk.engine.later_ids("phone-1") == {"S-1"}
    m1, m2 = later_map(desk, one), later_map(desk, two)
    assert (m1["S-1"], m1["S-2"], m2["S-1"], m2["S-2"]) == (True, False, False, True)


def test_later_not_waiting_409(desk, login):
    phone = login(desk.server, "phone", name="phone-1")
    status, body = later(desk, "P-1", phone)
    assert status == 409 and body["error"] == "not waiting"
    assert desk.engine.later_ids("phone-1") == set()
    assert later(desk, "NOPE-1", phone, updated=None)[0] == 404


def test_later_not_in_queue_409(desk, login):
    """An ``options: []`` needs-owner item is not in the engine queue; a Later would not stick (T2-d)."""
    phone = login(desk.server, "phone", name="phone-1")
    status, body = later(desk, "N-1", phone)
    assert status == 409 and body["error"] == "not waiting"
    items = [{"id": i, "updated": desk.store.get(i).updated} for i in ("S-1", "N-1")]
    status, body = call(desk, "/api/bulk", {"action": "later", "items": items, "later": True}, phone)
    assert status == 200 and body["results"] == [{"id": "S-1", "ok": True},
                                                  {"id": "N-1", "ok": False, "error": "not waiting"}]
    assert desk.engine.later_ids("phone-1") == {"S-1"}


def test_later_stale_409(desk, login):
    phone = login(desk.server, "phone", name="phone-1")
    status, body = later(desk, "S-1", phone, updated="2000-01-01T00:00:00Z")
    assert status == 409 and body["error"] == "stale"
    assert desk.engine.later_ids("phone-1") == set()


def test_later_card_only_allowed(desk, login):
    phone = login(desk.server, "phone", name="phone-1")
    assert later(desk, "C-1", phone) == (200, {"later": True})
    assert desk.engine.later_ids("phone-1") == {"C-1"}


def test_later_bad_bodies_400(desk, login):
    phone = login(desk.server, "phone", name="phone-1")
    assert call(desk, "/api/items/S-1/later", {"later": "yes"}, phone)[0] == 400
    assert call(desk, "/api/items/S-1/later", {"later": True, "updated": 5}, phone)[0] == 400


def test_later_tv_session_403(desk, login):
    tv = login(desk.server, "tv")
    assert later(desk, "S-1", tv)[0] == 403


def _bulk_answer(d, ids, cookie):
    items = [{"id": i, "option_id": "approve" if i.startswith("C-") else "yes",
              "updated": d.store.get(i).updated} for i in ids]
    return call(d, "/api/bulk", {"action": "answer", "items": items}, cookie)


def test_bulk_answer_holds_plain_refuses_card_only(desk, login):
    phone = login(desk.server, "phone", name="phone-1")
    status, body = _bulk_answer(desk, [*PLAIN, *CARD_ONLY], phone)
    assert status == 200, body
    assert re.fullmatch(r"[0-9a-f]{12}", body["group"])
    assert body["ms"] == 20000
    assert body["results"] == [{"id": i, "ok": True} for i in PLAIN] + [
        {"id": i, "ok": False, "error": "card-only"} for i in CARD_ONLY]
    info = desk.engine.held_info("phone-1")
    assert set(info) == set(PLAIN)
    assert all(v["group"] == body["group"] and v["mine"] for v in info.values())
    for i in (*PLAIN, *CARD_ONLY):
        assert desk.store.get(i).state == "needs-owner"
    desk.clock.now += 20
    desk.engine.tick()
    assert [desk.store.get(i).state for i in PLAIN] == ["done"] * 3
    assert [desk.store.get(i).state for i in CARD_ONLY] == ["needs-owner"] * 2


def test_bulk_answer_unexpected_error_is_per_item(desk, login, monkeypatch, caplog):
    """Fix wave 5: an unexpected error on one item does not abort the loop (the earlier holds would be stranded
    with no group sent back): that item reads ``internal``, the rest go on, the reply is still 200."""
    real = desk.engine.hold_answer

    def flaky(device, via, iid, *rest):
        if iid == "S-2":
            raise RuntimeError("boom")
        return real(device, via, iid, *rest)

    monkeypatch.setattr(desk.engine, "hold_answer", flaky)
    phone = login(desk.server, "phone", name="phone-1")
    with caplog.at_level("ERROR", logger="dragonos.desk"):
        status, body = _bulk_answer(desk, PLAIN, phone)
    assert status == 200, body
    assert body["results"] == [{"id": "S-1", "ok": True}, {"id": "S-2", "ok": False, "error": "internal"},
                               {"id": "S-3", "ok": True}]
    assert set(desk.engine.held_info("phone-1")) == {"S-1", "S-3"}
    assert any("S-2" in r.getMessage() for r in caplog.records)
    assert call(desk, "/api/bulk", {"action": "undo", "group": body["group"]}, phone)[1]["undone"] in (
        ["S-1", "S-3"], ["S-3", "S-1"])


def test_bulk_undo_by_group(desk, login):
    phone = login(desk.server, "phone", name="phone-1")
    group = _bulk_answer(desk, PLAIN, phone)[1]["group"]
    other = login(desk.server, "phone", name="phone-2")
    assert call(desk, "/api/bulk", {"action": "undo", "group": group}, other) == (
        200, {"undone": [], "late": [], "changed": []})   # another device takes nothing
    status, body = call(desk, "/api/bulk", {"action": "undo", "group": group}, phone)
    assert status == 200 and sorted(body["undone"]) == list(PLAIN) and body["late"] == []
    assert desk.engine.held_info("phone-1") == {}
    group = _bulk_answer(desk, PLAIN, phone)[1]["group"]
    desk.clock.now += 20
    status, body = call(desk, "/api/bulk", {"action": "undo", "group": group}, phone)
    assert status == 200 and body["undone"] == [] and sorted(body["late"]) == list(PLAIN)
    desk.engine.tick()
    assert [desk.store.get(i).state for i in PLAIN] == ["done"] * 3


def test_bulk_undo_after_a_card_answer_reports_changed(desk, login):
    """Re-review 1: bulk Undo re-reads each held item under the desk lock, as single Undo does. An item answered
    on its card inside the window has its hold dropped and is reported in ``changed``; its answer stands."""
    phone = login(desk.server, "phone", name="phone-1")
    group = _bulk_answer(desk, PLAIN, phone)[1]["group"]
    desk_cookie = login(desk.server, "desk")
    status, body = call(desk, "/api/items/S-2/answer",
                        {"option_id": "no", "text": "", "updated": desk.store.get("S-2").updated}, desk_cookie)
    assert status == 200, body
    assert desk.store.get("S-2").state == "done"
    status, body = call(desk, "/api/bulk", {"action": "undo", "group": group}, phone)
    assert status == 200, body
    assert sorted(body["undone"]) == ["S-1", "S-3"] and body["changed"] == ["S-2"] and body["late"] == []
    assert desk.engine.held_info("phone-1") == {}
    desk.clock.now += 30
    desk.engine.tick()
    assert desk.store.get("S-2").state == "done"
    assert desk.store.get("S-2").answer["option_id"] == "no"
    assert [desk.store.get(i).state for i in ("S-1", "S-3")] == ["needs-owner"] * 2


def test_bulk_limits(desk, login):
    phone = login(desk.server, "phone", name="phone-1")
    one = {"id": "S-1", "option_id": "yes"}
    assert call(desk, "/api/bulk", {"action": "answer", "items": []}, phone)[0] == 400
    assert call(desk, "/api/bulk", {"action": "answer", "items": [one] * 51}, phone)[0] == 400
    assert call(desk, "/api/bulk", {"action": "later", "items": [], "later": True}, phone)[0] == 400
    assert call(desk, "/api/bulk", {"action": "nope", "items": [one]}, phone)[0] == 400
    assert call(desk, "/api/bulk", {"action": "answer", "items": [{"id": "S-1"}]}, phone)[0] == 400
    assert call(desk, "/api/bulk", {"action": "answer", "items": "S-1"}, phone)[0] == 400
    assert call(desk, "/api/bulk", {"action": "undo"}, phone)[0] == 400
    assert call(desk, "/api/bulk", {"action": "later", "items": [{"id": "S-1"}], "later": "x"}, phone)[0] == 400
    assert desk.engine.held_info("phone-1") == {}
    assert desk.engine.later_ids("phone-1") == set()


def test_bulk_answer_fifty_is_fine(desk, login):
    phone = login(desk.server, "phone", name="phone-1")
    items = [{"id": "S-1", "option_id": "yes"}] * 50
    status, body = call(desk, "/api/bulk", {"action": "answer", "items": items}, phone)
    assert status == 200 and len(body["results"]) == 50 and all(r["ok"] for r in body["results"])


def test_bulk_later_per_item(desk, login):
    phone = login(desk.server, "phone", name="phone-1")
    items = [{"id": i, "updated": desk.store.get(i).updated} for i in ("S-1", "P-1", "C-1")]
    status, body = call(desk, "/api/bulk", {"action": "later", "items": items, "later": True}, phone)
    assert status == 200, body
    assert body["results"] == [{"id": "S-1", "ok": True}, {"id": "P-1", "ok": False, "error": "not waiting"},
                               {"id": "C-1", "ok": True}]
    assert desk.engine.later_ids("phone-1") == {"S-1", "C-1"}
    status, body = call(desk, "/api/bulk", {"action": "later", "items": items[:1], "later": False}, phone)
    assert body["results"] == [{"id": "S-1", "ok": True}]
    assert desk.engine.later_ids("phone-1") == {"C-1"}


def test_bulk_tv_session_403(desk, login):
    tv = login(desk.server, "tv")
    assert _bulk_answer(desk, PLAIN, tv)[0] == 403
    assert desk.engine.held_info("tv") == {}
