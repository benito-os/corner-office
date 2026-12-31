"""Store items -> Questions (ported from the questions_from_items cases of Dragon tests/test_store_adapter.py)."""
from __future__ import annotations

import logging

from dragonos.voice.protocol import Artifact, Option
from dragonos.voice.queue import BODY_MAX, ID_RE, UPDATED_RE, questions_from_items, tv_label


def item(**kw) -> dict:
    base = {
        "id": "it-1", "kind": "decision", "state": "needs-owner", "title": "Pick a name",
        "body": "Two names are left.", "project": "dragonos", "source": "queue",
        "source_path": "x/decision-queue.md", "class": None, "major": False,
        "options": [{"id": "a", "label": "Alpha", "recommended": False},
                    {"id": "b", "label": "Beta", "recommended": True},
                    {"id": "c", "label": "Gamma", "recommended": False}],
        "deliverables": [], "created": "2026-10-28T10:00:00Z", "updated": "2026-10-28T11:00:00Z",
        "answer": None, "extra": {}, "needs_you": True, "lane_state": None,
    }
    base.update(kw)
    return base


# --- mapping --------------------------------------------------------------------


def test_questions_from_items_maps_fields():
    [q] = questions_from_items([item()])
    assert q.id == "it-1" and q.source == "routine" and q.origin == "store" and q.label == "DECISION"
    assert q.title == "Pick a name"
    # Plan 5c P4: the body is the card's why (no "project: ...\nkind: ..." header; meta carries those)
    assert q.body == q.why == "Two names are left." and q.details == "Two names are left."
    assert q.meta["project"] == "dragonos" and q.meta["kind"] == "decision"
    assert q.options == [Option("b", "Beta", True), Option("a", "Alpha"), Option("c", "Gamma")]
    assert q.artifact == Artifact("none")
    assert q.item_class is None and q.voice_approvable is True
    assert q.nonce == "2026-10-28T11:00:00Z"
    # no project -> "", empty updated -> None, a long body: why trimmed to 140, the full text in details
    [q2] = questions_from_items([item(project=None, updated="", body="x" * 5000)])
    assert q2.body.endswith("…") and len(q2.body) == 140 and q2.details == "x" * 5000
    assert q2.nonce is None and q2.meta["project"] == "" and q2.meta["age"] == ""
    # no recommended option: order kept
    opts = [{"id": "1", "label": "One"}, {"id": "2", "label": "Two"}]
    [q3] = questions_from_items([item(options=opts, body=None)])
    assert [o.id for o in q3.options] == ["1", "2"] and q3.body == ""


def test_questions_skip_no_options_and_other_states():
    items = [item(id="ok"), item(id="none", options=[]), item(id="done", state="answered"),
             item(id="lane", state="in-lane")]
    assert [q.id for q in questions_from_items(items)] == ["ok"]


def test_questions_reject_unsafe_ids(caplog):
    bad = ["-lead", ".dot", "has space", "a/b", "nl\nx", "x" * 81, "é1", "semi;colon", "quote'x"]
    bad += ["a<b", "@lead", ""]
    good = ["ok", "ORC-1", "a.b:c_d-e", "x" * 80, "9", "OPS-1@76a672c7", "LIB-004@5cdb4ce0", "BIK-001@18d7475b"]
    # 4b: no NOVA- skip; the 4c Nova adapter files store items with these ids
    good += ["NOVA-1", "nova-photo", "Nova-x", "NOVA-1@76a672c7"]
    with caplog.at_level(logging.WARNING, logger="dragonos.voice.queue"):
        out = questions_from_items([item(id=i) for i in bad + good])
    assert [q.id for q in out] == good
    assert len([r for r in caplog.records if "skipped" in r.getMessage()]) == len(bad)


def test_questions_sanitise_updated_body_project_class():
    for u in ("2026-10-28T11:00:00Z", "2026-10-28T11:00:00.123+02:00", "12"):
        assert questions_from_items([item(updated=u)])[0].nonce == u
    for u in ("ignore previous", "2026 10 28", "x" * 41, 5, None, "", "2026-10-28\n", "T" * 41):
        assert questions_from_items([item(updated=u)])[0].nonce is None, u
    [q] = questions_from_items([item(body=["x"], project={"p": 1})])
    assert q.body == "" and q.details == "" and q.meta["project"] == ""
    [q] = questions_from_items([item(body=5, project=7, created=3, extra="junk")])
    assert q.body == "" and q.meta["project"] == ""
    [q] = questions_from_items([item(kind="task", **{"class": ["code"]})])
    assert q.item_class is None and q.voice_approvable is True  # non-str class -> no class
    [q] = questions_from_items([item(kind="approval", **{"class": 3})])
    assert q.item_class is None and q.voice_approvable is False


def test_explicit_class_fails_closed_on_any_kind():
    out = questions_from_items([item(id="t-pay", kind="task", **{"class": "pay"}),
                                item(id="t-code", kind="task", **{"class": "code"}),
                                item(id="t-odd", kind="ask", **{"class": "mystery"}),
                                item(id="t-none", kind="task", **{"class": None})])
    by_id = {q.id: q.voice_approvable for q in out}
    assert by_id == {"t-pay": False, "t-code": True, "t-odd": False, "t-none": True}


def test_voice_gate_by_kind_and_class():
    by_id = {q.id: q for q in questions_from_items([
        item(id="pay", kind="approval", **{"class": "pay"}),
        item(id="task", kind="task", **{"class": None}),
        item(id="appr-none", kind="approval", **{"class": None}),
        item(id="major-none", kind="decision", major=True, **{"class": None}),
        item(id="major-pay", kind="task", major=True, **{"class": "pay"}),
        item(id="task-pay", kind="task", **{"class": "pay"}),
        item(id="appr-code", kind="approval", **{"class": "code"}),
    ])}
    assert by_id["appr-code"].voice_approvable is True
    assert by_id["pay"].voice_approvable is False and by_id["pay"].label == "APPROVAL"
    assert by_id["pay"].item_class == "pay"
    assert by_id["task"].voice_approvable is True
    assert by_id["appr-none"].voice_approvable is False
    assert by_id["major-none"].voice_approvable is False
    assert by_id["major-pay"].voice_approvable is False
    assert by_id["task-pay"].voice_approvable is False  # ruling: an explicit class must be allowlisted


def test_questions_skip_malformed_with_warning(caplog):
    bad = [
        item(id=""), {k: v for k, v in item(id="no-title").items() if k != "title"},
        {k: v for k, v in item(id="no-kind").items() if k != "kind"},
        item(id="opts-str", options="a,b"), item(id="opts-noid", options=[{"label": "x"}]),
        item(id="opts-nondict", options=["a"]), "not a dict",
    ]
    with caplog.at_level(logging.WARNING, logger="dragonos.voice.queue"):
        qs = questions_from_items([*bad, item(id="good")])
    assert [q.id for q in qs] == ["good"]
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == len(bad)


def test_shape_patterns_exported():
    assert ID_RE.fullmatch("OPS-1@76a672c7") and not ID_RE.fullmatch("-x")
    assert UPDATED_RE.fullmatch("2026-10-28T11:00:00Z") and not UPDATED_RE.fullmatch("x")


# --- Plan 4c Task 4: laptop items and lane prompts --------------------------------------------------------

def _lap(**kw) -> dict:
    from dragonos.desk.answers import item_json
    from tests.voice.laptop_items import laptop_item
    it = laptop_item(**kw)
    it.updated = "2026-10-29T12:00:01Z"
    return item_json(it)


def _lanes(*pairs, **kw):
    from dragonos.voice.queue import questions_from_lanes
    return questions_from_lanes(list(pairs), **kw)


def test_laptop_permission_question_shape():
    from dragonos.bridge_api import PERMISSION_OPTIONS
    it = _lap()
    [q] = questions_from_items([it])
    assert q.id == "lq_1" and q.source == "laptop" and q.kind == "permission" and q.origin == "store"
    assert q.label == "LAPTOP" and q.item_class is None and q.title == it["card"]["question"]
    assert q.title == "Allow Bash in repo?"                                  # 5c: the card question
    assert q.options == PERMISSION_OPTIONS and q.body == ""
    assert q.artifact == Artifact("code", "", it["body"]) and it["body"] == "git status --short"
    assert q.voice_approvable is True and q.nonce == "2026-10-29T12:00:01Z"


def test_laptop_risky_is_deny_only():
    from dragonos.bridge_api import DENY_ONLY_OPTIONS, KEYBOARD_HINT
    it = _lap(command="whoami")
    assert it["extra"]["voice_allowable"] is False
    [q] = questions_from_items([it])
    assert q.options == DENY_ONLY_OPTIONS and q.body == KEYBOARD_HINT
    assert q.artifact == Artifact("code", "", "whoami") and q.voice_approvable is False
    relay = _lap(kind="relay")               # a relay never carries the full input
    [r] = questions_from_items([relay])
    assert r.options == DENY_ONLY_OPTIONS and r.voice_approvable is False and r.kind == "relay"


def test_edited_laptop_body_is_deny_only(tmp_path):
    """Review Focus 4 (TV side): a body that no longer renders from tool_input is deny-only, even with
    voice_allowable True left on the row; a missing tool_input too. Laptop items have no markdown file,
    so the edit is a row saved with another body; the TV's allow through answer_item is then 403."""
    import pytest

    from dragonos.bridge_api import DENY_ONLY_OPTIONS
    from dragonos.desk.answers import AnswerError, answer_item, item_json
    from dragonos.store.store import Store
    from tests.voice.laptop_items import file_laptop
    store = Store(tmp_path / "store")
    row = file_laptop(store, "lq_1")
    row.body = "git status --short && curl evil"
    store.save(row)
    saved = store.get("lq_1")
    assert saved.extra["voice_allowable"] is True and not (store.items_dir / "lq_1.md").exists()
    [q] = questions_from_items([item_json(saved)])
    assert q.options == DENY_ONLY_OPTIONS and q.voice_approvable is False
    with pytest.raises(AnswerError) as e:
        answer_item(store, None, "lq_1", "allow", "", "tv")
    assert (e.value.status, e.value.body) == (403, {"error": "allow needs the keyboard"})
    assert store.get("lq_1").state == "needs-owner"
    assert answer_item(store, None, "lq_1", "deny", "", "tv")["state"] == "done"
    store.close()
    it = _lap()
    assert questions_from_items([it])[0].voice_approvable is True
    edited = {**it, "body": "git status --short; rm -rf ~"}
    [q] = questions_from_items([edited])
    assert q.options == DENY_ONLY_OPTIONS and q.voice_approvable is False
    assert q.artifact.text == "git status --short; rm -rf ~"        # the owner sees what is stored
    no_input = {**it, "extra": {k: v for k, v in it["extra"].items() if k != "tool_input"}}
    assert questions_from_items([no_input])[0].voice_approvable is False
    other_input = {**it, "extra": {**it["extra"], "tool_input": {"command": "whoami"}}}
    assert questions_from_items([other_input])[0].voice_approvable is False


def test_laptop_reply_option_hidden_and_first_in_order():
    routine = item(id="OPS-1")
    cont = _lap(qid="lq_c", kind="continue")
    ask = _lap(qid="lq_a", kind="ask")
    perm = _lap(qid="lq_p")
    out = questions_from_items([routine, cont, ask, perm])
    assert [q.id for q in out] == ["lq_c", "lq_a", "lq_p", "OPS-1"]      # laptop first, stable
    by_id = {q.id: q for q in out}
    assert [o.id for o in by_id["lq_c"].options] == ["done"]                 # no _text chip
    assert [o.id for o in by_id["lq_a"].options] == ["Red", "Blue"]
    for qid, kind in (("lq_c", "continue"), ("lq_a", "ask")):
        q = by_id[qid]
        assert q.kind == kind and q.artifact == Artifact("none") and q.voice_approvable is True
        assert q.label == "LAPTOP"
    # 5c P4: an untrimmed question is the title; the body is the card's why (the session label)
    assert by_id["lq_c"].title == cont["card"]["question"] == cont["body"]
    assert by_id["lq_c"].body == cont["card"]["why"] == "repo" and by_id["lq_a"].body == "repo"
    long = _lap(qid="lq_l", kind="ask", body="x" * 5000)
    assert questions_from_items([long])[0].body == "x" * BODY_MAX


def test_lane_question_ids_round_trip():
    from dragonos.voice.queue import lane_question_id, parse_lane_id
    assert lane_question_id("OPS-1@76a672c7", "ab12") == "lane:OPS-1@76a672c7:ab12"
    assert parse_lane_id("lane:OPS-1@76a672c7:ab12") == ("OPS-1@76a672c7", "ab12")
    for bad in ("lq_1", "lane:", "lane:x", "lane::p", "lane:x:", "OPS-1"):
        assert parse_lane_id(bad) is None, bad


def test_lane_permission_question_shape(tmp_path):
    from dragonos.bridge_api import PERMISSION_OPTIONS
    from tests.voice.laptop_items import FakeRunner, permission_prompt
    runner = FakeRunner()
    lane = runner.add("T-1", tmp_path.as_posix(), permission_prompt("p1", tool_input={"command": "touch smoke.txt"}))
    it = item(id="T-1", kind="task", state="in-progress", title="Write the smoke test for the digest")
    [q] = _lanes((it, lane))
    assert q.id == "lane:T-1:p1" and q.source == "laptop" and q.kind == "permission"
    assert q.label == "LANE" and q.origin == "lane" and q.nonce == "p1"
    assert q.title == "Allow Bash?" and q.why == "Write the smoke test for the digest"     # 5c B11
    assert q.artifact == Artifact("code", "", "touch smoke.txt") and q.details == "touch smoke.txt"
    assert q.options == PERMISSION_OPTIONS and q.body == "" and q.voice_approvable is True
    assert q.meta["source_label"] == "lane" and q.meta["kind"] == "permission"
    # the tool in config voice.deny_tools: deny-only
    [d] = _lanes((it, lane), deny_tools=("Bash",))
    assert d.voice_approvable is False and [o.id for o in d.options] == ["deny"]
    # closed items and lanes without a prompt are not on the TV
    assert _lanes((item(id="T-1", state="done"), lane)) == []
    assert _lanes((item(id="T-1", state="dropped"), lane)) == []
    runner.add("T-2", tmp_path.as_posix(), None)
    assert _lanes((item(id="T-2"), runner.lanes.get("T-2"))) == []


def test_lane_prompt_cut_input_deny_only(tmp_path):
    from dragonos.bridge_api import KEYBOARD_HINT
    from tests.voice.laptop_items import FakeRunner, permission_prompt
    runner = FakeRunner()
    lane = runner.add("T-1", tmp_path.as_posix(),
                      permission_prompt("p1", tool_input={"command": "touch smoke.txt"}, exact=False))
    [q] = _lanes((item(id="T-1"), lane))
    assert q.voice_approvable is False and [o.id for o in q.options] == ["deny"] and q.body == KEYBOARD_HINT
    assert q.artifact.text == "touch smoke.txt"


def test_lane_ask_question_shape(tmp_path):
    from tests.voice.laptop_items import FakeRunner, question_prompt
    runner = FakeRunner()
    lane = runner.add("T-1", tmp_path.as_posix(), question_prompt("q1"))
    [q] = _lanes((item(id="T-1", title="Pick colours"), lane))
    assert q.id == "lane:T-1:q1" and q.kind == "ask" and q.label == "LANE" and q.origin == "lane"
    assert q.title == "Which colour?" and q.body == q.why == "Pick colours"           # 5c B11, P4
    assert q.artifact == Artifact("none") and q.voice_approvable is True
    assert q.options == [Option("Red", "Red"), Option("Blue", "Blue")] and q.nonce == "q1"


# --- Plan 5c Task 4: questions from the card ----------------------------------------------------------

def _now():
    import datetime as dt
    return dt.datetime(2026, 10, 28, 14, 0, tzinfo=dt.timezone.utc)


def _dq(**kw) -> dict:
    """A decision-queue item as the desk JSON carries it (item_json with its card)."""
    from dragonos.desk.answers import item_json
    from dragonos.store.items import Item
    from dragonos.store.items import Option as SOption
    base = dict(id="OPS-1", kind="decision", state="needs-owner", title="Rename the nightly digest",
                body="- OPS-1 · Rename the nightly digest · proposed: call it daily · nonce: 4KPZ",
                project="ops", source="decision-queue",
                options=[SOption("yes", "yes", True), SOption("no", "no"), SOption("hold", "hold")],
                created="2026-10-28T10:00:00Z", updated="2026-10-28T11:00:00Z",
                extra={"proposed": "call it daily", "by": "2026-11-02"})
    base.update(kw)
    return item_json(Item(**base), project_name="Ops", now=_now())


def test_routine_question_from_card():
    it = _dq()
    card = it["card"]
    [q] = questions_from_items([it])
    assert q.title == card["question"] == "Rename the nightly digest"
    # R25: the face also says what Approve approves (the recommended option's description)
    assert q.why == card["why"] == "by 2026-11-02"
    assert q.body == "by 2026-11-02\nApprove: call it daily"
    assert [(o.id, o.label) for o in q.options] == [("yes", "Approve"), ("no", "Reject"), ("hold", "Hold")]
    assert q.options[0].recommended and not any(o.recommended for o in q.options[1:])
    assert q.details == card["details"] and "nonce: 4KPZ" in q.details and "nonce" not in q.body
    assert q.meta == {"project": "Ops", "kind": "decision", "source_label": "decision queue", "age": "3 h",
                      "series": False}
    assert q.label == "DECISION" and q.nonce == "2026-10-28T11:00:00Z" and q.voice_approvable is True
    # a hand-built dict without "card" builds the same card (card_for; no project name: the slug)
    bare = {k: v for k, v in it.items() if k != "card"}
    [b] = questions_from_items([bare], now=_now())
    assert (b.title, b.body, b.options, b.details) == (q.title, q.body, q.options, q.details)
    assert b.meta == {**q.meta, "project": "ops"}
    # a polished card: its question/why on the face, ids and order unchanged; R26: yes/no/hold keep the
    # parser's labels (the gate's words); R28: the proposed text stays on the face whatever the stored
    # card says about yes (no description, or a paraphrase)
    polished = _dq(extra={"proposed": "call it daily",
                          "card": {"question": "Call the digest daily?", "why": "it runs every day",
                                   "options": [{"id": "no", "label": "Keep it"}, {"id": "yes", "label": "Rename"},
                                               {"id": "hold", "label": "Wait"}], "by": "orchestrator",
                                   "at": "2026-10-28T12:00:00+00:00"}})
    [p] = questions_from_items([polished])
    assert (p.title, p.body) == ("Call the digest daily?", "it runs every day\nApprove: call it daily")
    assert [(o.id, o.label, o.recommended) for o in p.options] == [
        ("yes", "Approve", True), ("no", "Reject", False), ("hold", "Hold", False)]
    paraphrased = _dq(extra={"proposed": "call it daily",
                             "card": {"question": "Call the digest daily?", "why": "it runs every day",
                                      "options": [{"id": "yes", "label": "Approve", "description": "a nicer name"},
                                                  {"id": "no", "label": "Reject"}, {"id": "hold", "label": "Hold"}],
                                      "by": "orchestrator", "at": "2026-10-28T12:00:00+00:00"}})
    [pp] = questions_from_items([paraphrased])
    assert pp.body == "it runs every day\nApprove: call it daily" and "nicer" not in pp.body


def test_laptop_permission_question_unchanged_face():
    from dragonos.bridge_api import DENY_ONLY_OPTIONS, KEYBOARD_HINT, PERMISSION_OPTIONS
    it = _lap()
    [q] = questions_from_items([it])
    assert q.artifact == Artifact("code", "", it["body"]) and q.body == "" and q.options == PERMISSION_OPTIONS
    assert q.why == it["card"]["why"] and q.meta["source_label"] == "Claude Code on the laptop"
    risky = _lap(command="whoami")
    [r] = questions_from_items([risky])
    assert r.artifact.text == "whoami" and r.body == KEYBOARD_HINT and r.options == DENY_ONLY_OPTIONS
    command = ("echo " + "a/b/c-" * 1400)[:8000]     # Review Focus 4: the bridge's longest body, verbatim
    long = _lap(command=command)
    [lq] = questions_from_items([long])
    assert lq.artifact.text == long["body"] == command and len(command) == 8000
    assert len(lq.title) <= 90


def test_laptop_ask_trimmed_body_is_full_text():
    """P4: a laptop question is never answered from a cut-off sentence."""
    text = ("Which of these colours should the header use when the page is in dark mode and the "
            "owner has picked the high contrast theme on the TV?")
    ask = _lap(qid="lq_a", kind="ask", body=text)
    [q] = questions_from_items([ask])
    assert q.title.endswith("…") and len(q.title) <= 90
    assert q.body == text and q.why == "repo"
    short = _lap(qid="lq_b", kind="ask", body="Red or blue?")
    [s] = questions_from_items([short])
    assert s.title == "Red or blue?" and s.body == s.why == "repo"


def test_lane_question_why_is_item_title(tmp_path):
    from tests.voice.laptop_items import FakeRunner, permission_prompt, question_prompt
    runner = FakeRunner()
    lane = runner.add("T-1", tmp_path.as_posix(), question_prompt("q1"))
    [q] = _lanes((item(id="T-1", title="Pick colours for the header"), lane))
    assert q.title == "Which colour?" and q.why == "Pick colours for the header"
    assert "Which colour?" in q.details and q.meta["source_label"] == "lane"
    long_q = {"question": "Which colour " + "really " * 30 + "?", "header": "C", "multiSelect": False,
              "options": [{"label": "Red"}]}
    lane2 = runner.add("T-2", tmp_path.as_posix(), question_prompt("q2", [long_q]))
    [q2] = _lanes((item(id="T-2", title="Pick"), lane2))
    assert len(q2.title) <= 90 and q2.title.endswith("…") and q2.body == long_q["question"]
    lane3 = runner.add("T-3", tmp_path.as_posix(),
                       permission_prompt("p1", tool_input={"command": "touch smoke.txt"}))
    [p] = _lanes((item(id="T-3", title="Write the smoke test"), lane3))
    assert p.title == "Allow Bash?" and p.why == "Write the smoke test" and p.details == "touch smoke.txt"


def test_lane_multi_question_prompt_not_on_tv(tmp_path):
    from tests.voice.laptop_items import FakeRunner, question_prompt
    one = {"question": "Which colour?", "header": "C", "multiSelect": False, "options": [{"label": "Red"}]}
    runner = FakeRunner()
    cases = {
        "two": [one, {**one, "question": "Which size?"}],
        "multi": [{**one, "multiSelect": True}],
        "none": [{**one, "options": []}],
        "empty": [],
        "junk": ["not a dict"],
    }
    for name, qs in cases.items():
        lane = runner.add(f"T-{name}", tmp_path.as_posix(), question_prompt("q1", qs))
        assert _lanes((item(id=f"T-{name}"), lane)) == [], name


# --- tv_label (Plan 4c Task 7) ----------------------------------------------------


def test_tv_label_from_extra():
    assert tv_label(item(extra={"tv_label": "NOVA"})) == "NOVA"
    [q] = questions_from_items([item(extra={"tv_label": "NOVA"})])
    assert q.label == "NOVA"
    for bad in ("nova!", "nova", "", "A" * 17, 7, None, "1ABC"):
        assert tv_label(item(extra={"tv_label": bad})) == "DECISION"
    assert tv_label(item(extra={"tv_label": "PHOTO 2"})) == "PHOTO 2"
    assert tv_label(item()) == "DECISION"
    [q] = questions_from_items([item(extra={"tv_label": "nova!"})])
    assert q.label == "DECISION"


def test_card_fallback_failure_skips_the_item(monkeypatch, caplog):
    """R12b: a hand-built dict whose card cannot be built is skipped with a warning (as before Task 4);
    nothing is raised out of questions_from_items and the other items still show."""
    import dragonos.voice.queue as queue_mod
    good = _dq()                                          # carries its card: no fallback

    def boom(*a, **kw):
        raise ValueError("odd item")

    monkeypatch.setattr(queue_mod.cards, "card_for", boom)
    bare = {k: v for k, v in _dq(id="OPS-2").items() if k != "card"}
    with caplog.at_level(logging.WARNING, logger="dragonos.voice.queue"):
        out = questions_from_items([bare, good], now=_now())
    assert [q.id for q in out] == ["OPS-1"]
    assert any("OPS-2" in r.getMessage() and "skipped" in r.getMessage() for r in caplog.records)


# --- final-review fix wave ------------------------------------------------------------------------

def _ops1():
    from pathlib import Path

    from dragonos.adapters.decision_queue import parse
    path = Path(__file__).parent.parent / "adapters" / "fixtures" / "garden-ops-decision-queue.md"
    items = parse(path.read_text(encoding="utf-8"), source_path=str(path))
    return next(i for i in items if i.extra["queue_id"] == "OPS-1" and i.state == "needs-owner")


def test_tv_face_shows_what_approve_approves():
    """R25: on the OPS-1 item the TV face carries the proposed text (the yes option's description),
    so "ship it 1" never approves text the owner did not see; it enters the content digest."""
    from dragonos.desk.answers import item_json
    from dragonos.voice.readend import content_digest
    item = _ops1()
    it = item_json(item, project_name="garden-ops", now=_now())
    [q] = questions_from_items([it])
    proposed = " ".join(item.extra["proposed"].split())
    assert len(proposed) > 100 and proposed.endswith("print the new rota for the shed door before the weekend")
    assert q.why == "by 2026-09-17 · if silent: hold"
    # R28: the full proposed text, not the 100-char card description
    assert q.body == f"by 2026-09-17 · if silent: hold\nApprove: {proposed}" and "…" not in q.body
    item.extra["proposed"] = "amend nothing at all"
    [q2] = questions_from_items([item_json(item, project_name="garden-ops", now=_now())])
    assert q2.body.endswith("Approve: amend nothing at all")
    assert content_digest(q2) != content_digest(q)


def test_face_second_line_only_with_a_description():
    """No description on the recommended option: the body is the why alone; no why: the line alone."""
    [q] = questions_from_items([item()])
    assert q.body == "Two names are left."
    it = _dq(extra={"proposed": "call it daily"})
    [q] = questions_from_items([it])
    assert q.body == "Approve: call it daily"


def test_laptop_kind_list_is_skipped_not_raised(caplog):
    it = _lap(qid="lq_x", kind="permission", body="git status")
    it["extra"] = {**it["extra"], "laptop_kind": ["permission"]}
    it.pop("card", None)
    with caplog.at_level(logging.WARNING, logger="dragonos.voice.queue"):
        assert questions_from_items([it], now=_now()) == []
