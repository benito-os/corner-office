import datetime as _dt

from dragonos.brief import SECTIONS, latest_brief, render_brief, write_brief
from dragonos.lanes.records import Lane, LaneStore
from dragonos.store.items import Item, Option
from dragonos.store.store import Store


def _today() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%d")


def _write_raw(store_root, item: Item) -> None:
    """Store an item with its own created/updated stamps (Store.save would replace them)."""
    s = Store(store_root)
    created, updated = item.created, item.updated
    s.save(item)
    s.conn.execute("UPDATE items SET created = ?, updated = ? WHERE id = ?",
                   (created, updated, item.id))
    s.close()


def _section(text: str, name: str) -> list[str]:
    """Non-blank lines under "## name" up to the next heading."""
    out, inside = [], False
    for line in text.splitlines():
        if line.startswith("## "):
            inside = line == f"## {name}"
            continue
        if inside and line.strip():
            out.append(line)
    return out


def test_render_brief_sections_and_lines(store_root):
    s = Store(store_root)
    lanes = LaneStore(s)
    s.save(Item(id="N-1", kind="ask", state="needs-owner", title="Pick a thing", project="proj",
                options=[Option(id="go", label="Go"), Option(id="wait", label="Wait", recommended=True)]))
    s.save(Item(id="N-2", kind="ask", state="needs-owner", title="No project"))
    s.save(Item(id="F-1", kind="flag", state="needs-owner", title="FYI", project="proj",
                options=[Option(id="ok", label="OK", recommended=True)]))
    s.save(Item(id="D-1", kind="task", state="in-progress", title="Shipped"))
    s.transition("D-1", "done", by="owner", answer={"option_id": "go"})
    s.save(Item(id="X-1", kind="task", state="dropped", title="Abandoned"))
    _write_raw(store_root, Item(id="D-OLD", kind="task", state="done", title="Long ago",
                                created="2020-01-01T00:00:00Z", updated="2020-01-01T00:00:00Z"))
    s.save(Item(id="W-1", kind="task", state="in-progress", title="Working"))
    s.save(Item(id="B-1", kind="task", state="blocked", title="Stuck"))
    s.save(Item(id="O-1", kind="task", state="open", title="Untouched"))
    lanes.save(Lane(item_id="W-1", host="laptop", cwd="/p", state="idle", last_activity="b"))
    lanes.save(Lane(item_id="B-1", host="vps", cwd="/p", state="stopped", last_activity="a"))

    date = _today()
    text = render_brief(s, lanes, date)
    assert text.startswith(f"# Brief {date}\n")
    headings = [ln[3:] for ln in text.splitlines() if ln.startswith("## ")]
    assert tuple(headings) == SECTIONS == ("NEEDS YOU", "NOTICES", "DONE", "WATCHING", "LANES")
    assert sorted(_section(text, "NEEDS YOU")) == [
        "- N-1 · proj · Pick a thing · recommended: Wait",
        "- N-2 · - · No project",
    ]
    assert _section(text, "NOTICES") == ["- F-1 · proj · FYI · recommended: OK"]
    assert sorted(_section(text, "DONE")) == ["- D-1 · Shipped · go", "- X-1 · Abandoned · dropped"]
    assert sorted(_section(text, "WATCHING")) == [
        "- B-1 · blocked · Stuck", "- W-1 · in-progress · Working"]
    assert _section(text, "LANES") == ["- W-1 · idle · host laptop"]
    assert "- nothing" not in text
    assert "From the orchestrator" not in text


def test_render_brief_empty_and_orchestrator_paused(store_root):
    s = Store(store_root)
    lanes = LaneStore(s)
    text = render_brief(s, lanes, "2026-10-28")
    for name in SECTIONS:
        assert _section(text, name) == ["- nothing"]
    lanes.save(Lane(item_id="orchestrator", host="laptop", cwd="/p", state="stopped",
                    orch={"paused": "daily budget spent", "ticks": 4}))
    assert lanes.get("orchestrator").orch == {"paused": "daily budget spent", "ticks": 4}
    assert _section(render_brief(s, lanes, "2026-10-28"), "LANES") == [
        "- orchestrator paused: daily budget spent"]
    lanes.save(Lane(item_id="orchestrator", host="laptop", cwd="/p", state="stopped",
                    orch={"paused": ""}))
    assert _section(render_brief(s, lanes, "2026-10-28"), "LANES") == ["- nothing"]
    # A live orchestrator is not listed as a lane: only its pause line can appear.
    lanes.save(Lane(item_id="orchestrator", host="laptop", cwd="/p", state="idle",
                    orch={"paused": "3 idle ticks"}))
    assert _section(render_brief(s, lanes, "2026-10-28"), "LANES") == [
        "- orchestrator paused: 3 idle ticks"]


def test_lane_orch_absent_is_none(store_root):
    s = Store(store_root)
    lanes = LaneStore(s)
    lanes.save(Lane(item_id="W-1", host="laptop", cwd="/p"))
    assert lanes.get("W-1").orch is None


def test_render_brief_note_section(store_root):
    s = Store(store_root)
    lanes = LaneStore(s)
    text = render_brief(s, lanes, "2026-10-28", note="watch X")
    assert text.endswith("## From the orchestrator\n\nwatch X\n")
    assert text.index("## LANES") < text.index("## From the orchestrator")
    assert "## From the orchestrator" not in render_brief(s, lanes, "2026-10-28", note="")


def test_render_brief_overwrites_same_day(store_root):
    s = Store(store_root)
    lanes = LaneStore(s)
    first = write_brief(s, lanes, "2026-10-28", note="first")
    second = write_brief(s, lanes, "2026-10-28", note="second")
    assert first == second == store_root / "briefs" / "2026-10-28.md"
    assert [p.name for p in (store_root / "briefs").iterdir()] == ["2026-10-28.md"]
    text = second.read_text(encoding="utf-8")
    assert "second" in text and "first" not in text
    assert latest_brief(s) == ("2026-10-28", text)


def test_latest_brief_none_and_newest(store_root):
    s = Store(store_root)
    lanes = LaneStore(s)
    assert latest_brief(s) is None
    write_brief(s, lanes, "2026-10-28", note="newer")
    write_brief(s, lanes, "2026-10-27", note="older")
    date, text = latest_brief(s)
    assert date == "2026-10-28" and text.startswith("# Brief 2026-10-28\n") and "newer" in text


def test_render_brief_done_window_is_render_time(store_root):
    """DONE: closed within 24 h before now, whatever the stamp's spelling; date names the file."""
    s = Store(store_root)
    lanes = LaneStore(s)
    now = _dt.datetime.now(_dt.timezone.utc)
    an_hour_ago = now - _dt.timedelta(hours=1)
    plus2 = _dt.timezone(_dt.timedelta(hours=2))
    stamps = {
        "Z-1": an_hour_ago.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "OFF-1": an_hour_ago.astimezone(plus2).isoformat(),          # +02:00 offset
        "NAIVE-1": an_hour_ago.replace(tzinfo=None).isoformat(),     # naive: read as UTC
        "OLD-1": (now - _dt.timedelta(hours=30)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "BAD-1": "not a stamp",
    }
    for item_id, stamp in stamps.items():
        _write_raw(store_root, Item(id=item_id, kind="task", state="done", title=item_id,
                                    created=stamp, updated=stamp))
    _write_raw(store_root, Item(id="DR-1", kind="task", state="dropped", title="DR-1",
                                created=stamps["Z-1"], updated=stamps["Z-1"]))
    # an old date argument does not move the window: it only names the file
    text = render_brief(s, lanes, "2020-01-01")
    assert sorted(_section(text, "DONE")) == [
        "- DR-1 · DR-1 · dropped", "- NAIVE-1 · NAIVE-1 · done",
        "- OFF-1 · OFF-1 · done", "- Z-1 · Z-1 · done"]


def test_brief_skips_laptop_items(store_root):
    s = Store(store_root)
    lanes = LaneStore(s)
    s.save(Item(id="lq_1", kind="ask", state="needs-owner", title="repo: allow Bash?",
                source="laptop", options=[Option("allow", "Allow"), Option("deny", "Deny")]))
    s.save(Item(id="lq_2", kind="ask", state="needs-owner", title="laptop done", source="laptop"))
    s.transition("lq_2", "done", by="owner", answer={"option_id": "done"})
    s.save(Item(id="lq_3", kind="ask", state="in-progress", title="odd", source="laptop"))
    s.save(Item(id="N-1", kind="ask", state="needs-owner", title="Pick"))
    text = render_brief(s, lanes, _today())
    assert "lq_" not in text
    assert _section(text, "NEEDS YOU") == ["- N-1 · - · Pick"]


def test_redacted_brief_leaves_out_private_bodies_notes_hosts(store_root, tmp_path):
    from dragonos.cards import trim
    from dragonos.store.projects import bootstrap
    roots = tmp_path / "roots"
    secret = roots / "secretproj"
    (secret / ".git").mkdir(parents=True)
    (secret / "CLAUDE.md").write_text("Private notes: never published.\n", encoding="utf-8")
    public = roots / "publicproj"
    (public / ".git").mkdir(parents=True)
    s = Store(store_root)
    lanes = LaneStore(s)
    bootstrap(s, [roots])
    by_slug = {p.slug: p for p in s.list_projects()}
    assert by_slug["secretproj"].private and not by_slug["publicproj"].private
    s.save(Item(id="PRIV-1", kind="ask", state="needs-owner", title="Private thing",
                project="secretproj"))
    long_title = "Public item " + "x" * 50 + " " + "word " * 12
    assert len(long_title) > 100
    s.save(Item(id="PUB-1", kind="ask", state="needs-owner", title=long_title, project="publicproj",
                body="the body says SECRET-MARKER-77 here",
                options=[Option("go", "Go ahead and do the longest thing possible", recommended=True)]))
    s.save(Item(id="W-1", kind="task", state="in-progress", title="Working", project="publicproj"))
    s.save(Item(id="D-1", kind="task", state="in-progress", title="Shipped"))
    s.transition("D-1", "done", by="owner", answer={"option_id": "go"})
    lanes.save(Lane(item_id="W-1", host="laptop-dev-1", cwd="/p", state="running", last_activity="a"))
    lanes.save(Lane(item_id="PRIV-1", host="laptop-dev-1", cwd="/p", state="idle", last_activity="b"))

    date = _today()
    text = render_brief(s, lanes, date, note="NOTE-MARKER", redacted=True)
    assert "PRIV-1" not in text
    assert "SECRET-MARKER-77" not in text
    assert "NOTE-MARKER" not in text and "From the orchestrator" not in text
    assert "laptop-dev-1" not in text and "host " not in text
    cut = trim(long_title, 90)[0]
    assert len(cut) <= 90 and cut in text and long_title not in text
    headings = [ln[3:] for ln in text.splitlines() if ln.startswith("## ")]
    assert tuple(headings) == SECTIONS
    label = trim("Go ahead and do the longest thing possible", 24)[0]
    assert _section(text, "NEEDS YOU") == [f"- PUB-1 · publicproj · {cut} · recommended: {label}"]
    assert _section(text, "DONE") == ["- D-1 · Shipped · go"]
    assert _section(text, "WATCHING") == ["- W-1 · in-progress · Working"]
    assert _section(text, "LANES") == ["- W-1 · running"]
    lanes.save(Lane(item_id="GHOST-9", host="vps", cwd="/p", state="running", last_activity="c"))
    s.save(Item(id="lq_7", kind="ask", state="in-progress", title="laptop", source="laptop"))
    lanes.save(Lane(item_id="lq_7", host="vps", cwd="/p", state="running", last_activity="d"))
    again = render_brief(s, lanes, date, redacted=True)
    assert _section(again, "LANES") == ["- W-1 · running"]   # no unknown or laptop item's id


def test_redacted_brief_title_newline_cannot_carry_body(store_root):
    s = Store(store_root)
    lanes = LaneStore(s)
    s.save(Item(id="N-1", kind="ask", state="needs-owner", title="Line one\nline two"))
    assert _section(render_brief(s, lanes, _today(), redacted=True), "NEEDS YOU") == [
        "- N-1 · - · Line one line two"]


def test_redacted_orchestrator_paused_keeps_no_reason(store_root):
    s = Store(store_root)
    lanes = LaneStore(s)
    lanes.save(Lane(item_id="orchestrator", host="laptop", cwd="/p", state="stopped",
                    orch={"paused": "daily budget spent"}))
    assert _section(render_brief(s, lanes, "2026-10-28", redacted=True), "LANES") == [
        "- orchestrator paused"]


def test_unredacted_brief_unchanged(store_root):
    s = Store(store_root)
    lanes = LaneStore(s)
    s.save(Item(id="N-1", kind="ask", state="needs-owner", title="Pick a thing\nsecond", project="proj",
                body="BODY", options=[Option(id="wait", label="Wait", recommended=True)]))
    s.save(Item(id="W-1", kind="task", state="in-progress", title="Working"))
    lanes.save(Lane(item_id="W-1", host="laptop", cwd="/p", state="idle", last_activity="b"))
    date = _today()
    default = render_brief(s, lanes, date, note="hello")
    assert render_brief(s, lanes, date, note="hello", redacted=False) == default
    assert "- N-1 · proj · Pick a thing\nsecond · recommended: Wait" in default
    assert "- W-1 · idle · host laptop" in default
    assert default.endswith("## From the orchestrator\n\nhello\n")


def test_notices_leave_needs_you_for_their_own_section(store_root):
    """v0.14.5: a one-option recommended flag is a notice; major, card-only and two-option flags stay decisions."""
    s = Store(store_root)
    lanes = LaneStore(s)
    ok = [Option(id="ok", label="OK", recommended=True)]
    s.save(Item(id="F-1", kind="flag", state="needs-owner", title="Notice", options=list(ok)))
    s.save(Item(id="F-2", kind="flag", state="needs-owner", title="Major", major=True, options=list(ok)))
    s.save(Item(id="F-3", kind="flag", state="needs-owner", title="Two",
                options=[Option(id="ok", label="OK", recommended=True), Option(id="no", label="No")]))
    s.save(Item(id="F-4", kind="flag", state="needs-owner", title="Not recommended",
                options=[Option(id="ok", label="OK")]))
    text = render_brief(s, lanes, _today())
    assert _section(text, "NOTICES") == ["- F-1 · - · Notice · recommended: OK"]
    assert sorted(_section(text, "NEEDS YOU")) == [
        "- F-2 · - · Major · recommended: OK", "- F-3 · - · Two · recommended: OK",
        "- F-4 · - · Not recommended"]
    red = render_brief(s, lanes, _today(), redacted=True)
    assert _section(red, "NOTICES") == ["- F-1 · - · Notice · recommended: OK"]
    assert len(_section(red, "NEEDS YOU")) == 3


def test_redacted_notices_hide_private_projects(store_root, tmp_path):
    from dragonos.store.projects import bootstrap
    roots = tmp_path / "roots"
    secret = roots / "secretproj"
    (secret / ".git").mkdir(parents=True)
    (secret / "CLAUDE.md").write_text("Private notes: never published.\n", encoding="utf-8")
    s = Store(store_root)
    lanes = LaneStore(s)
    bootstrap(s, [roots])
    assert {p.slug: p for p in s.list_projects()}["secretproj"].private
    s.save(Item(id="PRIV-2", kind="flag", state="needs-owner", title="Private notice", project="secretproj",
                options=[Option(id="ok", label="OK", recommended=True)]))
    text = render_brief(s, lanes, _today(), redacted=True)
    assert "PRIV-2" not in text and _section(text, "NOTICES") == ["- nothing"]


# -- v0.18.0: a card the waker pinned goes on top of one brief date -----------------------------------------------

def test_pinned_card_on_top_of_one_brief_date_only(store_root, monkeypatch):
    from dragonos import clock
    from dragonos.brief import TOP_SECTION
    today = {"d": "2026-11-07"}
    monkeypatch.setattr(clock, "local_today", lambda: today["d"])
    s = Store(store_root)
    lanes = LaneStore(s)
    s.save(Item(id="Q-1", kind="ask", state="needs-owner", title="Old question", project="proj",
                options=[Option("yes", "Yes", recommended=True), Option("no", "No")],
                extra={"brief_top": {"since": "2026-11-01T00:00:00Z", "pinned": "2026-11-07T06:30:00Z", "days": 6}}))
    s.save(Item(id="Q-2", kind="ask", state="needs-owner", title="Fresh question"))
    plain = render_brief(s, lanes, "2026-11-07")
    assert plain.splitlines()[2] == f"## {TOP_SECTION}"            # the first section
    assert _section(plain, TOP_SECTION) == ["- Q-1 · proj · Old question · recommended: Yes · unanswered 6 d"]
    assert _section(plain, "NEEDS YOU") == ["- Q-2 · - · Fresh question"]
    assert s.get("Q-1").extra["brief_top"].get("shown") is None   # render alone marks nothing
    redacted = render_brief(s, lanes, "2026-11-07", redacted=True)
    assert _section(redacted, TOP_SECTION) == ["- Q-1 · proj · Old question · recommended: Yes · unanswered 6 d"]
    write_brief(s, lanes, "2026-11-07")
    assert s.get("Q-1").extra["brief_top"]["shown"] == "2026-11-07"
    assert s.ledger_for("Q-1")[-1].endswith("brief: on top of the 2026-11-07 brief (once)")
    again = write_brief(s, lanes, "2026-11-07").read_text(encoding="utf-8")   # a rewrite the same day keeps it
    assert _section(again, TOP_SECTION)[0].startswith("- Q-1")
    today["d"] = "2026-11-08"
    nxt = write_brief(s, lanes, "2026-11-08").read_text(encoding="utf-8")     # the next day: back in NEEDS YOU
    assert f"## {TOP_SECTION}" not in nxt
    assert [ln[:5] for ln in _section(nxt, "NEEDS YOU")] == ["- Q-1", "- Q-2"]
    assert s.get("Q-1").extra["brief_top"]["shown"] == "2026-11-07"
    s.close()


def test_no_top_section_without_a_pin_and_answered_pins_drop_out(store_root):
    from dragonos.brief import TOP_SECTION
    s = Store(store_root)
    lanes = LaneStore(s)
    s.save(Item(id="Q-1", kind="ask", state="needs-owner", title="Q", options=[Option("yes", "Yes")],
                extra={"brief_top": {"since": "x", "days": 5}}))
    s.transition("Q-1", "done", by="owner", answer={"option_id": "yes"})
    text = render_brief(s, lanes, "2026-11-07")
    assert TOP_SECTION not in text and [h for h in text.splitlines() if h.startswith("## ")][0] == "## NEEDS YOU"
    s.close()


def test_only_a_brief_for_the_local_today_marks_a_pin_shown(store_root, monkeypatch):
    from dragonos import clock
    from dragonos.brief import AUTO_TOP, TOP_SECTION
    monkeypatch.setattr(clock, "local_today", lambda: "2026-11-07")
    s = Store(store_root)
    lanes = LaneStore(s)
    s.save(Item(id="Q-1", kind="ask", state="needs-owner", title="Old", options=[Option("yes", "Yes", True)],
                extra={"brief_top": {"since": "x", "days": 5, "auto": True}}))
    text = write_brief(s, lanes, "2026-11-06").read_text(encoding="utf-8")   # a brief for another date
    assert _section(text, TOP_SECTION) == [f"- Q-1 · - · Old · recommended: Yes · unanswered 5 d · {AUTO_TOP}"]
    assert "shown" not in s.get("Q-1").extra["brief_top"]
    write_brief(s, lanes, "2026-11-07")
    assert s.get("Q-1").extra["brief_top"]["shown"] == "2026-11-07"
    s.close()


def test_an_answer_by_dragonos_reads_distinctly_in_done(store_root):
    from dragonos.brief import AUTO_DONE
    s = Store(store_root)
    s.save(Item(id="Q-1", kind="ask", state="needs-owner", title="Auto", options=[Option("yes", "Yes", True)]))
    s.transition("Q-1", "done", by="dragonos", answer={"option_id": "yes", "text": "t", "by": "dragonos"})
    s.save(Item(id="Q-2", kind="ask", state="needs-owner", title="Mine", options=[Option("yes", "Yes", True)]))
    s.transition("Q-2", "done", by="owner", answer={"option_id": "yes"})
    text = render_brief(s, LaneStore(s), _today())
    assert f"- Q-1 · Auto · yes · {AUTO_DONE}" in _section(text, "DONE")
    assert "- Q-2 · Mine · yes" in _section(text, "DONE")
    assert AUTO_DONE in render_brief(s, LaneStore(s), _today(), redacted=True)
    s.close()


def test_write_brief_refuses_iso_week_and_compact_dates(store_root):
    """date.fromisoformat (3.11+) accepts 2026-W53-1 and 20261223; the file name sorts after every
    real brief and latest_brief would stay stuck on it (ISO week 53 of 2026 starts 2026-12-28)."""
    import pytest
    s = Store(store_root)
    lanes = LaneStore(s)
    for bad in ("2026-W53-1", "2026W531", "20261223", "2026-12-23T00:00", "2026-02-30", "../x"):
        with pytest.raises(ValueError):
            write_brief(s, lanes, bad)
    assert not (s.root / "briefs").exists() or not list((s.root / "briefs").glob("*.md"))


def test_latest_brief_ignores_files_not_named_by_a_date(store_root):
    s = Store(store_root)
    lanes = LaneStore(s)
    write_brief(s, lanes, "2026-12-30", note="real")
    (s.root / "briefs" / "2026-W53-1.md").write_text("# stray\n", encoding="utf-8")
    (s.root / "briefs" / "notes.md").write_text("# stray\n", encoding="utf-8")
    date, text = latest_brief(s)
    assert date == "2026-12-30" and "real" in text
