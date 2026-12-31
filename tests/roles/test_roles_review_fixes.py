"""Hubs build Phase 8, interim review fixes: one idea once per card, whole-number hit-rate counts and a list of text
for inputs_missing on the Monday card, business rules that fail closed, one bad card never stops the record,
fullmatch names, capped no-follow reads, symlinked folders mid-path, exclusive temp files, and answers checked against
the stored card. Each test fails without its fix. No network, no git."""
from __future__ import annotations

import datetime as dt
import json
import os

import pytest

from dragonos.config import Config, RolesConfig
from dragonos.notices import is_notice
from dragonos.roles import OPPORTUNITIES_SOURCE, answers, filing, importer, record
from dragonos.roles import contracts as c
from dragonos.roles.filing import KEY
from dragonos.store.store import Store
from dragonos.sync import run_import

from .test_roles_cards import BUSINESSES, DAY, MONDAY_FIXTURE_DIR, cto_reply, fixture, put

HUBS = frozenset({"juniper", "nova", "other", "third"})
POSIX = pytest.mark.skipif(os.name == "nt", reason="symlinks")


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "store")
    yield s
    s.close()


@pytest.fixture
def state(tmp_path):
    d = tmp_path / "state"
    d.mkdir()
    return d


@pytest.fixture(autouse=True)
def local_today(monkeypatch):
    monkeypatch.setattr(answers, "today", lambda: DAY)


def roles_cfg(state, **kw) -> RolesConfig:
    return RolesConfig(enabled=True, state_dir=state, businesses=kw.pop("businesses", BUSINESSES), **kw)


def test_one_idea_is_posted_once_per_card(store, tmp_path, state):
    hubs = tmp_path / "hubs"
    r1 = fixture("growth-officer-juniper.json")
    put(hubs, r1)
    r2 = json.loads(json.dumps(r1))   # the same ideas again in a second run the same day
    r2["run"] = 2
    for p in r2["proposals"]:
        p["id"] = p["id"].replace("-r1-", "-r2-")
    for d in r2["drafts"]:
        d["for"] = d["for"].replace("-r1-", "-r2-")
    put(hubs, r2)
    result, _, _ = importer.run(store, roles_cfg(state, hubs_dir=hubs), today=DAY, hubs=HUBS)
    card = store.get("OPP-juniper-2026-W49").extra[KEY]["card"]
    assert [p["id"] for p in card["proposals"]] == ["growth-officer-juniper-2026-11-30-r1-1",
                                                    "growth-officer-juniper-2026-11-30-r1-2"]
    assert card["dropped"] == [] and result.problems == []


def _monday(tmp_path, **changes):
    folder = tmp_path / "mon"
    folder.mkdir()
    doc = json.loads((MONDAY_FIXTURE_DIR / "monday-2026-11-30-r1.json").read_text(encoding="utf-8"))
    doc.update(changes)
    (folder / "2026-11-30-r1.json").write_text(json.dumps(doc), encoding="utf-8")
    return folder, doc


def test_inputs_missing_not_a_list_is_skipped_and_the_record_still_written(store, tmp_path, state):
    folder, _ = _monday(tmp_path, inputs_missing=5)
    report = run_import(store, Config(store=store.root, roles=roles_cfg(state, monday_dir=folder)))
    assert store.list_items() == []
    assert "error: roles: 2026-11-30-r1.json: skipped, its inputs_missing is not a list of text (fix: list the " \
           "missing inputs, or [])" in report.adapter_lines
    assert (state / "hit-rate.json").is_file()


@pytest.mark.parametrize("bad", [1.5, "10", True, None, -1])
def test_hit_rate_counts_must_be_whole_numbers(store, tmp_path, state, bad):
    doc = json.loads((MONDAY_FIXTURE_DIR / "monday-2026-11-30-r1.json").read_text(encoding="utf-8"))
    doc["hit_rate"]["cto"]["expired"] = bad
    folder, _ = _monday(tmp_path, hit_rate=doc["hit_rate"])
    result, _, ok = importer.run(store, roles_cfg(state, monday_dir=folder), today=DAY, hubs=HUBS)
    assert store.list_items() == [] and ok
    assert result.problems == ["2026-11-30-r1.json: skipped, its hit_rate counts are not whole numbers (fix: copy "
                               "them from the hit-rate record)"]


def test_a_card_that_fails_to_file_never_stops_the_record(store, tmp_path, state, monkeypatch):
    hubs = tmp_path / "hubs"
    put(hubs, cto_reply("nova"))

    def boom(*a, **k):
        raise KeyError("x")
    monkeypatch.setattr(filing, "_opp_item", boom)
    monkeypatch.setattr(importer, "file_monday", boom)
    result, _, ok = importer.run(store, roles_cfg(state, hubs_dir=hubs, monday_dir=MONDAY_FIXTURE_DIR), today=DAY, hubs=HUBS)
    assert ok and (state / "hit-rate.json").is_file()
    assert any(p.startswith("nova 2026-W49: not filed (KeyError") for p in result.problems)
    assert any(p.startswith("Monday card 2026-W49: not filed (KeyError") for p in result.problems)


def test_business_rules_fail_closed(store, tmp_path, state):
    hubs = tmp_path / "hubs"
    put(hubs, fixture("growth-officer-juniper.json"))       # business: juniper
    put(hubs, cto_reply("nova"))
    result, _, _ = importer.run(store, roles_cfg(state, hubs_dir=hubs, businesses={}), today=DAY, hubs=HUBS)
    assert [i.id for i in store.list_items(source=OPPORTUNITIES_SOURCE)] == ["OPP-nova-2026-W49"]
    assert result.problems == ["juniper/roles/growth-officer/2026-11-30-r1.json: skipped, its business has no "
                               "text rules (fix: add them to roles.businesses)"]
    off = RolesConfig(enabled=True, hubs_dir=hubs, state_dir=state)   # businesses not set: nothing is read
    result, _, ok = importer.run(store, off, today=DAY + dt.timedelta(days=7), hubs=HUBS)
    assert result.new == 0 and ok and result.problems[0].startswith("roles.businesses is not set")


def test_names_are_full_matches():
    doc = fixture("cto-nova.json")
    doc["hub"] = "nova\n"
    assert any(p.startswith("hub:") for p in c.check(doc))


def test_a_reply_over_256_kb_is_skipped(store, tmp_path, state):
    hubs = tmp_path / "hubs"
    doc = cto_reply("nova")
    doc["inputs_read"].append("x" * (filing.FILE_MAX + 10))
    put(hubs, doc)
    result, _, _ = importer.run(store, roles_cfg(state, hubs_dir=hubs), today=DAY, hubs=HUBS)
    assert result.problems == ["nova/roles/cto/2026-11-30-r1.json: skipped, over 256 KB"]
    assert store.list_items(source=OPPORTUNITIES_SOURCE) == []


@POSIX
def test_a_symlinked_roles_folder_mid_path_is_never_read(store, tmp_path, state):
    hubs = tmp_path / "hubs"
    put(hubs, cto_reply("nova"))
    (hubs / "other").mkdir()
    os.symlink(hubs / "nova" / "roles", hubs / "other" / "roles")   # points inside roles.hubs_dir
    os.mkdir(hubs / "third")
    (hubs / "third" / "roles").mkdir()
    os.symlink(hubs / "nova" / "roles" / "cto", hubs / "third" / "roles" / "cto")
    result, _, _ = importer.run(store, roles_cfg(state, hubs_dir=hubs), today=DAY, hubs=HUBS)
    assert "other/roles: skipped, a symlink (fix: a real folder)" in result.problems
    assert "third/roles/cto: skipped, a symlink (fix: a real folder)" in result.problems
    assert [i.id for i in store.list_items(source=OPPORTUNITIES_SOURCE)] == ["OPP-nova-2026-W49"]


@POSIX
def test_a_fifo_never_hangs_the_import(store, tmp_path, state):
    hubs = tmp_path / "hubs"
    folder = hubs / "nova" / "roles" / "cto"
    folder.mkdir(parents=True)
    os.mkfifo(folder / "2026-11-30-r1.json")
    import signal

    def hung(*_):
        raise TimeoutError("the read blocked on a FIFO")
    old = signal.signal(signal.SIGALRM, hung)
    signal.alarm(5)   # a blocking open would hang the suite: fail instead
    try:
        assert filing._load(folder / "2026-11-30-r1.json") == (None, "not a regular file")
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


def test_record_temp_file_is_exclusive_and_never_followed(tmp_path, monkeypatch):
    seen = []
    real = os.open

    def spy(path, flags, *a):
        seen.append(flags)
        return real(path, flags, *a)
    monkeypatch.setattr(record.os, "open", spy)
    record.write_json(tmp_path / "hit-rate.json", {"a": 1})
    assert seen and seen[0] & os.O_EXCL and seen[0] & getattr(os, "O_NOFOLLOW", 0) == getattr(os, "O_NOFOLLOW", 0)
    assert json.loads((tmp_path / "hit-rate.json").read_text()) == {"a": 1}


def test_an_answer_is_checked_against_the_stored_card(store, tmp_path, state):
    hubs = tmp_path / "hubs"
    put(hubs, cto_reply("nova"))
    cfg = roles_cfg(state, hubs_dir=hubs)
    importer.run(store, cfg, today=DAY, hubs=HUBS)
    seen_by_owner = store.get("OPP-nova-2026-W49")              # the copy the first tap saw
    answers.handle(store, seen_by_owner, "1-accept", "desk", roles=cfg, note="desk: 1-accept", expect_updated=None)
    with pytest.raises(answers.RolesRefused) as e:               # a second tap with the old copy
        answers.handle(store, seen_by_owner, "1-decline", "desk", roles=cfg, note="desk: 1-decline",
                       expect_updated=None)
    assert e.value.status == 400
    got = store.get("OPP-nova-2026-W49").extra[KEY]["answers"]
    assert {k: v["answer"] for k, v in got.items()} == {"cto-nova-2026-11-30-r1-1": "accepted"}


# -- audit wave: hubs.map, per-file errors, the record across a store rebuild, and the surviving mutants -------------
def test_only_hubs_in_hubs_map_are_read(store, tmp_path, state):
    hubs = tmp_path / "hubs"
    put(hubs, cto_reply("nova"))
    put(hubs, cto_reply("zz-made-up"))
    result, _, _ = importer.run(store, roles_cfg(state, hubs_dir=hubs), today=DAY, hubs=frozenset({"nova"}))
    assert [i.id for i in store.list_items(source=OPPORTUNITIES_SOURCE)] == ["OPP-nova-2026-W49"]
    assert result.problems == ["1 folder in roles.hubs_dir not in hubs.map: skipped (fix: add the hub to hubs.map, "
                               "or remove the folder)"]
    assert "zz-made-up" not in "\n".join(result.problems)


def test_a_deeply_nested_file_never_stops_the_other_hubs(store, tmp_path, state):
    hubs = tmp_path / "hubs"
    put(hubs, cto_reply("nova"))
    bad = hubs / "juniper" / "roles" / "cto" / "2026-11-30-r1.json"
    bad.parent.mkdir(parents=True)
    bad.write_text('{"a":' * 30000 + "1" + "}" * 30000, encoding="utf-8")
    mon = tmp_path / "mon"
    mon.mkdir()
    (mon / "2026-11-29-r1.json").write_text('{"a":' * 30000 + "1" + "}" * 30000, encoding="utf-8")
    result, _, ok = importer.run(store, roles_cfg(state, hubs_dir=hubs, monday_dir=mon), today=DAY, hubs=HUBS)
    assert ok and [i.id for i in store.list_items(source=OPPORTUNITIES_SOURCE)] == ["OPP-nova-2026-W49"]
    # an explicit bound, not the interpreter's: 3.13's decoder raised RecursionError here, 3.14's decodes it
    assert "juniper/roles/cto/2026-11-30-r1.json: skipped, nested too deeply (over 64 levels)" in result.problems
    assert "2026-11-29-r1.json: skipped, nested too deeply (over 64 levels)" in result.problems


def test_the_nesting_bound_counts_brackets_outside_strings_only(tmp_path):
    from dragonos.roles.filing import DEPTH_MAX, _load
    f = tmp_path / "x.json"
    f.write_text('{"a":' * DEPTH_MAX + '"[[[{{{"' + "}" * DEPTH_MAX, encoding="utf-8")
    assert _load(f)[0] is not None                       # exactly the bound, brackets inside a string ignored
    f.write_text('{"s":"\\"[","a":' + "[" * DEPTH_MAX + "]" * DEPTH_MAX + "}", encoding="utf-8")
    assert _load(f) == (None, f"nested too deeply (over {DEPTH_MAX} levels)")   # an escaped quote stays in the string


def test_record_and_no_repost_memory_survive_a_store_rebuild(tmp_path, state):
    from dragonos.cards import confirm_text, payload_digest
    from dragonos.desk.answers import answer_item
    hubs = tmp_path / "hubs"
    put(hubs, cto_reply("nova"))
    cfg = roles_cfg(state, hubs_dir=hubs)
    store = Store(tmp_path / "store")
    importer.run(store, cfg, today=DAY, hubs=HUBS)
    it = store.get("OPP-nova-2026-W49")
    now = dt.datetime(2026, 11, 30, 9, tzinfo=dt.timezone.utc)
    answer_item(store, None, it.id, "1-decline", "", "desk", confirm=payload_digest(confirm_text(it, "1-decline",
                                                                                              now=now)), roles=cfg)
    store.close()
    for f in (tmp_path / "store").glob("store.db*"):
        f.unlink()
    store = Store(tmp_path / "store")                  # rebuilt from its files: role items are row-only, so gone
    try:
        assert store.list_items(source=OPPORTUNITIES_SOURCE) == []
        result, _, ok = importer.run(store, cfg, today=DAY + dt.timedelta(days=1), hubs=HUBS)
        assert ok and result.new == 0                  # never re-posted
        hist = json.loads((state / "hit-rate.json").read_text(encoding="utf-8"))["roles"]["cto"]["history"]
        assert [(h["id"], h["answer"]) for h in hist] == [("cto-nova-2026-11-30-r1-1", "declined")]
        posted = json.loads((state / "posted.json").read_text(encoding="utf-8"))
        assert posted["hubs"]["nova"]["ids"] == ["cto-nova-2026-11-30-r1-1", "cto-nova-2026-11-30-r1-2"]
    finally:
        store.close()


@POSIX
def test_reading_never_follows_a_symlinked_file(tmp_path):
    target = tmp_path / "real.json"
    target.write_text("{}", encoding="utf-8")
    os.symlink(target, tmp_path / "link.json")
    assert filing._load(tmp_path / "link.json") == (None, "not readable (or a symlink)")
    assert filing._load(target) == ({}, "")


@POSIX
def test_a_symlinked_hub_folder_is_skipped(store, tmp_path, state):
    hubs = tmp_path / "hubs"
    put(hubs, cto_reply("other"))
    os.rename(hubs / "other", tmp_path / "elsewhere")
    os.symlink(tmp_path / "elsewhere", hubs / "other")
    result, _, _ = importer.run(store, roles_cfg(state, hubs_dir=hubs), today=DAY, hubs=HUBS)
    assert store.list_items(source=OPPORTUNITIES_SOURCE) == []
    assert result.problems == ["other: skipped, a symlink or not a folder (fix: a real folder)"]


def test_a_proposal_expiring_today_is_never_posted(store, tmp_path, state):
    hubs = tmp_path / "hubs"
    put(hubs, cto_reply("nova"))                       # expires 2026-12-14
    result, _, _ = importer.run(store, roles_cfg(state, hubs_dir=hubs), today=dt.date(2026, 12, 13), hubs=HUBS)
    assert result.new == 1
    store2 = Store(tmp_path / "store2")
    try:
        result, _, _ = importer.run(store2, roles_cfg(tmp_path, hubs_dir=hubs), today=dt.date(2026, 12, 14),
                                    hubs=HUBS)
        assert result.new == 0 and store2.list_items(source=OPPORTUNITIES_SOURCE) == [] and result.problems == []
    finally:
        store2.close()


def _mon_file(folder, name, **changes):
    doc = json.loads((MONDAY_FIXTURE_DIR / "monday-2026-11-30-r1.json").read_text(encoding="utf-8"))
    doc.update(changes)
    (folder / name).write_text(json.dumps(doc), encoding="utf-8")


def test_monday_future_and_misnamed_files_are_skipped(store, tmp_path, state):
    mon = tmp_path / "mon"
    mon.mkdir()
    _mon_file(mon, "2026-11-30-r1.json")
    result, _, _ = importer.run(store, roles_cfg(state, monday_dir=mon), today=dt.date(2026, 11, 29), hubs=HUBS)
    assert store.list_items() == [] and result.problems == ["2026-11-30-r1.json: skipped, dated after today "
                                                            "(2026-11-29)"]
    (mon / "2026-11-30-r1.json").rename(mon / "2026-11-30-r2.json")   # says run 1
    result, _, _ = importer.run(store, roles_cfg(state, monday_dir=mon), today=DAY, hubs=HUBS)
    assert store.list_items() == []
    assert result.problems == ["2026-11-30-r2.json: skipped, its filed or run differ from its name"]


def test_monday_files_older_than_14_days_are_never_read(store, tmp_path, state):
    mon = tmp_path / "mon"
    mon.mkdir()
    _mon_file(mon, "2026-11-30-r1.json")
    result, _, _ = importer.run(store, roles_cfg(state, monday_dir=mon), today=dt.date(2026, 12, 15), hubs=HUBS)
    assert store.list_items() == [] and result.problems == []


def test_monday_an_older_week_never_comes_back_after_a_newer_one(store, tmp_path, state):
    mon = tmp_path / "mon"
    mon.mkdir()
    _mon_file(mon, "2026-11-30-r1.json")
    nxt = json.loads((MONDAY_FIXTURE_DIR / "monday-2026-11-30-r1.json").read_text(encoding="utf-8"))
    nxt.update(filed="2026-12-07", week="2026-W50")
    nxt["lines"] = [dict(ln, id=f"audit-2026-12-07-r1-{i}") for i, ln in enumerate(nxt["lines"], 1)]
    (mon / "2026-12-07-r1.json").write_text(json.dumps(nxt), encoding="utf-8")
    importer.run(store, roles_cfg(state, monday_dir=mon), today=dt.date(2026, 12, 7), hubs=HUBS)
    store.transition("MON-2026-W50", "done", by="owner", note="t")
    (mon / "2026-12-07-r1.json").unlink()              # only the older week is left in the folder
    result, _, _ = importer.run(store, roles_cfg(state, monday_dir=mon), today=dt.date(2026, 12, 8), hubs=HUBS)
    assert result.new == 0 and [i.id for i in store.list_items(source="roles-monday")] == ["MON-2026-W50"]


@POSIX
def test_a_symlinked_state_dir_is_never_written(store, tmp_path):
    real = tmp_path / "real-state"
    real.mkdir()
    os.symlink(real, tmp_path / "state-link")
    ok, line = record.write_all(store, tmp_path / "state-link", DAY)
    assert not ok and "is not a folder" in line and not list(real.iterdir())


def test_the_accept_payload_says_only_what_is_recorded(store, tmp_path, state):
    hubs = tmp_path / "hubs"
    put(hubs, cto_reply("nova"))
    importer.run(store, roles_cfg(state, hubs_dir=hubs), today=DAY, hubs=HUBS)
    text = store.get("OPP-nova-2026-W49").extra["payloads"]["1-accept"]
    assert text.startswith("records accepted for proposal 1 (cto): ") and "plans" not in text


def test_plain_drops_private_use_and_surrogates():
    assert filing.plain("a\ue000b\ud800c\u2029d") == "abc d"


def test_ties_in_rank_go_to_the_older_run(store, tmp_path, state):
    hubs = tmp_path / "hubs"
    for run in (10, 2):   # by name, r10 sorts before r2; by run, 2 is older
        doc = fixture("growth-officer-juniper.json")
        doc["run"] = run
        for p in doc["proposals"]:
            p["id"] = f"growth-officer-juniper-2026-11-30-r{run}-{p['rank']}"
            p["title"] = f"{p['title']} (run {run})"
        for d in doc["drafts"]:
            d["for"] = d["for"].replace("-r1-", f"-r{run}-")
        put(hubs, doc)
    importer.run(store, roles_cfg(state, hubs_dir=hubs), today=DAY, hubs=HUBS)
    card = store.get("OPP-juniper-2026-W49").extra[KEY]["card"]
    assert [p["id"] for p in card["proposals"]] == ["growth-officer-juniper-2026-11-30-r2-1",
                                                    "growth-officer-juniper-2026-11-30-r10-1",
                                                    "growth-officer-juniper-2026-11-30-r2-2"]


def test_a_hub_with_this_weeks_card_plans_none(store, tmp_path, state):
    hubs = tmp_path / "hubs"
    put(hubs, cto_reply("nova"))
    importer.run(store, roles_cfg(state, hubs_dir=hubs), today=DAY, hubs=HUBS)
    late = cto_reply("nova", filed="2026-12-02")
    for p in late["proposals"]:
        p["title"] += " (new)"
    put(hubs, late)
    result = filing.RolesResult()
    assert filing.plan_opportunities(store, hubs, dt.date(2026, 12, 2), result, hubs=HUBS) == []


def test_the_no_repost_check_backs_up_the_seen_filter(store, tmp_path, state, monkeypatch):
    hubs = tmp_path / "hubs"
    put(hubs, cto_reply("nova"))
    importer.run(store, roles_cfg(state, hubs_dir=hubs), today=DAY, hubs=HUBS)
    store.transition("OPP-nova-2026-W49", "done", by="owner", note="t")
    monkeypatch.setattr(filing, "seen_keys", lambda cards: set())    # the first filter misses: the contract holds
    result = filing.RolesResult()
    assert filing.plan_opportunities(store, hubs, dt.date(2026, 12, 7), result, hubs=HUBS) == []
    assert result.problems == ["nova 2026-W50: card not filed, it fails the opportunities-card contract (4 problems)"]


def test_at_most_50_files_a_pass_in_each_folder_newest_first(tmp_path):
    hubs = tmp_path / "hubs"
    for role in ("cto", "growth-officer"):
        folder = hubs / "nova" / "roles" / role
        folder.mkdir(parents=True)
        for k in range(51):   # the oldest is 2026-11-17 (beyond the cap), the newest 2026-11-30
            day = (DAY - dt.timedelta(days=k % 14)).isoformat()
            (folder / f"{day}-r{k + 1}.json").write_text("{not json", encoding="utf-8")
    out, problems = filing.read_replies(hubs, DAY, HUBS)
    caps = [p for p in problems if "not read this pass" in p]
    assert sorted(caps) == ["nova/roles/cto: 1 older file not read this pass (at most 50 a folder)",
                            "nova/roles/growth-officer: 1 older file not read this pass (at most 50 a folder)"]
    read = [p for p in problems if "skipped" in p]
    assert len(read) == 100                                         # per folder, not per pass
    left_out = ("nova/roles/cto/2026-11-17-r14.json", "nova/roles/growth-officer/2026-11-17-r14.json")
    assert not any(p.startswith(left_out) for p in read)            # the oldest is the one left out
    mon = tmp_path / "mon"
    mon.mkdir()
    for k in range(51):
        day = (DAY - dt.timedelta(days=k % 14)).isoformat()
        (mon / f"{day}-r{k + 1}.json").write_text("{not json", encoding="utf-8")
    _doc, problems, _notes = filing.read_monday(mon, DAY, None)
    assert problems[0] == "roles.monday_dir: 1 older file not read this pass (at most 50 a folder)"
    assert len(problems) == 51 and "2026-11-17-r14.json" not in "\n".join(problems)
    assert "2026-11-30-r1.json: skipped, not readable JSON (or a repeated key)" in problems
@POSIX
def test_a_symlinked_monday_file_is_skipped_as_a_symlink(store, tmp_path, state):
    mon = tmp_path / "mon"
    mon.mkdir()
    _mon_file(tmp_path, "2026-11-30-r1.json")
    os.symlink(tmp_path / "2026-11-30-r1.json", mon / "2026-11-30-r1.json")
    result, _, _ = importer.run(store, roles_cfg(state, monday_dir=mon), today=DAY, hubs=HUBS)
    assert store.list_items() == []
    assert result.problems == ["2026-11-30-r1.json: skipped, a symlink or outside roles.monday_dir"]


# -- re-audit wave: DragonOS's own record files, the Monday answers merge, the money rule under businesses: {} -------
def _history(n):
    hist = []
    for i in range(n):
        day = (dt.date(2024, 1, 1) + dt.timedelta(days=i // 3)).isoformat()
        hist.append({"id": f"cto-nova-{day}-r1-{1 + i % 3}", "hub": "nova", "answer": "declined", "answered": day})
    return {"schema": c.HIT_RATE, "as_of": "2026-11-29", "roles": {"growth-officer": {"history": []},
                                                                  "cto": {"history": hist}}}


def test_a_large_record_of_our_own_is_read_and_kept(store, state):
    doc = _history(2600)
    (state / "hit-rate.json").write_text(json.dumps(doc, indent=1) + "\n", encoding="utf-8")
    assert (state / "hit-rate.json").stat().st_size > filing.FILE_MAX
    ok, _line = record.write_all(store, state, DAY)
    assert ok and len(json.loads((state / "hit-rate.json").read_text())["roles"]["cto"]["history"]) == 2600


@pytest.mark.parametrize("name, text", [
    ("hit-rate.json", "{not json"),
    ("hit-rate.json", json.dumps({"schema": "hubs.hit-rate/1", "as_of": "x", "roles": {}})),   # fails its contract
    ("posted.json", json.dumps({"schema": "something else"})),
    ("monday-answers.json", "[]"),
])
def test_an_unreadable_record_is_never_overwritten(store, state, name, text):
    (state / name).write_text(text, encoding="utf-8")
    ok, line = record.write_all(store, state, DAY)
    assert not ok and f"{name} cannot be read" in line and "nothing was overwritten" in line
    assert (state / name).read_text(encoding="utf-8") == text
    assert not [f for f in ("hit-rate.json", "posted.json", "monday-answers.json")
                if f != name and (state / f).exists()]                       # all three or none
    [notice] = [i for i in store.list_items() if i.extra.get("record_notice")]
    assert notice.extra["record_notice"] == {"file": name} and is_notice(notice)


def test_monday_answers_of_earlier_weeks_are_kept(store, state):
    old = {"schema": record.MONDAY_SCHEMA, "as_of": "2026-11-20",
           "weeks": {"2026-W47": {"filed": "2026-11-16", "run": 1, "answers": {"audit-2026-11-16-r1-1": {
               "answer": "approved", "answered": "2026-11-16"}}}}}
    (state / "monday-answers.json").write_text(json.dumps(old), encoding="utf-8")
    ok, _ = record.write_all(store, state, DAY)
    got = json.loads((state / "monday-answers.json").read_text(encoding="utf-8"))
    assert ok and got["weeks"] == old["weeks"]


def test_the_money_rule_holds_with_no_business_rules():
    c.configure({})
    assert c.text_problems("Charge $49 a month", None) == [
        "a money or price figure (prices and money are the owner's, gated)"]
    doc = fixture("cto-nova.json")
    doc["proposals"][0]["title"] = "Raise the plan to $49"
    assert any("money or price" in p for p in c.check(doc))
