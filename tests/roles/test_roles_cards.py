"""Hubs build Phase 8 (roles, DragonOS part): the weekly Opportunities card from the hubs' saved role replies, the
14-day expiry, never re-posted, the hit-rate record, the 10-declines notice, and the auditor's Monday card. Contracts:
claude-home agents/README.md and agents/check_outputs.py. No network, no git.
"""
from __future__ import annotations

import copy
import datetime as dt
import json
import os
from pathlib import Path

import pytest

from dragonos.cards import card_for, card_only, confirm_text, payload_digest
from dragonos.config import Config, HubMap, HubsConfig, ProactiveConfig, RolesConfig, WakerConfig
from dragonos.desk.answers import AnswerError, answer_item
from dragonos.notices import is_notice
from dragonos.roles import MONDAY_SOURCE, NOTICE_SOURCE, OPPORTUNITIES_SOURCE, answers, importer, record
from dragonos.roles import contracts as c
from dragonos.roles.filing import KEY, plain
from dragonos.store.items import Item
from dragonos.store.store import Store
from dragonos.sync import run_import

FIXTURES = Path(__file__).parents[1] / "fixtures" / "roles"
MONDAY_FIXTURE_DIR = FIXTURES / "auditor"
DAY = dt.date(2026, 11, 30)          # the fixtures' filed date, a Monday (2026-W49)
NOW = dt.datetime(2026, 11, 30, 9, 0, tzinfo=dt.timezone.utc)
GO = "growth-officer-juniper-2026-11-30-r1"
# The claude-home checker's business text rules (a word list and a name pattern), as
# the owner's config carries them (config roles.businesses: owner product words never sit in the package).
BUSINESSES = {"juniper": {
    "hubs": ["juniper"],
    "words": ["trampoline", "fog horn", "fog-horn", "glitter cannon", "bouncy", "skateboard", "marbles",
              "kazoo", "stilts", "pogo stick", "balloon"],
    "patterns": [r"\bJuniper(?:\s*Plus\b|\s+[A-Za-z]+\s*Plus\b)"]}}
CTO = "cto-juniper-2026-11-30-r1"


def fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def cto_reply(hub: str, filed: str = "2026-11-30", run: int = 1) -> dict:
    """The claude-home CTO fixture moved to ``hub`` (ids, PR link and dates follow)."""
    doc = fixture("cto-nova.json")
    doc["hub"], doc["filed"], doc["run"] = hub, filed, run
    expires = (dt.date.fromisoformat(filed) + dt.timedelta(days=14)).isoformat()
    for p in doc["proposals"]:
        p["id"] = f"cto-{hub}-{filed}-r{run}-{p['rank']}"
        p["filed"], p["expires"] = filed, expires
    doc["prs_opened"][0]["for"] = doc["proposals"][0]["id"]
    return doc


def put(hubs: Path, doc: dict) -> Path:
    path = hubs / doc["hub"] / "roles" / doc["role"] / f"{doc['filed']}-r{doc['run']}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, indent=1), encoding="utf-8")
    return path


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "store")
    yield s
    s.close()


@pytest.fixture
def hubs(tmp_path) -> Path:
    root = tmp_path / "hubs"
    put(root, fixture("growth-officer-juniper.json"))
    put(root, cto_reply("juniper"))
    put(root, fixture("cto-nova.json"))
    return root


@pytest.fixture
def roles(tmp_path, hubs) -> RolesConfig:
    state = tmp_path / "state"
    state.mkdir()
    return RolesConfig(enabled=True, hubs_dir=hubs, monday_dir=MONDAY_FIXTURE_DIR, state_dir=state,
                       businesses=BUSINESSES)


@pytest.fixture(autouse=True)
def local_today(monkeypatch):
    day = {"v": DAY}
    monkeypatch.setattr(answers, "today", lambda: day["v"])
    return day


HUBS = frozenset({"juniper", "nova"})   # config hubs.map: only these folders are read


def run(store, roles, day=DAY):
    return importer.run(store, roles, today=day, hubs=HUBS)


def cfg_with(store, roles) -> Config:
    return Config(store=store.root, roles=roles, hubs=HubsConfig(map={h: HubMap() for h in sorted(HUBS)}))


def opp(store, hub="juniper", week="2026-W49") -> Item:
    return store.get(f"OPP-{hub}-{week}")


def answer(store, roles, item_id, option, via="desk", **kw):
    item = store.get(item_id)
    digest = payload_digest(confirm_text(item, option, now=NOW))
    return answer_item(store, kw.pop("runner", None), item_id, option, "", via, confirm=digest, roles=roles, **kw)


def hit_rate_file(roles) -> dict:
    return json.loads((roles.state_dir / "hit-rate.json").read_text(encoding="utf-8"))


# -- off by default ------------------------------------------------------------------------------------------------
def test_roles_off_by_default_reads_nothing(store, hubs, tmp_path):
    report = run_import(store, Config(store=store.root))
    assert store.list_items() == [] and not any("roles" in ln for ln in report.adapter_lines)
    off = RolesConfig(enabled=False, hubs_dir=hubs, monday_dir=MONDAY_FIXTURE_DIR, state_dir=tmp_path)
    run_import(store, cfg_with(store, off))
    assert store.list_items() == [] and not (tmp_path / "hit-rate.json").exists()


def test_import_files_and_reports(store, roles):
    report = run_import(store, cfg_with(store, roles))
    assert "roles: new 3 updated 0 closed 0 expired 0" in report.adapter_lines
    assert any(ln.startswith("roles record: hit-rate written") for ln in report.adapter_lines)
    assert not [ln for ln in report.adapter_lines if ln.startswith("error: roles")]
    assert {i.id for i in store.list_items()} == {"OPP-juniper-2026-W49", "OPP-nova-2026-W49", "MON-2026-W49"}


# -- the Opportunities card -----------------------------------------------------------------------------------------
def test_one_card_per_hub_with_three_ranked_proposals(store, roles):
    result, line, ok = run(store, roles)
    assert ok and result.new == 3 and result.problems == []
    item = opp(store)
    card = item.extra[KEY]["card"]
    want = fixture("opportunities-juniper.json")   # the claude-home fixture's ranking and cap drop
    assert [p["id"] for p in card["proposals"]] == [p["id"] for p in want["proposals"]] == [
        f"{GO}-1", f"{CTO}-1", f"{GO}-2"]
    assert card["dropped"] == want["dropped"] == [f"{CTO}-2"]
    assert [p["rank"] for p in card["proposals"]] == [1, 2, 3] and card["push"] is False
    assert card["week"] == "2026-W49" and card["business"] == "juniper"
    assert list(c.check({k: v for k, v in card.items() if k != "dropped_full"})) == []
    assert [o.id for o in item.options] == [f"{n}-{v}" for n in (1, 2, 3) for v in ("accept", "decline", "later")]
    assert not any(o.recommended for o in item.options)
    assert item.klass == "config" and item.project is None and item.source == OPPORTUNITIES_SOURCE
    assert card_only(item) and not is_notice(item)
    assert [p["id"] for p in opp(store, "nova").extra[KEY]["card"]["proposals"]] == [
        "cto-nova-2026-11-30-r1-1", "cto-nova-2026-11-30-r1-2"]


def test_card_face_shows_trigger_effort_and_approvals_as_plain_text(store, roles):
    run(store, roles)
    item = opp(store)
    face = card_for(item, project_name=None, now=NOW)
    assert face.question.startswith("Opportunities for juniper, 2026-W49")
    assert face.why.startswith("Accept, decline or set aside each proposal")
    body = item.body
    assert "trigger: customer-mail: mail pointer 0007." in body
    assert "growth-officer · effort small · class other · expires 2026-12-14" in body
    assert "owner must approve: Accept on the Opportunities card; Publish the page through a release card" in body
    assert "Left off by the cap of 3: 1" in body
    assert confirm_text(item, "1-accept", now=NOW).endswith(
        "still to approve: Accept on the Opportunities card; Publish the page through a release card")


def test_one_card_per_week_and_never_reposted(store, roles, hubs):
    run(store, roles)
    late = cto_reply("juniper", filed="2026-12-02")
    late["proposals"][0]["title"] += " (a new idea)"           # the second keeps title and trigger ref: a re-post
    put(hubs, late)
    result, _, _ = run(store, roles, dt.date(2026, 12, 2))
    assert result.new == 0                                     # the week already has its card
    run(store, roles, dt.date(2026, 12, 7))                    # next week: only the late reply's new idea
    card = opp(store, week="2026-W50").extra[KEY]["card"]
    assert [p["id"] for p in card["proposals"]] == [late["proposals"][0]["id"]] and card["dropped"] == []
    assert f"{CTO}-2" not in json.dumps(card) and f"{GO}-1" not in json.dumps(card)
    cards = [it.extra[KEY]["card"] for it in store.list_items(source=OPPORTUNITIES_SOURCE)]
    assert list(c.check_no_repost([{k: v for k, v in x.items() if k != "dropped_full"} for x in cards])) == []
    result, _, _ = run(store, roles, dt.date(2026, 12, 14))    # W51: nothing new, nothing re-posted
    assert result.new == 0


def test_expired_before_posting_is_never_posted(store, roles):
    result, _, _ = run(store, roles, dt.date(2026, 12, 14))
    assert store.list_items(source=OPPORTUNITIES_SOURCE) == []
    assert hit_rate_file(roles)["roles"]["growth-officer"]["history"] == []


def test_expiry_records_expired_and_closes_the_card(store, roles):
    run(store, roles)
    answer(store, roles, opp(store).id, "1-accept")
    answer(store, roles, opp(store).id, "3-later")
    result, _, ok = run(store, roles, dt.date(2026, 12, 13))
    assert ok and result.expired == 0
    result, _, ok = run(store, roles, dt.date(2026, 12, 14))
    assert ok and result.expired == 4 and result.closed == 2   # juniper 2 (Later included), nova 2
    item = opp(store)
    assert item.state == "done" and item.options == []
    got = {h["id"]: (h["answer"], h["answered"]) for h in hit_rate_file(roles)["roles"]["growth-officer"]["history"]}
    assert got == {f"{GO}-1": ("accepted", "2026-11-30"), f"{GO}-2": ("expired", "2026-12-14")}
    cto = {h["id"]: h["answer"] for h in hit_rate_file(roles)["roles"]["cto"]["history"]}
    assert cto == {f"{CTO}-1": "expired", f"{CTO}-2": "dropped-by-cap", "cto-nova-2026-11-30-r1-1": "expired",
                   "cto-nova-2026-11-30-r1-2": "expired"}
    assert c.tally(hit_rate_file(roles)["roles"]["cto"]["history"])["decline_streak"] == 0


def test_answers_stay_on_the_card_until_the_last_and_write_the_record(store, roles):
    run(store, roles)
    reply = answer(store, roles, opp(store).id, "1-accept")
    assert reply["state"] == "needs-owner" and reply["roles"]["recorded"] == "accepted"
    assert reply["roles"]["record"].startswith("hit-rate written")
    assert [o.id for o in opp(store).options] == [f"{n}-{v}" for n in (2, 3) for v in ("accept", "decline", "later")]
    reply = answer(store, roles, opp(store).id, "3-later")
    assert reply["roles"]["recorded"] == "set aside"
    assert [o.id for o in opp(store).options] == ["2-accept", "2-decline", "2-later", "3-accept", "3-decline"]
    answer(store, roles, opp(store).id, "2-decline")
    reply = answer(store, roles, opp(store).id, "3-decline")
    assert reply["state"] == "done" and reply["answer"] == {"option_id": "3-decline", "text": ""}
    rec = hit_rate_file(roles)
    assert list(c.check(rec)) == []
    assert [(h["id"], h["answer"]) for h in rec["roles"]["growth-officer"]["history"]] == [
        (f"{GO}-1", "accepted"), (f"{GO}-2", "declined")]
    assert [(h["id"], h["answer"]) for h in rec["roles"]["cto"]["history"]] == [
        (f"{CTO}-2", "dropped-by-cap"), (f"{CTO}-1", "declined")]
    lines = store.ledger_for(opp(store).id)
    assert sum("desk: " in ln and "confirm: " in ln for ln in lines) == 4


def test_answer_refusals(store, roles, tmp_path):
    run(store, roles)
    item = opp(store)
    with pytest.raises(AnswerError) as e:
        answer(store, RolesConfig(), item.id, "1-accept")
    assert e.value.status == 409 and e.value.body["error"] == "roles are off" and "roles.enabled" in e.value.body["fix"]
    with pytest.raises(AnswerError) as e:                       # card-only: the TV is refused
        answer_item(store, None, item.id, "1-accept", "", "tv", roles=roles)
    assert e.value.body["error"] == "card-only"
    with pytest.raises(AnswerError) as e:                       # card-only: no confirm, no answer
        answer_item(store, None, item.id, "1-accept", "", "desk", roles=roles)
    assert e.value.body["error"] == "confirm"
    answers_today = answers.today
    try:
        answers.today = lambda: dt.date(2026, 12, 14)
        with pytest.raises(AnswerError) as e:
            answer(store, roles, item.id, "1-accept")
        assert e.value.body["error"] == "expired"
    finally:
        answers.today = answers_today
    assert opp(store).extra[KEY]["answers"] == {}


def test_no_agent_acts_on_a_role_answer(store, roles):
    run(store, roles)

    class Runner:
        notes: list = []

        def notify_owner_action(self, note):
            self.notes.append(note)

        def stop_lane(self, *a, **k):
            raise AssertionError("no lane is stopped for a role answer")

    runner = Runner()
    hooks = {OPPORTUNITIES_SOURCE: lambda *a: (_ for _ in ()).throw(AssertionError("no hook")),
             MONDAY_SOURCE: lambda *a: (_ for _ in ()).throw(AssertionError("no hook"))}
    for n in (1, 2, 3):
        answer(store, roles, opp(store).id, f"{n}-decline", runner=runner, hooks=hooks)
    for n in (1, 2, 3, 4):
        reply = answer(store, roles, "MON-2026-W49", f"{n}-approve", runner=runner, hooks=hooks)
    assert reply["state"] == "done" and Runner.notes == []


def test_hit_rate_streak_notice_once_per_streak(store, roles):
    rec = fixture("hit-rate.json")
    assert c.tally(rec["roles"]["growth-officer"]["history"])["decline_streak"] == 10
    assert record.streak_notices(store, rec) == 1
    assert record.streak_notices(store, rec) == 0
    [notice] = store.list_items(source=NOTICE_SOURCE)
    assert notice.id == "ROLE-STREAK-growth-officer-growth-officer-juniper-2026-11-30-r1-1"
    assert is_notice(notice) and notice.title == "growth-officer: 10 declines in a row"
    rec["roles"]["cto"]["history"] += [dict(rec["roles"]["cto"]["history"][2], id=f"x-{i}") for i in range(8)]
    assert record.streak_notices(store, rec) == 0                # cto: 9 in a row
    rec["roles"]["growth-officer"]["history"].append(
        {"id": "growth-officer-juniper-2026-12-07-r1-1", "hub": "juniper", "answer": "declined",
         "answered": "2026-12-08"})
    assert record.streak_notices(store, rec) == 0                # the same streak: no second notice


def go_reply(filed: str) -> dict:
    """The claude-home growth officer fixture filed on another day (new ids and titles: a new idea)."""
    doc = fixture("growth-officer-juniper.json")
    doc["filed"] = filed
    expires = (dt.date.fromisoformat(filed) + dt.timedelta(days=14)).isoformat()
    for p in doc["proposals"]:
        p["id"] = f"growth-officer-juniper-{filed}-r1-{p['rank']}"
        p["title"] = f"{p['title']} ({filed})"
        p["filed"], p["expires"] = filed, expires
    for d in doc["drafts"]:
        d["for"] = d["for"].replace("2026-11-30", filed)
    return doc


def test_ten_declines_in_a_row_from_answers_file_one_notice(store, roles, hubs):
    for week in range(1, 5):
        put(hubs, go_reply((DAY + dt.timedelta(days=7 * week)).isoformat()))
    for week in range(5):
        day = DAY + dt.timedelta(days=7 * week)
        run(store, roles, day)
        item = opp(store, week=c.iso_week(day))
        for p in item.extra[KEY]["card"]["proposals"]:
            if p["role"] == "growth-officer":
                answer(store, roles, item.id, f"{p['rank']}-decline")
    tallies = c.hit_rate_tallies(hit_rate_file(roles))
    assert tallies["growth-officer"]["declined"] == 10 and tallies["growth-officer"]["decline_streak"] == 10
    [notice] = store.list_items(source=NOTICE_SOURCE)
    assert notice.extra["roles_streak"] == {"role": "growth-officer", "streak": 10,
                                            "tenth": "growth-officer-juniper-2026-12-28-r1-2"}
    assert is_notice(notice)


def test_auto_answer_never_takes_a_role_card(store, roles):
    from dragonos.waker import proactive
    run(store, roles)
    cfg = Config(store=store.root, roles=roles,
                 waker=WakerConfig(enabled=True, proactive=ProactiveConfig(enabled=True, auto_answer=True)))
    for item in (opp(store), store.get("MON-2026-W49")):
        assert item.klass in proactive.GATED_CLASSES and card_only(item)
        assert not any(o.recommended for o in item.options)
        assert proactive.auto_refusal(item, cfg, store) is not None
    p = proactive.Plan()
    proactive._plan_cards(cfg, store, store.root / "store.db", NOW + dt.timedelta(days=30), {}, p)
    assert p.pin == [] and p.auto == []


def test_bad_replies_are_skipped_without_echoing_their_text(store, roles, hubs, tmp_path):
    doc = cto_reply("juniper", run=2)
    doc["proposals"][0]["title"] = "A bouncy castle plan for neighbours"   # a business hub's text rule
    put(hubs, doc)
    wrong = cto_reply("juniper", run=3)                                # in nova's folder, saying juniper
    p = put(hubs, wrong)
    p.rename(hubs / "nova" / "roles" / "cto" / p.name)
    (hubs / "nova" / "roles" / "cto" / "2026-11-30-r4.json").write_text("{not json", encoding="utf-8")
    future = cto_reply("nova", filed="2026-12-01", run=1)
    put(hubs, future)
    if os.name != "nt":
        outside = tmp_path / "outside.json"
        outside.write_text(json.dumps(cto_reply("nova", run=5)), encoding="utf-8")
        os.symlink(outside, hubs / "nova" / "roles" / "cto" / "2026-11-30-r5.json")
    result, _, _ = run(store, roles)
    text = "\n".join(result.problems)
    assert "juniper/roles/cto/2026-11-30-r2.json: skipped, fails the role-proposals contract" in text
    assert "nova/roles/cto/2026-11-30-r3.json: skipped, its role, hub, filed or run differ" in text
    assert "2026-11-30-r4.json: skipped, not readable JSON" in text
    assert "2026-12-01-r1.json: skipped, dated after today" in text
    assert "bouncy" not in text and "neighbours" not in text
    c.configure({})                                    # without the owner's rules: the business fails closed
    assert c.text_problems("A bouncy castle plan", "juniper") == [
        "business 'juniper' has no text rules (fix: add it to roles.businesses)"]
    assert c.text_problems("A bouncy castle plan", None) == []
    c.configure(BUSINESSES)
    assert c.text_problems("Juniper Picnic Plus with a skateboard", "juniper") == [
        "refused word 'skateboard' (juniper rules)", "text matching a refused pattern (juniper rules)"]
    if os.name != "nt":
        assert "2026-11-30-r5.json: skipped, a symlink" in text


def test_plain_text_drops_bidi_zero_width_and_controls():
    assert plain("a‮b​c\x07d e\n f") == "abcd e f"
    assert plain("x" * 500, 10) == "x" * 9 + "…"
    assert plain(None) == ""


def test_record_folder_missing_is_reported_and_heals(store, roles, tmp_path):
    gone = RolesConfig(enabled=True, hubs_dir=roles.hubs_dir, state_dir=tmp_path / "missing", businesses=BUSINESSES)
    report = run_import(store, cfg_with(store, gone))
    assert any(ln.startswith("error: roles: hit-rate not written:") and "fix:" in ln for ln in report.adapter_lines)
    reply = answer(store, gone, opp(store).id, "1-accept")
    assert reply["roles"]["record"].startswith("failed: hit-rate not written")
    assert opp(store).extra[KEY]["answers"][f"{GO}-1"]["answer"] == "accepted"   # the answer stands
    run_import(store, cfg_with(store, roles))
    assert hit_rate_file(roles)["roles"]["growth-officer"]["history"][0]["id"] == f"{GO}-1"


# -- the Monday card (done when: a dry-run auditor pass over fixtures produces one card) -------------------------------
def test_monday_fixture_files_exactly_one_card(store, roles):
    result, _, _ = run(store, roles)
    [mon] = store.list_items(source=MONDAY_SOURCE)
    assert mon.id == "MON-2026-W49" and mon.state == "needs-owner" and mon.klass == "config" and card_only(mon)
    assert [o.id for o in mon.options] == [f"{n}-{v}" for n in (1, 2, 3, 4) for v in ("approve", "decline")]
    assert not any(o.recommended for o in mon.options)
    assert "3. [role-brief · class config · juniper] Growth officer: 10 declines in a row." in mon.body
    assert any("hit rate differs" in n for n in result.notes)   # the store's record is not the auditor's fixture
    run(store, roles)
    run(store, roles, dt.date(2026, 12, 3))
    assert len(store.list_items(source=MONDAY_SOURCE)) == 1


def test_monday_dry_run_cli_counts_one_card(capsys, monkeypatch, tmp_path):
    from dragonos.cli import main
    monkeypatch.setenv("DRAGONOS_CONFIG", (tmp_path / "none.yml").as_posix())
    code = main(["roles", "--dry-run", "--monday-dir", MONDAY_FIXTURE_DIR.as_posix(), "--today", "2026-11-30"])
    out = capsys.readouterr().out
    assert code == 0 and "monday cards: 1" in out and "opportunities cards: 0" in out
    assert "Monday card 2026-W49: 4 lines to approve or decline" in out
    assert not list(tmp_path.iterdir())


def test_dry_run_over_every_fixture_writes_nothing(capsys, monkeypatch, tmp_path, hubs):
    import yaml
    from dragonos.cli import main
    conf = tmp_path / "config.yml"   # roles off; the business rules come from the config even for a dry run
    hubs_map = {"map": {h: {"projects": [h]} for h in sorted(HUBS)}}
    conf.write_text(yaml.safe_dump({"store": (tmp_path / "store").as_posix(), "roles": {"businesses": BUSINESSES},
                                    "hubs": hubs_map}), encoding="utf-8")
    monkeypatch.setenv("DRAGONOS_CONFIG", conf.as_posix())
    before = sorted(p.as_posix() for p in tmp_path.rglob("*"))
    code = main(["roles", "--dry-run", "--json", "--hubs-dir", hubs.as_posix(), "--monday-dir",
                 MONDAY_FIXTURE_DIR.as_posix(), "--today", "2026-11-30"])
    rep = json.loads(capsys.readouterr().out)
    assert code == 0 and [card["hub"] for card in rep["opportunities"]] == ["juniper", "nova"]
    assert rep["dropped"] == {"juniper": [f"{CTO}-2"]} and rep["monday"]["week"] == "2026-W49"
    assert sorted(p.as_posix() for p in tmp_path.rglob("*")) == before
    conf.write_text(yaml.safe_dump({"store": (tmp_path / "store").as_posix(), "hubs": hubs_map}), encoding="utf-8")
    code = main(["roles", "--dry-run", "--json", "--hubs-dir", hubs.as_posix(), "--today", "2026-11-30"])
    rep = json.loads(capsys.readouterr().out)   # no business rules: a business reply is skipped (fail closed)
    assert code == 3 and {p["role"] for card in rep["opportunities"] for p in card["proposals"]} == {"cto"}
    assert any("its business has no text rules (fix: add them to roles.businesses)" in x for x in rep["problems"])


def test_monday_answers_are_recorded_only(store, roles):
    run(store, roles)
    reply = answer(store, roles, "MON-2026-W49", "3-decline")
    assert reply["state"] == "needs-owner" and reply["roles"]["recorded"] == "declined"
    for n, v in ((1, "approve"), (2, "approve"), (4, "decline")):
        reply = answer(store, roles, "MON-2026-W49", f"{n}-{v}")
    assert reply["state"] == "done"
    got = json.loads((roles.state_dir / "monday-answers.json").read_text(encoding="utf-8"))
    assert got["schema"] == "dragonos.monday-answers/1"
    assert {k: v["answer"] for k, v in got["weeks"]["2026-W49"]["answers"].items()} == {
        "audit-2026-11-30-r1-1": "approved", "audit-2026-11-30-r1-2": "approved", "audit-2026-11-30-r1-3": "declined",
        "audit-2026-11-30-r1-4": "declined"}
    assert (roles.state_dir / "monday-answers.json").stat().st_mode & 0o777 == 0o644 or os.name == "nt"


def test_monday_later_run_replaces_lines_only_while_unanswered(store, roles, tmp_path):
    folder = tmp_path / "monday"
    folder.mkdir()
    doc = json.loads((MONDAY_FIXTURE_DIR / "monday-2026-11-30-r1.json").read_text(encoding="utf-8"))
    (folder / "2026-11-30-r1.json").write_text(json.dumps(doc), encoding="utf-8")
    cfg = RolesConfig(enabled=True, monday_dir=folder, state_dir=roles.state_dir, businesses=BUSINESSES)
    run(store, cfg)
    two = copy.deepcopy(doc)
    two["run"] = 2
    two["lines"] = [dict(ln, id=ln["id"].replace("-r1-", "-r2-")) for ln in doc["lines"][:2]]
    two["hit_rate"]["growth-officer"]["decline_streak"] = 9
    two["hit_rate"]["growth-officer"]["declined"] = 9
    (folder / "2026-11-30-r2.json").write_text(json.dumps(two), encoding="utf-8")
    result, _, _ = run(store, cfg)
    assert result.updated == 1 and len(store.get("MON-2026-W49").options) == 4
    answer(store, cfg, "MON-2026-W49", "1-approve")
    three = copy.deepcopy(two)
    three["run"] = 3
    three["lines"] = [dict(ln, id=ln["id"].replace("-r2-", "-r3-")) for ln in two["lines"]]
    (folder / "2026-11-30-r3.json").write_text(json.dumps(three), encoding="utf-8")
    result, _, _ = run(store, cfg)
    assert result.updated == 0 and any("already has answers" in n for n in result.notes)
    nxt = copy.deepcopy(three)
    nxt.update(filed="2026-12-07", week="2026-W50", run=1)
    nxt["lines"] = [dict(ln, id=f"audit-2026-12-07-r1-{i}") for i, ln in enumerate(three["lines"], 1)]
    (folder / "2026-12-07-r1.json").write_text(json.dumps(nxt), encoding="utf-8")
    result, _, _ = run(store, cfg, dt.date(2026, 12, 7))
    assert result.new == 1 and store.get("MON-2026-W49").state == "done"
    assert store.get("MON-2026-W50").state == "needs-owner"


def test_monday_card_with_no_lines_is_a_notice(store, roles, tmp_path):
    folder = tmp_path / "monday"
    folder.mkdir()
    doc = json.loads((MONDAY_FIXTURE_DIR / "monday-2026-11-30-r1.json").read_text(encoding="utf-8"))
    doc["lines"] = []
    doc["hit_rate"]["growth-officer"].update(declined=9, decline_streak=9)
    (folder / "2026-11-30-r1.json").write_text(json.dumps(doc), encoding="utf-8")
    run(store, RolesConfig(enabled=True, monday_dir=folder, state_dir=roles.state_dir, businesses=BUSINESSES))
    mon = store.get("MON-2026-W49")
    assert is_notice(mon) and not card_only(mon)
    reply = answer_item(store, None, mon.id, "seen", "", "phone", roles=roles)
    assert reply["state"] == "done"


def test_monday_card_failing_its_contract_is_skipped(store, roles, tmp_path):
    folder = tmp_path / "monday"
    folder.mkdir()
    doc = json.loads((MONDAY_FIXTURE_DIR / "monday-2026-11-30-r1.json").read_text(encoding="utf-8"))
    doc["lines"] = [ln for ln in doc["lines"] if ln["kind"] != "role-brief"]   # streak 10 without its line
    for i, ln in enumerate(doc["lines"], 1):
        ln["id"] = f"audit-2026-11-30-r1-{i}"
    (folder / "2026-11-30-r1.json").write_text(json.dumps(doc), encoding="utf-8")
    result, _, _ = run(store, RolesConfig(enabled=True, monday_dir=folder, state_dir=roles.state_dir,
                                          businesses=BUSINESSES))
    assert store.list_items(source=MONDAY_SOURCE) == []
    assert result.problems == ["2026-11-30-r1.json: skipped, fails the monday-card contract (1 problem; run "
                               "agents/check_outputs.py in claude-home)"]
