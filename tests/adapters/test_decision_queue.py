import hashlib

import pytest

from dragonos.adapters.decision_queue import (CARD_CLASSES, card_class, import_file, parse, project_file,
                                              project_file_detail)
from dragonos.config import DEFAULT_SURFACE
from dragonos.store.store import Store
from surfaces import OWNER


def test_parse_garden_ops(fixture_garden_ops):
    items = parse(fixture_garden_ops.read_text(encoding="utf-8"), source_path=str(fixture_garden_ops))
    by = {i.extra["queue_id"]: i for i in items}
    assert by["OPS-1"].state == "needs-owner" and by["OPS-1"].kind == "ask"
    assert by["OPS-1"].title.startswith("Water the tomato beds")
    assert by["OPS-1"].extra["nonce"] == "4KPZ" and by["OPS-1"].extra["if_silent"] == "hold"
    assert by["PLOT-2"].state == "done"


def test_parse_card_class_detected(fixture_lib):
    items = parse(fixture_lib.read_text(encoding="utf-8"), source_path=str(fixture_lib), surface=OWNER)
    assert items[0].extra["queue_id"] == "LIB-004" and items[0].kind == "approval"
    assert items[0].klass == "listing"  # "Poster contest submit"


def test_status_note_card_word_does_not_make_approval():
    line = ("AB-1 · tidy the inbox · proposed: two rules · status 2026-10-28: "
            "owner will pay later; legal said ok · if silent: hold")
    (item,) = parse(f"## Open\n\n{line}\n", source_path="x/decision-queue.md", surface=OWNER)
    assert item.kind == "ask" and item.klass is None
    assert item.extra["notes"] == ["status 2026-10-28: owner will pay later; legal said ok"]


@pytest.mark.parametrize("text, klass", [
    ("print shop listing", "listing"),
    ("submit to print shop", "listing"),
    ("print shop go", None),
    ("storefront", None),
    ("card reader refund", "money"),
    ("card reader", None),
    ("house rules", None),
    ("set the price", "pricing"),
    ("rotate the connector", "config"),
])
def test_generic_classes(text, klass):
    """v0.12.0 D10: the generic default table carries no owner product word."""
    assert card_class(text) == klass
    assert CARD_CLASSES == DEFAULT_SURFACE.card_classes


@pytest.mark.parametrize("text, klass", [
    ("print shop go", "listing"),
    ("storefront", "listing"),
    ("card reader", "money"),
    ("house rules", "config"),
])
def test_owner_classes(text, klass):
    assert card_class(text, surface=OWNER) == klass


def test_same_id_two_sources(store_root, fixture_garden_ops, tmp_path):
    s = Store(store_root)
    copy = tmp_path / "wt" / "decision-queue.md"; copy.parent.mkdir(); copy.write_text(fixture_garden_ops.read_text(encoding="utf-8"), encoding="utf-8")
    import_file(s, fixture_garden_ops); import_file(s, copy)
    ops1 = [i for i in s.list_items() if i.extra["queue_id"] == "OPS-1"]
    assert len(ops1) == 2 and ops1[0].id != ops1[1].id


def test_reimport_keeps_state_adds_note(store_root, fixture_garden_ops, tmp_path):
    s = Store(store_root); f = tmp_path / "decision-queue.md"
    f.write_text(fixture_garden_ops.read_text(encoding="utf-8"), encoding="utf-8"); import_file(s, f)
    key = next(i for i in s.list_items() if i.extra["queue_id"] == "OPS-1")
    s.transition(key.id, "done", by="owner", answer={"option_id": "yes"})
    f.write_text(f.read_text(encoding="utf-8").replace("if silent: hold · nonce: 4KPZ", "if silent: hold · status 2026-10-28: routine edited · nonce: 4KPZ"), encoding="utf-8")
    assert import_file(s, f) == (0, 1)
    again = s.get(key.id); assert again.state == "done" and "[re-import" in again.body
    assert again.answer == {"option_id": "yes"}
    assert "status 2026-10-28: routine edited" in again.extra["notes"]
    assert "by: adapter:decision-queue" in s.ledger_tail(1)[0]


def test_projection_moves_line_and_keeps_nonce(store_root, fixture_garden_ops, tmp_path):
    s = Store(store_root); f = tmp_path / "decision-queue.md"
    f.write_text(fixture_garden_ops.read_text(encoding="utf-8"), encoding="utf-8"); import_file(s, f)
    item = next(i for i in s.list_items() if i.extra["queue_id"] == "OPS-1")
    s.transition(item.id, "done", by="owner", answer={"option_id": "yes", "text": "go"})
    assert project_file(s, f) == 1
    text = f.read_text(encoding="utf-8")
    open_part, resolved_part = text.split("## Resolved")
    assert "OPS-1 ·" not in open_part and "nonce: 4KPZ" in resolved_part and "· answer: yes — go · via: dragonos" in resolved_part


# -- beyond the brief: id scheme, real-line fields, byte preservation ---------

def test_id_scheme_and_fields(fixture_garden_ops):
    src = str(fixture_garden_ops)
    items = parse(fixture_garden_ops.read_text(encoding="utf-8"), source_path=src)
    ops1 = next(i for i in items if i.extra["queue_id"] == "OPS-1")
    digest = hashlib.sha1(fixture_garden_ops.as_posix().encode("utf-8")).hexdigest()[:8]
    assert ops1.id == f"OPS-1@{digest}"
    assert ops1.source == "decision-queue" and ops1.source_path == src
    assert ops1.project is None  # parse() knows no projects; import_file resolves the slug
    assert [o.id for o in ops1.options] == ["yes", "no", "hold"] and ops1.options[0].recommended
    assert ops1.extra["proposed"].startswith("amend `rota/watering.md`")
    assert ops1.body.startswith("OPS-1 · Water the tomato") and "\r" not in ops1.body
    # the same queue id also appears under Resolved (an older OPS-1); the Open one wins
    assert sum(1 for i in items if i.extra["queue_id"] == "OPS-1") == 1
    port2 = next(i for i in items if i.extra["queue_id"] == "PLOT-2")
    assert port2.options == [] and port2.extra["nonce"].startswith("8RVN")


def test_project_is_owning_project_slug(store_root, tmp_path, fixture_lib):
    from dragonos.store.projects import Project
    s = Store(store_root)
    outer = tmp_path / "Juniper"
    inner = outer / "Notes" / "Juniper"
    s.save_project(Project(slug="juniper", path=outer.as_posix(), name="Juniper"))
    s.save_project(Project(slug="juniper-2", path=inner.as_posix(), name="Juniper"))
    s.save_project(Project(slug="acorn", path=(tmp_path / "Acorn").as_posix(), name="Acorn"))
    f = inner / "ops" / "decision-queue.md"
    f.parent.mkdir(parents=True)
    f.write_bytes(fixture_lib.read_bytes())
    import_file(s, f, surface=OWNER)
    items = s.list_items()
    assert {i.project for i in items} == {"juniper-2"}  # longest prefix, slug not dir name
    assert next(i for i in items if i.extra["queue_id"] == "LIB-004").klass == "listing"
    assert {i.id for i in s.list_items(project="juniper-2")} == {i.id for i in items}
    g = tmp_path / "JuniperX" / "decision-queue.md"  # a name prefix is not a path prefix
    g.parent.mkdir()
    g.write_bytes(fixture_lib.read_bytes())
    import_file(s, g)
    assert {i.project for i in s.list_items() if i.source_path == g.resolve().as_posix()} == {None}
    h = tmp_path / "elsewhere" / "decision-queue.md"
    h.parent.mkdir()
    h.write_bytes(fixture_lib.read_bytes())
    import_file(s, h, project="juniper")  # an explicit slug wins
    assert {i.project for i in s.list_items() if i.source_path == h.resolve().as_posix()} == {"juniper"}


def test_projection_preserves_other_bytes(store_root, fixture_garden_ops, tmp_path):
    s = Store(store_root); f = tmp_path / "decision-queue.md"
    # force CRLF (the real file's endings) whatever the checkout did to the fixture
    original = fixture_garden_ops.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    f.write_bytes(original); import_file(s, f)
    assert project_file(s, f) == 0 and f.read_bytes() == original
    item = next(i for i in s.list_items() if i.extra["queue_id"] == "OPS-1")
    s.transition(item.id, "dropped", by="owner")
    assert project_file(s, f) == 1
    after = f.read_bytes()
    assert b"\r\n" in after and after.count(b"\n") == after.count(b"\r\n")
    moved = next(ln for ln in after.decode("utf-8").split("\r\n") if "via: dragonos" in ln)
    assert "· answer: dropped · via: dragonos" in moved and "nonce: 4KPZ" in moved
    other = [ln for ln in after.decode("utf-8").split("\r\n") if ln != moved]
    expected = [ln for ln in original.decode("utf-8").split("\r\n") if not ln.startswith("OPS-1 · ") or "APPROVED" in ln]
    assert other == expected
    assert project_file(s, f) == 0


def test_projection_creates_resolved_section(store_root, tmp_path):
    s = Store(store_root); f = tmp_path / "decision-queue.md"
    f.write_bytes("## Open\n\nAB-1 · set the price · nonce: ZZ\nAB-2 · other · by: fri".encode("utf-8"))
    import_file(s, f, surface=OWNER)
    item = next(i for i in s.list_items() if i.extra["queue_id"] == "AB-1")
    assert item.kind == "approval" and item.klass == "pricing"
    s.transition(item.id, "done", by="owner", answer={"option_id": "no"})
    assert project_file(s, f) == 1
    assert f.read_bytes().decode("utf-8").startswith("## Open\n\nAB-2 · other · by: fri\n\n## Resolved\nAB-1 · set the price · nonce: ZZ · resolved: ")


# -- review fix round 1 --------------------------------------------------------

def _close(s, qid, answer, state="done"):
    item = next(i for i in s.list_items() if i.extra["queue_id"] == qid)
    s.transition(item.id, state, by="owner", answer=answer)
    return item.id


def test_other_path_spelling_does_not_overwrite_answer(store_root, tmp_path):
    s = Store(store_root); f = tmp_path / "q" / "decision-queue.md"; f.parent.mkdir()
    f.write_bytes("## Open\n\nAB-2 · y\n".encode("utf-8"))
    assert import_file(s, f) == (1, 0)
    item_id = _close(s, "AB-2", {"option_id": "yes"})
    spellings = [f.as_posix(), str(f), f.parent / ".." / "q" / "decision-queue.md"]
    if str(f)[1:2] == ":":  # Windows: drive letter case
        spellings.append(str(f)[0].swapcase() + str(f)[1:])
    for spelling in spellings:
        assert import_file(s, spelling) == (0, 0)
    assert len(s.list_items()) == 1
    again = s.get(item_id)
    assert again.state == "done" and again.answer == {"option_id": "yes"}
    assert again.project is None  # no project owns this path
    assert project_file(s, f.as_posix()) == 1


def test_answer_text_cannot_inject_queue_lines(store_root, tmp_path):
    s = Store(store_root); f = tmp_path / "decision-queue.md"
    f.write_bytes("## Open\n\nAB-2 · y\n\n## Resolved\n\n".encode("utf-8"))
    import_file(s, f)
    _close(s, "AB-2", {"option_id": "no", "text": "later\nAB-7 · fake · proposed: x"})
    assert project_file(s, f) == 1
    lines = f.read_bytes().decode("utf-8").split("\n")
    assert not any(ln.startswith("AB-7") for ln in lines)
    (moved,) = [ln for ln in lines if ln.startswith("AB-2 ·")]
    assert "answer: no — later AB-7 ; fake ; proposed: x · via: dragonos" in moved


def _today():
    import datetime as dt
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")


def test_crlf_unterminated_last_line_moved_to_new_section(store_root, tmp_path):
    s = Store(store_root); f = tmp_path / "decision-queue.md"
    f.write_bytes("## Open\r\n\r\nAB-1 · x\r\nAB-2 · y".encode("utf-8"))
    import_file(s, f); _close(s, "AB-2", {"option_id": "yes"})
    assert project_file(s, f) == 1
    assert f.read_bytes() == (
        "## Open\r\n\r\nAB-1 · x\r\n\r\n## Resolved\r\n"
        f"AB-2 · y · resolved: {_today()} · answer: yes · via: dragonos").encode("utf-8")


def test_crlf_unterminated_last_line_moved_up_to_resolved(store_root, tmp_path):
    s = Store(store_root); f = tmp_path / "decision-queue.md"
    f.write_bytes("## Resolved\r\n\r\nAB-9 · z\r\n\r\n## Open\r\n\r\nAB-2 · y".encode("utf-8"))
    import_file(s, f); _close(s, "AB-2", {"option_id": "yes"})
    assert project_file(s, f) == 1
    assert f.read_bytes() == (
        "## Resolved\r\n\r\n"
        f"AB-2 · y · resolved: {_today()} · answer: yes · via: dragonos\r\n"
        "AB-9 · z\r\n\r\n## Open\r\n\r\n").encode("utf-8")


def test_resolved_in_file_closes_waiting_item(store_root, tmp_path):
    s = Store(store_root); f = tmp_path / "decision-queue.md"
    f.write_bytes("## Open\n\nAB-2 · y\n\n## Resolved\n\n".encode("utf-8"))
    import_file(s, f)
    item_id = next(i.id for i in s.list_items())
    line = "AB-2 · y · RESOLVED by routine"
    f.write_bytes(f"## Open\n\n## Resolved\n\n{line}\n".encode("utf-8"))
    assert import_file(s, f) == (0, 1)
    item = s.get(item_id)
    assert item.state == "done" and item.answer == {"option_id": "resolved-in-file"}
    assert item.body.endswith(f"\n\n[resolved-in-file {_today()}] {line}")
    assert s.ledger_tail(1)[0].endswith("by: adapter:decision-queue · resolved in file")
    assert import_file(s, f) == (0, 0)


# -- final review: C1 (re-opened / reused queue ids) ---------------------------

def _qitem(s, qid):
    return next(i for i in s.list_items() if i.extra["queue_id"] == qid)


def test_projected_item_reopened_by_new_open_line_not_auto_resolved(store_root, tmp_path):
    s = Store(store_root); f = tmp_path / "decision-queue.md"
    f.write_bytes("## Open\n\nAB-1 · first ask · nonce: N1\n\n## Resolved\n\n".encode("utf-8"))
    import_file(s, f)
    item_id = _close(s, "AB-1", {"option_id": "yes", "text": "go"})
    assert project_file(s, f) == 1
    assert s.get(item_id).extra["projected"] == {"date": _today(), "nonce": "N1"}
    # a routine reuses the id with a new ask and a new nonce
    text = f.read_bytes().decode("utf-8").replace(
        "## Open\n\n", "## Open\n\nAB-1 · second ask · nonce: N2\n")
    f.write_bytes(text.encode("utf-8"))
    before = f.read_bytes()
    assert project_file(s, f) == 0 and f.read_bytes() == before  # never auto-resolved
    assert import_file(s, f) == (0, 1)
    item = s.get(item_id)
    assert item.state == "needs-owner" and item.answer is None
    assert item.extra["previous_answer"] == {"option_id": "yes", "text": "go"}
    assert item.extra["nonce"] == "N2" and "projected" not in item.extra
    assert item.body.endswith(f"\n\n[re-opened {_today()}] AB-1 · second ask · nonce: N2")
    assert [o.id for o in item.options] == ["yes", "no", "hold"]
    assert s.ledger_tail(1)[0].endswith("done→needs-owner · by: adapter:decision-queue · re-opened in file")
    assert project_file(s, f) == 0 and f.read_bytes() == before
    assert import_file(s, f) == (0, 0)  # stable: no re-import note for the same line
    # answering the new ask projects the new line only
    s.transition(item_id, "done", by="owner", answer={"option_id": "no"})
    assert project_file(s, f) == 1
    lines = f.read_bytes().decode("utf-8").split("\n")
    assert sum(1 for ln in lines if ln.startswith("AB-1 · second ask · nonce: N2 · resolved:")) == 1
    assert s.get(item_id).extra["projected"]["nonce"] == "N2"


def test_id_first_seen_under_resolved_reopens_and_is_never_projected(store_root, tmp_path):
    s = Store(store_root); f = tmp_path / "decision-queue.md"
    f.write_bytes("## Open\n\n## Resolved\n\nAB-3 · old ask · nonce: OLD · done 2026-09\n".encode("utf-8"))
    import_file(s, f)
    item = _qitem(s, "AB-3")
    assert item.state == "done" and item.answer is None
    f.write_bytes(("## Open\n\nAB-3 · new ask · nonce: NEW\n\n## Resolved\n\n"
                   "AB-3 · old ask · nonce: OLD · done 2026-09\n").encode("utf-8"))
    before = f.read_bytes()
    assert project_file(s, f) == 0 and f.read_bytes() == before
    assert import_file(s, f) == (0, 1)
    item = s.get(item.id)
    assert item.state == "needs-owner" and item.extra["nonce"] == "NEW"
    assert project_file(s, f) == 0 and f.read_bytes() == before


def test_id_first_seen_under_resolved_reopens_without_nonce(store_root, tmp_path):
    s = Store(store_root); f = tmp_path / "decision-queue.md"
    f.write_bytes("## Resolved\n\nAB-3 · old ask\n".encode("utf-8"))
    import_file(s, f)
    f.write_bytes("## Open\n\nAB-3 · new ask\n\n## Resolved\n\nAB-3 · old ask\n".encode("utf-8"))
    before = f.read_bytes()
    assert project_file(s, f) == 0 and f.read_bytes() == before
    assert import_file(s, f) == (0, 1)
    assert _qitem(s, "AB-3").state == "needs-owner"


def test_answered_then_nonce_changed_is_reopened_not_projected(store_root, tmp_path):
    s = Store(store_root); f = tmp_path / "decision-queue.md"
    f.write_bytes("## Open\n\nAB-1 · ask · nonce: N1\n".encode("utf-8"))
    import_file(s, f)
    item_id = _close(s, "AB-1", {"option_id": "yes"})
    f.write_bytes("## Open\n\nAB-1 · ask again · nonce: N2\n".encode("utf-8"))
    before = f.read_bytes()
    assert project_file(s, f) == 0 and f.read_bytes() == before  # (c) nonce differs
    assert import_file(s, f) == (0, 1)  # (d) re-opened
    assert s.get(item_id).state == "needs-owner"


def test_answered_same_nonce_still_projects(store_root, tmp_path):
    s = Store(store_root); f = tmp_path / "decision-queue.md"
    f.write_bytes("## Open\n\nAB-1 · ask · nonce: N1\n".encode("utf-8"))
    import_file(s, f)
    _close(s, "AB-1", {"option_id": "yes"})
    assert import_file(s, f) == (0, 0)  # same line, same nonce: no re-open
    assert project_file(s, f) == 1


def test_empty_option_id_never_projected(store_root, tmp_path):
    s = Store(store_root); f = tmp_path / "decision-queue.md"
    f.write_bytes("## Open\n\nAB-1 · ask\nAB-2 · other\nAB-4 · fourth\n".encode("utf-8"))
    import_file(s, f)
    _close(s, "AB-1", {"option_id": ""})
    _close(s, "AB-2", {"text": "no option"})
    _close(s, "AB-4", {"option_id": "resolved-in-file"})
    before = f.read_bytes()
    assert project_file(s, f) == 0 and f.read_bytes() == before


def test_dropped_still_projects_as_dropped(store_root, tmp_path):
    s = Store(store_root); f = tmp_path / "decision-queue.md"
    f.write_bytes("## Open\n\nAB-1 · ask\n".encode("utf-8"))
    import_file(s, f)
    item_id = _close(s, "AB-1", None, state="dropped")
    assert project_file(s, f) == 1
    assert "· answer: dropped · via: dragonos" in f.read_bytes().decode("utf-8")
    assert s.get(item_id).extra["projected"] == {"date": _today(), "nonce": None}


# -- final review: I2 (projection reports the repo branch) ---------------------

def test_project_file_detail_reports_branch(store_root, tmp_path):
    from dragonos.adapters.decision_queue import project_file_detail, repo_branch
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/feature/x\n", encoding="utf-8")
    f = repo / "ops" / "decision-queue.md"; f.parent.mkdir()
    f.write_bytes("## Open\n\nAB-1 · ask\nAB-2 · other\n".encode("utf-8"))
    s = Store(store_root); import_file(s, f)
    _close(s, "AB-2", {"option_id": "yes"})
    result = project_file_detail(s, f)
    assert result.moved == ["AB-2"] and result.count == 1 and result.branch == "feature/x"
    again = project_file_detail(s, f)
    assert again.moved == [] and again.count == 0 and again.branch == "feature/x"
    # a worktree: .git is a file pointing at the real git dir
    wt = tmp_path / "wt"; wt.mkdir()
    gitdir = tmp_path / "repo" / ".git" / "worktrees" / "wt"; gitdir.mkdir(parents=True)
    (gitdir / "HEAD").write_text("ref: refs/heads/feat/x\n", encoding="utf-8")
    (wt / ".git").write_text(f"gitdir: {gitdir.as_posix()}\n", encoding="utf-8")
    assert repo_branch(wt / "decision-queue.md") == "feat/x"
    (gitdir / "HEAD").write_text("0123456789abcdef0123456789abcdef01234567\n", encoding="utf-8")
    assert repo_branch(wt / "decision-queue.md") == "detached at 0123456"


def test_missed_projection_marks_item_and_reopen_on_nonceless_reuse(store_root, tmp_path):
    # OPS-9 has no nonce (an LIB-style queue). Owner answers it while its line is
    # still Open, but the projection runs after a routine already moved the line
    # to Resolved. Then the routine reuses OPS-9 for a new ask, still without a nonce.
    f = tmp_path / "decision-queue.md"
    f.write_text("## Open\n\nOPS-9 · old ask · proposed: a · by: 2026-10-01 · if silent: hold\n", encoding="utf-8")
    s = Store(store_root); import_file(s, f)
    item = next(i for i in s.list_items() if i.extra["queue_id"] == "OPS-9")
    s.transition(item.id, "done", by="owner", answer={"option_id": "yes", "text": ""})
    f.write_text("## Open\n\n## Resolved\n\nOPS-9 · old ask · proposed: a · by: 2026-10-01 · if silent: hold · resolved: 2026-10-02\n", encoding="utf-8")
    result = project_file_detail(s, f)
    assert result.moved == [] and result.skipped == {"OPS-9": "not under ## Open"}
    assert s.get(item.id).extra["projected"] == {"missed": result.skipped_date}
    f.write_text("## Open\n\nOPS-9 · new ask · proposed: b · by: 2026-10-20 · if silent: hold\n", encoding="utf-8")
    import_file(s, f)
    again = s.get(item.id)
    assert again.state == "needs-owner" and again.title == "new ask"
    assert again.extra["previous_answer"] == {"option_id": "yes", "text": ""}
    assert project_file_detail(s, f).moved == [] and "via: dragonos" not in f.read_text(encoding="utf-8")


def test_nonce_changed_is_reported_as_skipped(store_root, tmp_path):
    f = tmp_path / "decision-queue.md"
    f.write_text("## Open\n\nOPS-3 · ask · proposed: a · by: 2026-10-01 · if silent: hold · nonce: AAAA\n", encoding="utf-8")
    s = Store(store_root); import_file(s, f)
    item = next(i for i in s.list_items() if i.extra["queue_id"] == "OPS-3")
    s.transition(item.id, "done", by="owner", answer={"option_id": "yes", "text": ""})
    f.write_text("## Open\n\nOPS-3 · ask · proposed: a · by: 2026-10-01 · if silent: hold · nonce: BBBB\n", encoding="utf-8")
    result = project_file_detail(s, f)
    assert result.skipped == {"OPS-3": "nonce changed"}
    assert s.get(item.id).extra["projected"] == {"missed": result.skipped_date}


# -- final whole-branch review: I3 (an orchestrator note is not a file line) ----

def test_orchestrator_note_does_not_trigger_reimport(store_root, tmp_path):
    from dragonos.orchestrator.tools import _stamp
    f = tmp_path / "decision-queue.md"
    f.write_text("## Open\n\nAB-5 · an ask · proposed: a · if silent: hold\n", encoding="utf-8")
    s = Store(store_root)
    assert import_file(s, f) == (1, 0)
    item = _qitem(s, "AB-5")
    item.body += _stamp("recommend a: cheapest")
    s.save(item)
    assert import_file(s, f) == (0, 0)
    assert not any("re-import" in ln for ln in s.ledger_tail(50))
    f.write_text("## Open\n\nAB-5 · an ask · proposed: b · if silent: hold\n", encoding="utf-8")
    assert import_file(s, f) == (0, 1)
    again = s.get(item.id)
    again.body += _stamp("second note")
    s.save(again)
    assert import_file(s, f) == (0, 0)


# -- Plan 5 Task 4: project-relative source_path ------------------------------

_Q = "## Open\n\nOPS-1 · Pick a colour · proposed: blue · nonce: n1\n\n## Resolved\n"


def test_import_with_base_stores_relative_source_path(store_root, tmp_path):
    d = tmp_path / "garden-ops"; d.mkdir()
    f = d / "decision-queue.md"; f.write_text(_Q, encoding="utf-8")
    s = Store(store_root)
    assert import_file(s, f, project="garden-ops", base=d) == (1, 0)
    item = _qitem(s, "OPS-1")
    assert item.source_path == "decision-queue.md" and item.project == "garden-ops"
    digest = hashlib.sha1(b"garden-ops/decision-queue.md").hexdigest()[:8]
    assert item.id == f"OPS-1@{digest}"
    assert import_file(s, f, project="garden-ops", base=d) == (0, 0)


def test_same_relative_path_two_projects_two_items(store_root, tmp_path):
    s = Store(store_root)
    for slug in ("garden-ops", "juniper"):
        d = tmp_path / slug; d.mkdir()
        (d / "decision-queue.md").write_text(_Q, encoding="utf-8")
        assert import_file(s, d / "decision-queue.md", project=slug, base=d) == (1, 0)
    ops1 = [i for i in s.list_items() if i.extra["queue_id"] == "OPS-1"]
    assert len(ops1) == 2 and ops1[0].id != ops1[1].id
    assert {i.project for i in ops1} == {"garden-ops", "juniper"}


def test_box_reimport_keeps_migrated_ids(store_root, tmp_path):
    from types import SimpleNamespace

    from dragonos.desk.answers import answer_item
    from dragonos.store.projects import Project
    laptop = tmp_path / "laptop" / "garden-ops"; laptop.mkdir(parents=True)
    box = tmp_path / "box" / "repos" / "garden-ops"; box.mkdir(parents=True)
    (laptop / "decision-queue.md").write_text(_Q, encoding="utf-8")
    s = Store(store_root)
    s.save_project(Project(slug="garden-ops", path=laptop.as_posix(), name="garden-ops"))
    # imported on the laptop: absolute source_path, id from the absolute path
    assert import_file(s, laptop / "decision-queue.md", project="garden-ops") == (1, 0)
    item = _qitem(s, "OPS-1")
    first_id = item.id
    assert item.source_path == (laptop / "decision-queue.md").resolve().as_posix()
    # migrated to the box: import-store relativizes it and names both directories
    item.source_path = "decision-queue.md"
    s.save(item)
    s.save_project(Project(slug="garden-ops", path=laptop.as_posix(), name="garden-ops",
                           paths={"laptop": laptop.as_posix(), "vps": box.as_posix()}))
    (box / "decision-queue.md").write_text(_Q, encoding="utf-8")
    assert import_file(s, box / "decision-queue.md", project="garden-ops", base=box) == (0, 0)
    assert [i.id for i in s.list_items() if i.extra["queue_id"] == "OPS-1"] == [first_id]
    runner = SimpleNamespace(cfg=SimpleNamespace(host_role="vps"), live_ids=lambda: set(),
                             notify_owner_action=lambda note: None)
    reply = answer_item(s, runner, first_id, "yes", "", "desk")
    assert "queue_file" not in reply
    text = (box / "decision-queue.md").read_text(encoding="utf-8")
    assert "OPS-1 · Pick a colour" in text.split("## Resolved")[1]
    assert "via: dragonos" in text
    assert (laptop / "decision-queue.md").read_text(encoding="utf-8") == _Q


def test_base_import_matches_legacy_absolute_items(store_root, tmp_path):
    """A laptop store's items keep their absolute source_path: an import with ``base``
    finds them (no duplicate) and the answer still projects."""
    d = tmp_path / "garden-ops"; d.mkdir()
    f = d / "decision-queue.md"; f.write_text(_Q, encoding="utf-8")
    s = Store(store_root)
    assert import_file(s, f, project="garden-ops") == (1, 0)
    assert import_file(s, f, project="garden-ops", base=d) == (0, 0)
    item = _qitem(s, "OPS-1")
    s.transition(item.id, "done", by="owner", answer={"option_id": "yes", "text": ""})
    assert project_file_detail(s, f, base=d).moved == ["OPS-1"]


# -- Plan 5c Task 2 (C1): a polished card never outlives the ask it described ----------------

_CARD = {"question": "Which colour?", "why": "", "by": "orchestrator", "at": "2026-10-30T09:00:00+00:00",
         "options": [{"id": "yes", "label": "Go blue"}, {"id": "no", "label": "Not blue"},
                     {"id": "hold", "label": "Wait"}]}


def _with_card(s, qid):
    item = _qitem(s, qid)
    item.extra["card"] = dict(_CARD)
    s.save(item)
    return item.id


def test_reopen_pops_card(store_root, tmp_path):
    s = Store(store_root); f = tmp_path / "decision-queue.md"
    f.write_bytes("## Open\n\nAB-1 · Pick a colour · proposed: blue · nonce: N1\n".encode("utf-8"))
    import_file(s, f)
    item_id = _with_card(s, "AB-1")
    _close(s, "AB-1", {"option_id": "yes"})
    assert import_file(s, f) == (0, 0) and "card" in s.get(item_id).extra   # same line: kept
    f.write_bytes("## Open\n\nAB-1 · Pick a shape · proposed: round · nonce: N2\n".encode("utf-8"))
    assert import_file(s, f) == (0, 1)
    item = s.get(item_id)
    assert item.state == "needs-owner" and item.title == "Pick a shape"
    assert "card" not in item.extra


def test_reopen_after_resolved_in_file_pops_card(store_root, tmp_path):
    s = Store(store_root); f = tmp_path / "decision-queue.md"
    f.write_bytes("## Open\n\nAB-1 · Pick a colour · nonce: N1\n".encode("utf-8"))
    import_file(s, f)
    item_id = _with_card(s, "AB-1")
    f.write_bytes("## Open\n\n## Resolved\n\nAB-1 · Pick a colour · nonce: N1 · done\n".encode("utf-8"))
    import_file(s, f)
    assert s.get(item_id).state == "done"
    f.write_bytes("## Open\n\nAB-1 · Pick again · nonce: N2\n".encode("utf-8"))
    assert import_file(s, f) == (0, 1)
    assert s.get(item_id).state == "needs-owner" and "card" not in s.get(item_id).extra


def test_reimport_title_change_pops_card(store_root, tmp_path):
    s = Store(store_root); f = tmp_path / "decision-queue.md"
    f.write_bytes("## Open\n\nAB-1 · Pick a colour · proposed: blue · nonce: N1\n".encode("utf-8"))
    import_file(s, f)
    item_id = _with_card(s, "AB-1")
    assert import_file(s, f) == (0, 0) and s.get(item_id).extra["card"] == _CARD   # unchanged line
    # another field on the same line (same title, same proposed): re-imported, card kept
    f.write_bytes("## Open\n\nAB-1 · Pick a colour · proposed: blue · by: friday · nonce: N1\n"
                  .encode("utf-8"))
    assert import_file(s, f) == (0, 1) and s.get(item_id).extra["card"] == _CARD
    # proposed changed, same nonce: the card described the old ask
    f.write_bytes("## Open\n\nAB-1 · Pick a colour · proposed: green · nonce: N1\n".encode("utf-8"))
    assert import_file(s, f) == (0, 1)
    assert "card" not in s.get(item_id).extra
    # title changed, same nonce
    _with_card(s, "AB-1")
    f.write_bytes("## Open\n\nAB-1 · Pick a hue · proposed: green · nonce: N1\n".encode("utf-8"))
    assert import_file(s, f) == (0, 1)
    item = s.get(item_id)
    assert item.state == "needs-owner" and "card" not in item.extra


# -- v0.12.0 D3 (spec G7): the `done when:` key -------------------------------------------------

def test_queue_done_when_key():
    line = ("AB-7 · ship the engine log · done when: a log line in docs/log/engine.md; branch pushed"
            " · nonce: x")
    (item,) = parse(f"## Open\n\n{line}\n", source_path="x/decision-queue.md")
    assert item.title == "ship the engine log"
    assert item.extra["nonce"] == "x" and item.extra["notes"] == []
    assert item.extra["rubric"] == [
        {"id": "r1", "text": "a log line in docs/log/engine.md", "met": None, "evidence": ""},
        {"id": "r2", "text": "branch pushed", "met": None, "evidence": ""}]
    assert "done_when" not in item.extra
    (plain,) = parse("## Open\n\nAB-8 · no rubric here · nonce: y\n", source_path="x/decision-queue.md")
    assert "rubric" not in plain.extra


# -- v0.15.1: a letter suffix on the queue number (BIK-014r) ----------------------------------------

def test_letter_suffix_id_imports_answers_and_projects(store_root, tmp_path):
    s = Store(store_root); f = tmp_path / "decision-queue.md"
    f.write_bytes(("## Open\n\nBIK-014 · old ask · nonce: A1\nBIK-014r · revised ask · nonce: IV6T\n"
                   "\n## Resolved\n").encode("utf-8"))
    assert import_file(s, f) == (2, 0)
    by_qid = {i.extra["queue_id"]: i for i in s.list_items()}
    assert set(by_qid) == {"BIK-014", "BIK-014r"}               # two items, the letter is part of the id
    rev = by_qid["BIK-014r"]
    assert rev.id.startswith("BIK-014r@") and rev.title == "revised ask" and rev.state == "needs-owner"
    _close(s, "BIK-014r", {"option_id": "yes"})
    assert project_file(s, f) == 1
    open_part, resolved_part = f.read_text(encoding="utf-8").split("## Resolved")
    assert "BIK-014r ·" not in open_part and "BIK-014 · old ask" in open_part
    assert "BIK-014r · revised ask · nonce: IV6T · resolved:" in resolved_part
    assert s.get(by_qid["BIK-014"].id).state == "needs-owner"   # its sibling is untouched
    assert import_file(s, f) == (0, 0) and s.get(rev.id).state == "done"


@pytest.mark.parametrize("line", ["BIK-14R · upper", "BIK-14rr · two letters", "BIK-r · no number",
                                  "BIK-14r1 · digit after", "BIK-14r· no space"])
def test_letter_suffix_stays_narrow(line):
    assert parse(f"## Open\n\n{line}\n", source_path="x/decision-queue.md") == []


# -- v0.18.0: the line's own class, and a re-import that follows the line ----------------------------------------------

def test_line_class_field_can_only_make_a_card_stricter():
    text = ("## Open\n\n"
            "AB-1 · tidy the inbox · proposed: two rules · class: other · nonce: A\n"
            "AB-2 · tidy the inbox · proposed: two rules · class: Customer_Text · nonce: B\n"
            "AB-3 · refund the order · proposed: pay it back · class: other · nonce: C\n"
            "AB-4 · tidy the inbox · proposed: two rules · class: code · nonce: D\n")
    off = {i.extra["queue_id"]: i for i in parse(text, source_path="x/decision-queue.md")}
    assert "line_class" not in off["AB-2"].extra and off["AB-2"].klass == "customer"    # proactive off: as before
    assert off["AB-1"].extra["proposed"] == "two rules · class: other"
    by = {i.extra["queue_id"]: i for i in parse(text, source_path="x/decision-queue.md", proactive=True)}
    assert (by["AB-1"].klass, by["AB-1"].kind, by["AB-1"].extra["line_class"]) == (None, "ask", "other")
    assert (by["AB-2"].klass, by["AB-2"].kind) == ("customer-text", "approval")
    assert (by["AB-3"].klass, by["AB-3"].kind) == ("money", "approval")      # the words win over class: other
    assert (by["AB-4"].klass, by["AB-4"].kind) == (None, "ask")
    assert by["AB-1"].extra["notes"] == []


def test_reimport_of_an_open_line_follows_the_line(tmp_path):
    from dragonos.adapters.decision_queue import current_line, line_hash
    store = Store(tmp_path / "store")
    q = tmp_path / "decision-queue.md"
    first = "AB-1 · tidy the inbox · proposed: two rules · if silent: proposed · class: other · nonce: A"
    q.write_text(f"## Open\n\n{first}\n", encoding="utf-8")
    import_file(store, q, proactive=True)
    [item] = store.list_items()
    assert current_line(item) == first and line_hash(first) == line_hash(first + "\r")
    second = "AB-1 · refund the customer $90 · proposed: send the payment · if silent: hold · nonce: A"
    q.write_text(f"## Open\n\n{second}\n", encoding="utf-8")
    import_file(store, q)                                   # proactive off: the title and fields stay as they were
    item = store.get(item.id)
    assert (item.title, item.kind, item.klass) == ("tidy the inbox", "ask", None)
    assert item.extra["proposed"] == "two rules" and current_line(item) == second
    third = second.replace("$90", "$95")
    q.write_text(f"## Open\n\n{third}\n", encoding="utf-8")
    import_file(store, q, proactive=True)                   # proactive on: the open card follows its line
    item = store.get(item.id)
    assert (item.title, item.kind, item.klass) == ("refund the customer $95", "approval", "money")
    assert item.extra["proposed"] == "send the payment" and item.extra["if_silent"] == "hold"
    assert "line_class" not in item.extra and current_line(item) == third
    assert line_hash(current_line(item)) != line_hash(first)
    store.close()


@pytest.mark.parametrize("text, klass", [
    ("Buy the domain for $40 on the company card", "money"),
    ("Ship v0.19 to the box", "release"),
    ("deploy tonight", "release"),
    ("Email Acme the outage apology", "customer-text"),
    ("send the drafted reply", "customer-text"),
])
def test_proactive_table_gates_release_customer_text_and_spending(text, klass):
    from dataclasses import replace
    from dragonos.config import merge_class_words
    surface = replace(DEFAULT_SURFACE, card_classes=merge_class_words(DEFAULT_SURFACE.card_classes))
    assert card_class(text, surface=surface) == klass
    assert card_class(text) is None                       # the default table alone is unchanged


def test_repeated_fields_are_named():
    from dragonos.adapters.decision_queue import repeated_fields
    assert repeated_fields("t · proposed: x · class: money · class: other · if silent: hold · if silent: proposed") \
        == ["class:", "if silent:"]
    assert repeated_fields("t · proposed: x · class: other · if silent: proposed") == []
