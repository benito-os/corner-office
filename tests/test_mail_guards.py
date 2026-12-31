"""Hubs build Phase 7b audit fixes: mail text (gmail-queue, mail-brief) never reaches an agent, a lane, the TV or the
store's files; the brief and queue imports' edge cases (future date, older brief, Seen, one key per date, symlinks,
dropped lines, switched off); reserved sources; the vendored checkers' snapshot. Each test fails when its guard is
removed. No network, no git."""
from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
import shutil
import sys
import threading
from pathlib import Path

import pytest

from dragonos import mail_brief
from dragonos.adapters import gmail_queue
from dragonos.config import Config, MailConfig, ProactiveConfig, WakerConfig
from dragonos.maillinks import MAIL_SOURCES
from dragonos.store.items import Item, Option
from dragonos.store.store import ROW_ONLY_SOURCES, Store
from dragonos.sync import run_import

from tests.test_mail import BRIEF, THREAD, g_line, queue_text, rules_text

TODAY = "2026-12-05"
G_TITLE = "Weekly deals from Northwind Outfitters"


@pytest.fixture(autouse=True)
def local_today(monkeypatch):
    monkeypatch.setattr(mail_brief, "_today", lambda: TODAY)


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "store")
    yield s
    s.close()


@pytest.fixture
def repo(tmp_path) -> Path:
    root = tmp_path / "mail-routine"
    (root / "gmail").mkdir(parents=True)
    (root / "logs" / "gmail").mkdir(parents=True)
    (root / "gmail" / "decision-queue.md").write_text(queue_text([g_line()]), encoding="utf-8", newline="\n")
    (root / "gmail" / "rules.md").write_text(rules_text(("G-140", "K7Q2")), encoding="utf-8", newline="\n")
    shutil.copy(BRIEF, root / "logs" / "gmail" / "brief-2026-12-01.json")
    return root


def cfg_for(store: Store, repo: Path, **kw) -> Config:
    return Config(store=store.root, mail=MailConfig(enabled=True, repo_dir=repo, **kw))


def imported(store: Store, repo: Path) -> tuple[Item, Item]:
    run_import(store, cfg_for(store, repo))
    [g] = [i for i in store.list_items() if i.source == gmail_queue.SOURCE]
    [m] = mail_brief.notices(store)
    return g, m


def brief_json(date: str, **changes) -> str:
    data = json.loads(BRIEF.read_text(encoding="utf-8"))
    data["date"] = date
    data.update(changes)
    return json.dumps(data)


# -- row-only: no items/<id>.md, nothing committed with the store -----------------------------------------------------
def test_mail_items_are_row_only(store, repo):
    assert MAIL_SOURCES <= ROW_ONLY_SOURCES
    g, m = imported(store, repo)
    store.save(Item(id="X-1", kind="ask", state="needs-owner", title="control"))
    names = {p.name for p in store.items_dir.glob("*.md")}
    assert "X-1.md" in names
    assert f"{g.id}.md" not in names and f"{m.id}.md" not in names
    assert G_TITLE not in "".join(p.read_text(encoding="utf-8") for p in store.items_dir.glob("*.md"))


# -- agents: lane and session read tools, orchestrator, investigate, waker ----------------------------------------------
def test_lane_read_tools_never_see_mail(store, repo):
    from dragonos.lanes.storetools import HttpAccess, LocalAccess
    g, m = imported(store, repo)
    store.save(Item(id="X-1", kind="ask", state="needs-owner", title="control"))
    local = LocalAccess(store, None)
    assert [r["id"] for r in local.list_items()] == ["X-1"]
    for iid in (g.id, m.id):
        with pytest.raises(ValueError, match="no item"):
            local.get_item(iid)
    with pytest.raises(ValueError):
        local.read_ledger(g.id)

    class Client:   # what serve's /api/items would send a host if it did not filter
        def items(self, **_):
            return [{"id": g.id, "source": "gmail-queue", "title": G_TITLE},
                    {"id": m.id, "source": "mail-brief", "title": m.title}, {"id": "X-1", "source": None, "title": "c"}]

        def item(self, iid):
            return {"id": iid, "source": "gmail-queue" if iid == g.id else "mail-brief", "title": G_TITLE}

        def ledger(self, *a, **k):
            return []

    http = HttpAccess(Client())
    assert [r["id"] for r in http.list_items()] == ["X-1"]
    for iid in (g.id, m.id):
        with pytest.raises(ValueError, match="no item"):
            http.get_item(iid)


def test_orchestrator_never_sees_mail(store, repo):
    from dragonos.lanes.records import LaneStore
    from dragonos.orchestrator.tools import Changes, build_handlers
    g, m = imported(store, repo)
    handlers = build_handlers(store, LaneStore(store), Config(store=store.root), Changes())
    assert json.loads(asyncio.run(handlers["list_items"]({}))["content"][0]["text"]) == []
    for iid in (g.id, m.id):
        got = asyncio.run(handlers["get_item"]({"id": iid}))["content"][0]["text"]
        assert got.startswith("error:") and G_TITLE not in got


def test_investigate_never_reads_mail(store, repo):
    from dragonos.investigate.tools import Tools
    g, m = imported(store, repo)
    store.save(Item(id="X-1", kind="ask", state="needs-owner", title="control"))
    tools = Tools(Config(store=store.root), store)
    assert "control" in tools.store_item("X-1")
    assert tools.store_item(g.id) == "no such item" and tools.store_item(m.id) == "no such item"


def test_waker_precheck_skips_mail_changes(store, repo):
    from dragonos.waker import precheck
    g, m = imported(store, repo)
    store.save(Item(id="X-1", kind="ask", state="needs-owner", title="control", options=[Option("ok", "OK", True)]))
    store.transition(m.id, "done", by="owner", note="desk: seen")
    store.transition("X-1", "done", by="owner", note="desk: ok")
    scan = precheck.scan(store.root / "store.db", {}, ledger_dir=None, now=dt.datetime.now(dt.timezone.utc))
    keys = [(c["why"], c["item"]) for c in scan.changes]
    assert ("owner", "X-1") in keys and ("new-item", "X-1") in keys
    assert not [k for k in keys if k[1] in (g.id, m.id)]
    assert G_TITLE not in json.dumps(scan.changes)


def test_waker_now_md_names_a_mail_item_by_id_only(store, repo):
    from dragonos.waker.wake import _oldest_text
    g, _ = imported(store, repo)
    assert _oldest_text(g) == g.id
    assert _oldest_text(Item(id="X-1", kind="ask", state="needs-owner", title="control")) == "X-1: control"


def test_proactive_never_pins_a_gmail_question(store, repo):
    from dragonos.waker import proactive
    g, _ = imported(store, repo)
    store.save(Item(id="X-1", kind="ask", state="needs-owner", title="control", options=[Option("yes", "Yes", True)]))
    cfg = Config(store=store.root, waker=WakerConfig(enabled=True, proactive=ProactiveConfig(enabled=True)))
    p = proactive.Plan()
    later = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=30)
    proactive._plan_cards(cfg, store, store.root / "store.db", later, {}, p)
    assert [x["item"] for x in p.pin] == ["X-1"]


def test_tv_queue_never_holds_mail(store, repo):
    from dragonos.desk.events import EventHub
    from dragonos.voice.engine import VoiceEngine
    from tests.voice.test_engine_screen import FakeClock
    g, m = imported(store, repo)
    store.save(Item(id="X-1", kind="ask", state="needs-owner", title="control", klass="other", source="ops",
                    options=[Option("yes", "Yes", True), Option("no", "No")]))
    hub = EventHub()
    engine = VoiceEngine(store, hub, Config(store=store.root).voice, desk_lock=threading.Lock(), clock=FakeClock(),
                         state_dir=store.root.parent / "state")
    try:
        engine.refresh()
        ids = [q.id for q in engine.visible("tv-1")]
        assert "X-1" in ids and g.id not in ids and m.id not in ids
        from dragonos.desk.answers import AnswerError
        with pytest.raises(AnswerError) as e:
            engine.hold_answer("phone-1", "phone", g.id, "archive", None)
        assert e.value.status == 409 and e.value.body["error"] == "read-only"
        with pytest.raises(AnswerError) as e:
            engine.set_later("phone-1", g.id, None, True)
        assert e.value.status == 409 and e.value.body["error"] == "read-only"
    finally:
        engine.close()
        hub.close()


def test_placement_never_parses_mail_text(store):
    from dragonos.placement import effective_needs
    from surfaces import OWNER
    word, rules = next((w, r) for w, r in OWNER.needs_rules if r)
    text = rules[0].replace("\\b", "").replace("(?i)", "").strip("^$")
    plain = Item(id="X-1", kind="ask", state="needs-owner", title=text)
    assert word in effective_needs(plain, OWNER), (word, text)
    for source in MAIL_SOURCES:
        assert effective_needs(Item(id="G-1", kind="ask", state="needs-owner", title=text, source=source), OWNER) == []


# -- the brief import --------------------------------------------------------------------------------------------------
def test_brief_dated_after_tomorrow_is_skipped(store, repo):
    (repo / "logs" / "gmail" / "brief-2026-12-08.json").write_text(brief_json("2026-12-08"), encoding="utf-8", newline="\n")
    report = run_import(store, cfg_for(store, repo))
    assert [n.extra["mail_brief_date"] for n in mail_brief.notices(store)] == ["2026-12-01"]
    assert "error: mail: logs/gmail/brief-2026-12-08.json: skipped, dated more than a day after today (2026-12-05)" \
        in report.adapter_lines


def test_an_older_brief_is_never_filed_after_a_newer_one(store, repo):
    (repo / "logs" / "gmail" / "brief-2026-12-02.json").write_text(brief_json("2026-12-02"), encoding="utf-8", newline="\n")
    run_import(store, cfg_for(store, repo))
    assert [n.extra["mail_brief_date"] for n in mail_brief.notices(store)] == ["2026-12-02"]
    (repo / "logs" / "gmail" / "brief-2026-12-02.json").write_text(brief_json("2026-12-02", version=2),
                                                                     encoding="utf-8", newline="\n")   # now fails the checker
    report = run_import(store, cfg_for(store, repo))
    assert [n.extra["mail_brief_date"] for n in mail_brief.notices(store)] == ["2026-12-02"]
    assert any("brief-2026-12-02.json: skipped, fails the brief checker" in ln for ln in report.adapter_lines)


def test_seen_is_final_even_when_the_brief_is_rewritten(store, repo):
    from dragonos.desk.answers import answer_item
    _, m = imported(store, repo)
    answer_item(store, None, m.id, "seen", "", "desk")
    data = json.loads(BRIEF.read_text(encoding="utf-8"))
    data["counts"]["archived"] = 12
    (repo / "logs" / "gmail" / "brief-2026-12-01.json").write_text(json.dumps(data), encoding="utf-8", newline="\n")
    report = run_import(store, cfg_for(store, repo))
    assert "mail brief: new 0 updated 0 closed 0" in report.adapter_lines
    again = store.get(m.id)
    assert again.state == "done" and again.extra["mail_brief"]["counts"]["archived"] == 9


def test_one_notice_per_date_across_two_importers(store, repo):
    other = Store(store.root)   # dragonos import beside serve: a second connection on the same store
    try:
        run_import(store, cfg_for(store, repo))
        run_import(other, cfg_for(other, repo))
        assert [n.id for n in mail_brief.notices(store)] == ["MAIL-2026-12-01"]
    finally:
        other.close()


def test_brief_error_lines_never_echo_brief_text(store, repo):
    data = json.loads(brief_json("2026-12-02"))
    data["sections"]["bogus-Secret-Section"] = []
    data["sections"]["receipts"][0]["thread_url"] = "https://evil.example/x"
    (repo / "logs" / "gmail" / "brief-2026-12-02.json").write_text(json.dumps(data), encoding="utf-8", newline="\n")
    report = run_import(store, cfg_for(store, repo))
    joined = "\n".join(report.adapter_lines)
    assert "brief-2026-12-02.json: skipped, fails the brief checker (2 problems" in joined
    assert "Secret" not in joined and "evil" not in joined


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
def test_symlinks_out_of_the_clone_are_never_read(store, repo, tmp_path):
    outside = tmp_path / "outside"
    (outside / "gmail").mkdir(parents=True)
    (outside / "gmail" / "decision-queue.md").write_text(queue_text([g_line(n=999)]), encoding="utf-8", newline="\n")
    (outside / "brief-2026-12-03.json").write_text(brief_json("2026-12-03"), encoding="utf-8", newline="\n")
    queue = repo / "gmail" / "decision-queue.md"
    queue.unlink()
    queue.symlink_to(outside / "gmail" / "decision-queue.md")
    (repo / "logs" / "gmail" / "brief-2026-12-03.json").symlink_to(outside / "brief-2026-12-03.json")
    (repo / "logs" / "more").symlink_to(outside, target_is_directory=True)
    shutil.copy(BRIEF, outside / "brief-2026-12-04.json")
    report = run_import(store, cfg_for(store, repo, brief_glob="logs/**/brief-*.json"))
    assert not [i for i in store.list_items() if i.source == gmail_queue.SOURCE]
    assert any("gmail/decision-queue.md: not found" in ln for ln in report.adapter_lines)
    assert [n.extra["mail_brief_date"] for n in mail_brief.notices(store)] == ["2026-12-01"]


# -- the queue import --------------------------------------------------------------------------------------------------
def test_line_gone_or_skipped_drops_the_card_and_a_return_reopens_it(store, repo):
    path = repo / "gmail" / "decision-queue.md"
    g, _ = imported(store, repo)
    path.write_text(queue_text([g_line(item="Sale by: tomorrow")]), encoding="utf-8", newline="\n")   # now fails the checker
    run_import(store, cfg_for(store, repo))
    card = store.get(g.id)
    assert card.state == "dropped" and "line skipped by the checker" in store.ledger_for(g.id)[-1]
    path.write_text(queue_text([g_line()]), encoding="utf-8", newline="\n")
    run_import(store, cfg_for(store, repo))
    assert store.get(g.id).state == "needs-owner"
    path.write_text(queue_text([]), encoding="utf-8", newline="\n")
    run_import(store, cfg_for(store, repo))
    assert store.get(g.id).state == "dropped" and "line gone from the queue file" in store.ledger_for(g.id)[-1]


def test_mail_switched_off_drops_open_mail_items(store, repo):
    g, m = imported(store, repo)
    store.save(Item(id="X-1", kind="ask", state="needs-owner", title="control"))
    run_import(store, Config(store=store.root))
    assert store.get(g.id).state == "dropped" and store.get(m.id).state == "dropped"
    assert store.get("X-1").state == "needs-owner"
    assert "mail import is off" in store.ledger_for(g.id)[-1]


def test_always_archive_sender_loses_bidi_characters(store, repo):
    proposed = "always archive deals‮@northwind​.example.com"
    (repo / "gmail" / "decision-queue.md").write_text(queue_text([g_line(proposed=proposed)]), encoding="utf-8", newline="\n")
    g, _ = imported(store, repo)
    assert g.extra["proposed"] == "always archive deals@northwind.example.com"
    assert gmail_queue.clean_sender("always archive " + "a" * 255) is None
    assert gmail_queue.clean_sender("archive") == "archive"


# -- plugins and vendored checkers -------------------------------------------------------------------------------------
@pytest.mark.parametrize("source", sorted(MAIL_SOURCES))
def test_mail_sources_are_reserved(tmp_path, source):
    from dragonos.adapters.plugin import AdapterError, load_adapter
    from dragonos.config import AdapterSpec
    mod = f"mailclaim_{source.replace('-', '_')}"
    (tmp_path / f"{mod}.py").write_text(f"SOURCE = {source!r}\ndef import_items(store, options, *, by):\n"
                                        "    return {}\n", encoding="utf-8", newline="\n")
    with pytest.raises(AdapterError, match="reserved"):
        load_adapter(AdapterSpec(mod, tmp_path.as_posix(), {}))


VENDORED = {   # sha256 of the vendored files as checked in: an edit fails here
    "gmail_check_queue.py": "e037ff7e3cc60225b07710bd8bc4f14098a51046e06b7aeb134a775afe240895",
    "gmail_check_brief.py": "1afb742c318b73016ed23feb23494bdbce645915ab6aad0401e6b9b379c38f69",
}


def test_vendored_checkers_match_the_snapshot():
    root = Path(__file__).parents[1] / "dragonos" / "adapters"
    got = {name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in VENDORED}
    assert got == VENDORED


# -- second audit wave ---------------------------------------------------------------------------------------------------
def test_mail_off_then_on_comes_back_but_seen_stays_final(store, repo):
    g, m = imported(store, repo)
    run_import(store, Config(store=store.root))   # off
    assert store.get(g.id).state == "dropped" and store.get(m.id).state == "dropped"
    report = run_import(store, cfg_for(store, repo))   # on again
    assert store.get(g.id).state == "needs-owner" and store.get(m.id).state == "needs-owner"
    assert "switched_off" not in store.get(g.id).extra and "switched_off" not in store.get(m.id).extra
    assert "mail brief: new 0 updated 1 closed 0" in report.adapter_lines
    from dragonos.desk.answers import answer_item
    answer_item(store, None, m.id, "seen", "", "desk")   # the owner's Seen: final, off and on again
    run_import(store, Config(store=store.root))
    run_import(store, cfg_for(store, repo))
    assert store.get(m.id).state == "done"


def test_bidi_and_zero_width_never_reach_the_stored_line(store, repo):
    proposed = "always archive deals‮@northwind​.example.com"
    (repo / "gmail" / "decision-queue.md").write_text(queue_text([g_line(proposed=proposed)]), encoding="utf-8", newline="\n")
    g, _ = imported(store, repo)
    from dragonos.adapters.gmail_check_queue import BAD_CHAR_RE
    from dragonos.cards import card_for
    bad = ("\u202e", "\u200b")
    details = card_for(g, project_name=None, now=dt.datetime.now(dt.timezone.utc)).details
    assert not any(ch in g.body or ch in details for ch in bad)
    assert BAD_CHAR_RE.search(proposed)
    report = run_import(store, cfg_for(store, repo))   # the cleaned line compares equal: no re-import
    assert "mail queue: new 0 updated 0 closed 0" in report.adapter_lines
    run_import(store, Config(store=store.root))
    run_import(store, cfg_for(store, repo))   # the re-open line is cleaned too
    assert not any(ch in store.get(g.id).body for ch in bad) and store.get(g.id).state == "needs-owner"


def test_a_file_without_open_heading_closes_nothing(store, repo):
    g, _ = imported(store, repo)
    (repo / "gmail" / "decision-queue.md").write_text("# Decision queue\n\nG-140 is here but no headings\n",
                                                      encoding="utf-8", newline="\n")
    report = run_import(store, cfg_for(store, repo))
    assert store.get(g.id).state == "needs-owner"
    assert any("no card closed while the '## Open' heading is missing" in ln for ln in report.adapter_lines)


def test_close_all_reads_mail_items_by_source(store, repo, monkeypatch):
    g, m = imported(store, repo)
    store.save(Item(id="X-1", kind="ask", state="needs-owner", title="control"))
    seen = []
    real = Store.list_items

    def spy(self, **kw):
        seen.append(kw)
        return real(self, **kw)

    monkeypatch.setattr(Store, "list_items", spy)
    assert gmail_queue.close_all(store, "off") == 2
    assert seen and all(kw.get("source") in MAIL_SOURCES for kw in seen)
    assert store.get("X-1").state == "needs-owner"


def test_one_write_files_the_notice_while_a_second_importer_waits(store, repo, monkeypatch):
    """The other importer (``dragonos import`` beside serve) runs between this one's read and its save: with the
    store write around both it waits, then finds the notice (new 0); without it, both would count a new notice."""
    results = []
    real_get = Store.get
    started = []

    def racing_get(self, item_id):
        if self is store and item_id.startswith("MAIL-") and not started:
            started.append(True)
            def other_importer():
                try:
                    other = Store(store.root)   # its own connection, as a second process would have
                    try:
                        results.append(mail_brief.import_briefs(other, repo, "logs/gmail/brief-*.json"))
                    finally:
                        other.close()
                except Exception as e:  # noqa: BLE001 - surfaced by the assert below
                    results.append(e)

            t = threading.Thread(target=other_importer)
            t.start()
            t.join(1.0)   # with the write held, the other importer blocks here; without it, it finishes
            started.append(t)
        return real_get(self, item_id)

    monkeypatch.setattr(Store, "get", racing_get)
    mine = mail_brief.import_briefs(store, repo, "logs/gmail/brief-*.json")
    started[1].join(10)
    assert [mine.new, results[0].new] == [1, 0]
    assert [n.id for n in mail_brief.notices(store)] == ["MAIL-2026-12-01"]


# -- third audit wave --------------------------------------------------------------------------------------------------
def test_a_brief_one_day_ahead_is_filed_two_days_ahead_is_not(store, repo):
    """The brief may be stamped in UTC, a day ahead of the box's local date."""
    (repo / "logs" / "gmail" / "brief-2026-12-06.json").write_text(brief_json("2026-12-06"), encoding="utf-8", newline="\n")
    run_import(store, cfg_for(store, repo))
    assert [n.extra["mail_brief_date"] for n in mail_brief.notices(store)] == ["2026-12-06"]
    (repo / "logs" / "gmail" / "brief-2026-12-07.json").write_text(brief_json("2026-12-07"), encoding="utf-8", newline="\n")
    report = run_import(store, cfg_for(store, repo))
    assert [n.extra["mail_brief_date"] for n in mail_brief.notices(store)] == ["2026-12-06"]
    assert any("brief-2026-12-07.json: skipped, dated more than a day after today" in ln for ln in report.adapter_lines)


def test_rules_lagging_the_queue_keeps_the_card_and_a_forged_line_files_nothing(store, repo):
    path = repo / "gmail" / "decision-queue.md"
    g, _ = imported(store, repo)
    # a re-ask with a new nonce, rules.md not yet committed: the card is neither dropped nor changed
    path.write_text(queue_text([g_line(nonce="P4M8", by="2026-12-14"), g_line(n=150)]), encoding="utf-8", newline="\n")
    report = run_import(store, cfg_for(store, repo))
    card = store.get(g.id)
    assert card.state == "needs-owner" and card.extra["nonce"] == "K7Q2" and card.extra["by"] == "2026-12-09"
    joined = "\n".join(report.adapter_lines)
    assert "G-140 nonce P4M8 does not match rules.md (K7Q2); an open card for it stays as it was" in joined
    assert "G-150 is not in rules.md OPEN QUESTIONS (forged or stale line)" in joined
    assert not [i for i in store.list_items() if i.extra.get("queue_id") == "G-150"]   # a forged line files nothing
    # rules.md catches up: the card follows the file
    (repo / "gmail" / "rules.md").write_text(rules_text(("G-140", "P4M8")), encoding="utf-8", newline="\n")
    run_import(store, cfg_for(store, repo))
    assert store.get(g.id).extra["nonce"] == "P4M8" and store.get(g.id).state == "needs-owner"


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
def test_a_rules_file_symlink_is_never_read(store, repo, tmp_path):
    outside = tmp_path / "outside-rules.md"
    outside.write_text(rules_text(("G-999", "ZZZZ")), encoding="utf-8", newline="\n")   # would refuse G-140 as forged
    rules = repo / "gmail" / "rules.md"
    rules.unlink()
    rules.symlink_to(outside)
    report = run_import(store, cfg_for(store, repo))
    assert [i.extra["queue_id"] for i in store.list_items() if i.source == gmail_queue.SOURCE] == ["G-140"]
    assert any("gmail/rules.md: not found (or a symlink)" in ln for ln in report.adapter_lines)


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
def test_a_file_reached_through_a_symlinked_folder_is_outside_the_clone(store, repo, tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    shutil.copy(BRIEF, outside / "brief-2026-12-01.json")
    (repo / "logs" / "more").symlink_to(outside, target_is_directory=True)
    found = repo / "logs" / "more" / "brief-2026-12-01.json"
    assert found.is_file() and not found.is_symlink()
    assert mail_brief.inside(found, repo) is False
    assert mail_brief.inside(repo / "logs" / "gmail" / "brief-2026-12-01.json", repo) is True
    assert mail_brief.brief_files(repo, "logs/more/brief-*.json") == []
