"""v0.14.1: the Morning brief card (dragonos.brief_card)."""
from __future__ import annotations

import datetime as _dt
import subprocess
import threading
from pathlib import Path

import pytest

from dragonos import brief_card as bc
from dragonos.brief import render_brief, write_brief
from dragonos.config import Config, WakerConfig, load, save
from dragonos.desk.answers import answer_item
from dragonos.lanes.records import LaneStore
from dragonos.store.items import Item
from dragonos.store.store import Store
from dragonos.sync import SyncCycle

NY = _dt.timezone(_dt.timedelta(hours=-5))


def _at(day: int, hour: int, minute: int = 0):
    return lambda: _dt.datetime(2026, 11, day, hour, minute, tzinfo=NY)


def _cards(store: Store) -> list[Item]:
    return bc.brief_cards(store)


def _ledger(tmp_path: Path, lines: list[str]) -> Path:
    root = tmp_path / "dragon-ledger"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "LEDGER.md").write_text("# Ledger\n\nAppend-only. Newest at the bottom.\n\n" + "\n".join(lines) + "\n",
                                    encoding="utf-8")
    return root


def _mc(store: Store, now, *, ledger_dir: Path | None = None, hour: int = 7) -> bc.MorningCard:
    cfg = Config(store=store.root, brief_hour=hour, brief_card=True, waker=WakerConfig(ledger_dir=ledger_dir))
    return bc.MorningCard(store, cfg, now=now)


def test_nothing_before_brief_hour(store_root):
    s = Store(store_root)
    _mc(s, _at(13, 6, 59)).tick()
    assert _cards(s) == [] and not (store_root / "briefs").exists()


def test_at_brief_hour_writes_the_brief_and_files_one_card(store_root):
    s = Store(store_root)
    s.save(Item(id="N-1", kind="ask", state="needs-owner", title="Pick a thing"))
    mc = _mc(s, _at(13, 7))
    mc.tick()
    mc.tick()   # idempotent
    assert (store_root / "briefs" / "2026-11-13.md").exists()
    [card] = _cards(s)
    assert card.id.startswith("MB-") and card.state == "needs-owner" and card.source == "brief"
    assert card.title == "Morning brief · 1 need you"
    assert card.body.splitlines()[0] == "1 need you · 0 done in 24 h · 0 watching"
    assert "## NEEDS YOU" in card.body and "N-1" in card.body and "# Brief" not in card.body
    assert "Dragon did" not in card.body   # no ledger clone: no section
    assert [o.id for o in card.options] == ["seen"] and card.extra["brief_date"] == "2026-11-13"


def test_uses_an_existing_brief_and_refreshes_on_rewrite(store_root):
    s = Store(store_root)
    lanes = LaneStore(s)
    write_brief(s, lanes, "2026-11-13", note="orchestrator words")
    mc = _mc(s, _at(13, 8))
    mc.tick()
    [card] = _cards(s)
    assert "orchestrator words" in card.body
    s.save(Item(id="N-2", kind="ask", state="needs-owner", title="Late arrival"))
    path = write_brief(s, lanes, "2026-11-13")
    import os
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))
    mc.tick()
    [card] = _cards(s)
    assert "N-2" in card.body and card.title == "Morning brief · 1 need you"


def test_next_day_replaces_yesterday_and_never_lists_itself(store_root):
    s = Store(store_root)
    _mc(s, _at(12, 7)).tick()
    [old] = _cards(s)
    _mc(s, _at(13, 7)).tick()
    cards = {c.extra["brief_date"]: c for c in _cards(s)}
    assert cards["2026-11-12"].state == "done" and cards["2026-11-13"].state == "needs-owner"
    assert len([c for c in cards.values() if c.state == "needs-owner"]) == 1
    today = (store_root / "briefs" / "2026-11-13.md").read_text(encoding="utf-8")
    assert old.id not in today and old.id not in cards["2026-11-13"].body
    assert old.id not in render_brief(s, LaneStore(s), "2026-11-13", redacted=True)


def test_answered_card_is_not_filed_again(store_root):
    s = Store(store_root)
    _mc(s, _at(13, 7)).tick()
    [card] = _cards(s)
    answer_item(s, None, card.id, "seen", "", "phone")
    _mc(s, _at(13, 9)).tick()   # a restart later the same day
    assert [(c.id, c.state) for c in _cards(s)] == [(card.id, "done")]


def test_dragon_did_section_from_the_ledger(store_root, tmp_path):
    s = Store(store_root)
    ledger = _ledger(tmp_path, [
        "- 2026-11-11T10:00:00Z wake new-item: too old",
        "- 2026-11-12T20:00:00Z wake pr: reviewed PR 12",
        "- 2026-11-13T11:30:00Z wake owner: filed DW-3",
        "- 2026-11-13 OWNER PREAPPROVE merge p1 DW-3",   # a date, not a stamp in the window
    ])
    _mc(s, _at(13, 7), ledger_dir=ledger).tick()
    [card] = _cards(s)
    assert card.body.splitlines()[0].endswith("· Dragon did 2")
    did = card.body.split("## Dragon did (24 h)\n\n", 1)[1]
    assert "reviewed PR 12" in did and "filed DW-3" in did and "too old" not in did


def test_empty_ledger_says_nothing(store_root, tmp_path):
    s = Store(store_root)
    _mc(s, _at(13, 7), ledger_dir=_ledger(tmp_path, [])).tick()
    [card] = _cards(s)
    assert card.body.rstrip().endswith("## Dragon did (24 h)\n\n- nothing")


def test_long_brief_is_cut():
    brief = "# Brief x\n\n## NEEDS YOU\n\n" + "\n".join(f"- N-{i} · p · " + "x" * 80 for i in range(200)) + "\n"
    title, body = bc.card_text(brief, None)
    assert len(body) <= bc.BODY_MAX and "/api/brief" in body and title == "Morning brief · 200 need you"


def test_tick_never_raises(store_root, caplog):
    s = Store(store_root)
    mc = _mc(s, lambda: (_ for _ in ()).throw(RuntimeError("clock broke")))
    mc.tick()
    mc.tick()
    assert sum("brief card failed" in r.message for r in caplog.records) == 1


def test_sync_cycle_runs_it_only_when_configured(store_root, monkeypatch):
    s = Store(store_root)
    calls = []
    monkeypatch.setattr(bc.MorningCard, "tick", lambda self: calls.append(1))
    SyncCycle(s, Config(store=store_root), threading.Lock()).store_tick()
    assert calls == []
    SyncCycle(s, Config(store=store_root, brief_card=True), threading.Lock()).store_tick()
    assert calls == [1]


def test_config_round_trip(tmp_path):
    path = tmp_path / "config.yml"
    path.write_text("store: /s\nbrief_card: true\n", encoding="utf-8")
    cfg = load(path)
    assert cfg.brief_card is True
    save(cfg, path)
    assert "brief_card: true" in path.read_text(encoding="utf-8")
    path.write_text("store: /s\nbrief_card: 1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="brief_card"):
        load(path)
    path.write_text("store: /s\n", encoding="utf-8")
    assert load(path).brief_card is False


def test_waker_precheck_ignores_brief_cards(store_root):
    from dragonos.waker import precheck
    s = Store(store_root)
    _mc(s, _at(13, 7)).tick()
    [card] = _cards(s)
    answer_item(s, None, card.id, "seen", "", "phone")
    scan = precheck.scan(store_root / "store.db", {}, ledger_dir=None,
                         now=_dt.datetime(2026, 11, 13, 12, tzinfo=_dt.timezone.utc))
    assert not any(card.id in str(ch) for ch in scan.changes)


def test_card_counts_decisions_and_appends_notices(store_root):
    """v0.14.5: "<n> need you" counts decisions; " · <k> notices" only when k > 0."""
    from dragonos.store.items import Option
    s = Store(store_root)
    s.save(Item(id="N-1", kind="ask", state="needs-owner", title="Pick a thing"))
    for n in (1, 2):
        s.save(Item(id=f"F-{n}", kind="flag", state="needs-owner", title=f"FYI {n}",
                    options=[Option(id="ok", label="OK", recommended=True)]))
    _mc(s, _at(13, 7)).tick()
    [card] = _cards(s)
    assert card.title == "Morning brief · 1 need you · 2 notices"
    assert card.body.splitlines()[0] == "1 need you · 2 notices · 0 done in 24 h · 0 watching"
    assert "## NOTICES" in card.body and "F-2" in card.body


def test_card_text_without_notices_section():
    brief = "# Brief x\n\n## NEEDS YOU\n\n- N-1 · p · t\n\n## NOTICES\n\n- nothing\n"
    title, body = bc.card_text(brief, None)
    assert title == "Morning brief · 1 need you" and "notices" not in body.splitlines()[0]


def test_card_counts_pinned_cards_as_need_you():
    """v0.18.0: the pinned section's lines count in "need you"."""
    brief = ("# Brief 2026-11-07\n\n## ON TOP: UNANSWERED\n\n- Q-1 · - · Old\n\n## NEEDS YOU\n\n- Q-2 · - · New\n\n"
             "## NOTICES\n\n- nothing\n\n## DONE\n\n- nothing\n\n## WATCHING\n\n- nothing\n\n## LANES\n\n- nothing\n")
    title, body = bc.card_text(brief, None)
    assert title == "Morning brief · 2 need you"
    assert body.index("ON TOP: UNANSWERED") < body.index("NEEDS YOU")
