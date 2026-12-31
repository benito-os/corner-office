"""Orchestrator MCP tools: handlers called directly (no Claude CLI)."""
import asyncio
import json
from pathlib import Path

import pytest

from dragonos.config import Config
from dragonos.lanes.records import LaneStore
from dragonos.store.items import Item, Option
from dragonos.store.projects import Project
from dragonos.store.store import Store
from surfaces import OWNER


def run(handler, args=None):
    result = asyncio.run(handler(args or {}))
    assert isinstance(result, dict) and result["content"][0]["type"] == "text"
    return result["content"][0]["text"]


def run_json(handler, args=None):
    text = run(handler, args)
    assert not text.startswith("error:"), text
    return json.loads(text)


@pytest.fixture
def store(store_root: Path, tmp_path: Path) -> Store:
    s = Store(store_root)
    p1 = tmp_path / "p1"
    (p1 / "docs").mkdir(parents=True)
    pickup = p1 / "docs" / "status.md"
    pickup.write_text("# Status\n\n## Next\n\n- ship the thing\n- write the docs\n",
                      encoding="utf-8")
    s.save_project(Project(slug="p1", path=p1.as_posix(), name="P1",
                           pickup=pickup.as_posix(), next="ship the thing"))
    p2 = tmp_path / "p2"
    p2.mkdir()
    s.save_project(Project(slug="p2", path=p2.as_posix(), name="P2"))
    return s


@pytest.fixture
def changes():
    from dragonos.orchestrator.tools import Changes
    return Changes()


@pytest.fixture
def tools(store: Store, changes):
    from dragonos.orchestrator.tools import build_handlers
    lanes = LaneStore(store)
    cfg = Config(store=store.root, surface=OWNER)   # v0.12.0: the owner's words come from config
    return build_handlers(store, lanes, cfg, changes)


def _ledger(store: Store) -> str:
    return store.ledger_path.read_text(encoding="utf-8")


def _put(store: Store, item_id: str, *, kind="task", state="open", major=False,
         options=None, project="p1", title=None) -> Item:
    item = Item(id=item_id, kind=kind, state=state, title=title or f"title {item_id}",
                project=project, major=major, options=options or [])
    store.save(item)
    return item


def test_file_item_dedupes_and_counts(tools, changes, store):
    args = {"kind": "ask", "title": "Pick a name", "project": "p1", "body": "which?",
            "options": [{"label": "Alpha Name", "recommended": True}, {"label": "Beta"}]}
    first = run_json(tools["file_item"], args)
    assert first["created"] is True and first["id"].startswith("ORC-")
    again = run_json(tools["file_item"], {**args, "title": "  pick a NAME "})
    assert again == {"id": first["id"], "created": False}
    assert changes.filed == 1 and changes.any()
    item = store.get(first["id"])
    assert item.state == "needs-owner"
    assert item.source == "orchestrator"
    assert [(o.id, o.recommended) for o in item.options] == [("alpha-name", True),
                                                             ("beta", False)]
    assert f"{first['id']} · needs-owner→needs-owner · by: orchestrator · filed by orchestrator" \
        in _ledger(store)
    plain = run_json(tools["file_item"], {"kind": "task", "title": "Other", "project": "p1",
                                          "body": ""})
    assert store.get(plain["id"]).state == "open"


def test_file_item_dedupes_on_pickup_line(tools, changes):
    a = run_json(tools["file_item"], {"kind": "task", "title": "Ship", "project": "p1",
                                      "body": "", "pickup_line": "- ship the thing"})
    b = run_json(tools["file_item"], {"kind": "task", "title": "Ship it now", "project": "p1",
                                      "body": "", "pickup_line": "- ship the thing"})
    assert b == {"id": a["id"], "created": False}
    assert changes.filed == 1


@pytest.mark.parametrize("closed", ["done", "dropped"])
def test_file_item_pickup_line_dedupes_across_closed_states(tools, changes, store, closed):
    a = run_json(tools["file_item"], {"kind": "task", "title": "Ship", "project": "p1",
                                      "body": "", "pickup_line": "- ship the thing"})
    store.transition(a["id"], closed, by="owner")
    b = run_json(tools["file_item"], {"kind": "task", "title": "Ship", "project": "p1",
                                      "body": "", "pickup_line": "- ship the thing"})
    assert b == {"id": a["id"], "created": False}
    assert changes.filed == 1
    # a closed item's title alone does not block a new item without that pickup line
    c = run_json(tools["file_item"], {"kind": "task", "title": "Ship", "project": "p1",
                                      "body": ""})
    assert c["created"] is True and c["id"] != a["id"]


def test_file_item_refusals(tools, store):
    base = {"kind": "task", "title": "T", "project": "p1", "body": ""}
    assert run(tools["file_item"], {**base, "kind": "nonsense"}).startswith("error: unknown kind")
    assert run(tools["file_item"], {**base, "project": "nope"}) == "error: no project nope"
    two = [{"label": "a", "recommended": True}, {"label": "b", "recommended": True}]
    assert run(tools["file_item"], {**base, "options": two}).startswith("error: ")
    dup = [{"id": "x", "label": "a"}, {"id": "x", "label": "b"}]
    made = run_json(tools["file_item"], {**base, "options": dup})
    assert [o.id for o in store.get(made["id"]).options] == ["x", "x-2"]


def test_file_item_major_needs_pickup_line(tools, store):
    text = run(tools["file_item"], {"kind": "proposal", "title": "Big", "project": "p1",
                                    "body": "", "major": True})
    assert text == "error: major needs an owner-written source"
    ok = run_json(tools["file_item"], {"kind": "proposal", "title": "Big", "project": "p1",
                                       "body": "", "major": True,
                                       "pickup_line": "- ship the thing"})
    item = store.get(ok["id"])
    assert item.major is True and item.extra["pickup_line"] == "- ship the thing"


def test_recommend_sets_options_and_needs_owner(tools, store, store_root, changes):
    _put(store, "T-1")
    item = run_json(tools["recommend"], {
        "id": "T-1", "note": "go with a",
        "options": [{"id": "a", "label": "A", "recommended": True}, {"id": "b", "label": "B"}]})
    assert item["state"] == "needs-owner"
    assert [o["recommended"] for o in item["options"]] == [True, False]
    assert "[orchestrator " in item["body"] and item["body"].endswith("] go with a")
    assert "T-1 · open→needs-owner · by: orchestrator · recommended" in _ledger(store)
    assert changes.recommended == 1
    # again: allowed, ledgered as re-recommended
    run_json(tools["recommend"], {"id": "T-1", "note": "b now",
                                  "options": [{"id": "b", "label": "B", "recommended": True}]})
    assert "T-1 · needs-owner→needs-owner · by: orchestrator · re-recommended" in _ledger(store)
    assert [(o.id, o.label, o.recommended) for o in store.get("T-1").options] == [
        ("a", "A", False), ("b", "B", True)]
    none =run(tools["recommend"], {"id": "T-1", "note": "x",
                                    "options": [{"id": "a", "label": "A"}]})
    assert none == "error: exactly one option must be recommended"


def test_recommend_refuses_closed_item(tools, store, changes):
    _put(store, "T-2", state="done")
    before = store.get("T-2")
    text = run(tools["recommend"], {"id": "T-2", "note": "x",
                                    "options": [{"id": "a", "label": "A", "recommended": True}]})
    assert text == "error: item is closed"
    after = store.get("T-2")
    assert after.options == [] and after.body == before.body and after.state == "done"
    assert changes.recommended == 0


def test_transition_rules(tools, store, changes):
    _put(store, "T-3", kind="task")
    assert run_json(tools["transition"], {"id": "T-3", "to": "in-progress",
                                          "note": "starting"})["state"] == "in-progress"
    assert run_json(tools["transition"], {"id": "T-3", "to": "done",
                                          "note": "finished"})["state"] == "done"
    assert "T-3 · in-progress→done · by: orchestrator · finished" in _ledger(store)
    assert changes.closed == 1
    assert run(tools["transition"], {"id": "T-3", "to": "open", "note": ""}) \
        == "error: item is already closed"

    _put(store, "P-1", kind="proposal", state="in-progress")
    assert run(tools["transition"], {"id": "P-1", "to": "done", "note": ""}) == (
        "error: only small items (task, ask, flag, change, not major) may be closed by the "
        "orchestrator; use done_check")
    _put(store, "T-4", kind="task", state="in-progress", major=True)
    assert run(tools["transition"], {"id": "T-4", "to": "done", "note": ""}).startswith(
        "error: only small items")
    assert run(tools["transition"], {"id": "P-1", "to": "dropped", "note": ""}) \
        == "error: the orchestrator never drops items"
    _put(store, "T-5", kind="task", state="open")
    assert run(tools["transition"], {"id": "T-5", "to": "done", "note": ""}) \
        == "error: open or needs-owner items may only go to in-progress or blocked"
    assert run(tools["transition"], {"id": "T-5", "to": "needs-owner", "note": ""}) \
        == "error: open or needs-owner items may only go to in-progress or blocked"
    assert run(tools["transition"], {"id": "P-1", "to": "open", "note": ""}).startswith("{")
    assert run(tools["transition"], {"id": "T-5", "to": "weird", "note": ""}).startswith(
        "error: unknown state")
    assert run(tools["transition"], {"id": "NOPE-1", "to": "open", "note": ""}) \
        == "error: no item NOPE-1"
    assert changes.closed == 1 and changes.moved == 2


def test_done_check_files_once(tools, store, changes):
    _put(store, "P-2", kind="proposal", state="in-progress", title="Big change")
    first = run_json(tools["done_check"], {"id": "P-2", "note": "looks finished"})
    second = run_json(tools["done_check"], {"id": "P-2", "note": "still finished"})
    assert first["id"] == second["id"]
    checks = store.list_items(kind="done-check")
    assert len(checks) == 1
    check = checks[0]
    assert check.extra["target"] == "P-2" and check.title == "Done? Big change"
    assert check.project == "p1" and check.state == "needs-owner"
    assert [(o.id, o.recommended) for o in check.options] == [("yes", True), ("no", False)]
    assert "looks finished" in check.body
    assert changes.done_checks == 1
    assert f"{check.id} · needs-owner→needs-owner · by: orchestrator" in _ledger(store)


def test_note_appends_and_ledgers(tools, store, changes):
    _put(store, "T-6")
    item = run_json(tools["note"], {"id": "T-6", "text": "checked the repo"})
    assert item["body"].endswith("] checked the repo")
    assert "T-6 · open→open · by: orchestrator · note" in _ledger(store)
    assert changes.notes == 1


def test_read_pickup_missing_returns_error_text(tools, store, tmp_path):
    text = run(tools["read_pickup"], {"slug": "p1"})
    assert "## Next" in text
    assert run(tools["read_pickup"], {"slug": "p2"}) == "error: no pickup doc for p2"
    assert run(tools["read_pickup"], {"slug": "zz"}) == "error: no project zz"
    p2 = store.get_project("p2")
    p2.pickup = (tmp_path / "p2" / "missing.md").as_posix()
    store.save_project(p2)
    assert run(tools["read_pickup"], {"slug": "p2"}).startswith("error: unreadable: ")
    big = tmp_path / "p2" / "big.md"
    big.write_text("x" * 9000, encoding="utf-8")
    p2.pickup = big.as_posix()
    store.save_project(p2)
    cut = run(tools["read_pickup"], {"slug": "p2"})
    assert cut.endswith("…[cut]") and len(cut) < 8100


def test_read_pickup_rebased_on_this_host(store, changes, tmp_path):
    from dragonos.orchestrator.tools import build_handlers
    box = tmp_path / "box" / "garden-ops"
    (box / "docs").mkdir(parents=True)
    (box / "docs" / "status.md").write_text("# Box status\n", encoding="utf-8")
    store.save_project(Project(slug="garden-ops", path="C:/x/garden-ops", name="garden-ops",
                               pickup="C:/x/garden-ops/docs/status.md",
                               paths={"laptop": "C:/x/garden-ops", "vps": box.as_posix()}))
    tools = build_handlers(store, LaneStore(store), Config(store=store.root, host_role="vps"),
                           changes)
    assert run(tools["read_pickup"], {"slug": "garden-ops"}) == "# Box status\n"
    on_laptop = build_handlers(store, LaneStore(store),
                               Config(store=store.root, host_role="other"), changes)
    assert run(on_laptop["read_pickup"], {"slug": "garden-ops"}) == \
        "error: project has no path on other"


def test_read_tools(tools, store):
    _put(store, "T-7")
    store.ledger("T-7", by="owner", note="hello")
    items = run_json(tools["list_items"], {"project": "p1"})
    assert [i["id"] for i in items] == ["T-7"]
    assert set(items[0]) == {"id", "kind", "state", "title", "project", "major", "options",
                             "updated"}
    got = run_json(tools["get_item"], {"id": "T-7"})
    assert got["item"]["id"] == "T-7" and "class" in got["item"]
    assert len(got["ledger"]) == 1 and "hello" in got["ledger"][0]
    assert got["lane"] is None
    projects = run_json(tools["list_projects"])
    assert [p["slug"] for p in projects] == ["p1", "p2"]
    assert projects[0]["next"] == "ship the thing"


def test_import_queues_counts(tools, store, tmp_path, changes):
    (tmp_path / "p1" / "decision-queue.md").write_text(
        "# Queue\n\n## Open\n\nOPS-1 · Pick a colour · proposed: blue · nonce: n1\n\n"
        "## Resolved\n", encoding="utf-8")
    text = run(tools["import_queues"])
    assert text == "files: 1 new: 1 updated: 0 projected: 0"
    assert changes.imported == 1


def test_render_brief_tool_writes_and_flags(tools, store_root, changes):
    text = run(tools["render_brief"], {"date": "2026-10-28", "note": "all quiet"})
    path = store_root / "briefs" / "2026-10-28.md"
    assert text == f"brief written: {path.as_posix()}"
    assert path.is_file() and "all quiet" in path.read_text(encoding="utf-8")
    assert changes.brief is True
    assert run(tools["render_brief"], {"date": "not-a-date"}).startswith("error: ")


def test_render_brief_default_date_is_the_local_day(store, store_root, changes):
    from dragonos.orchestrator.tools import _local_today, build_handlers
    handlers = build_handlers(store, LaneStore(store), Config(store=store.root), changes,
                              local_today=lambda: "2031-02-03")
    assert run(handlers["render_brief"], {}).endswith("briefs/2031-02-03.md")
    import datetime as dt
    assert _local_today() == dt.date.today().isoformat()


def test_unexpected_exception_becomes_error_text(tools, store, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("disk on fire")
    monkeypatch.setattr(store, "list_items", boom)
    assert run(tools["list_items"]) == "error: unexpected: RuntimeError: disk on fire"


def test_make_mcp_server_exposes_all_tools(store, changes, monkeypatch):
    from dragonos.orchestrator import tools as mod
    seen = {}
    real = mod.create_sdk_mcp_server

    def spy(name, version="1.0.0", tools=None):
        seen["names"] = tuple(t.name for t in tools)
        seen["descriptions"] = [t.description for t in tools]
        return real(name, version, tools)

    monkeypatch.setattr(mod, "create_sdk_mcp_server", spy)
    config = mod.make_mcp_server(store, LaneStore(store), Config(store=store.root),
                                 changes=changes)
    assert config["name"] == "dragonos" and config["type"] == "sdk"
    assert seen["names"] == mod.TOOL_NAMES
    assert all(d and d.count(". ") == 0 for d in seen["descriptions"])
    assert mod.MCP_TOOL_NAMES[0] == "mcp__dragonos__list_items"
    assert set(mod.build_handlers(store, LaneStore(store), Config(store=store.root),
                                  changes)) == set(mod.TOOL_NAMES)
    transition_schema = mod.SCHEMAS["transition"]
    assert transition_schema["required"] == ["id", "to"]


# -- review fixes -------------------------------------------------------

def test_transition_refuses_items_waiting_for_owner(tools, store, tmp_path, changes):
    (tmp_path / "p1" / "decision-queue.md").write_text(
        "## Open\n\nOPS-1 · Pick a colour · proposed: blue · nonce: n1\n", encoding="utf-8")
    run(tools["import_queues"])
    (ask,) = store.list_items(project="p1")
    assert ask.source == "decision-queue" and ask.state == "needs-owner"
    before = store.ledger_path.read_text(encoding="utf-8")
    for to in ("in-progress", "blocked", "done"):
        assert run(tools["transition"], {"id": ask.id, "to": to}) \
            == "error: item waits for the owner"
    assert store.get(ask.id).state == "needs-owner"
    assert store.ledger_path.read_text(encoding="utf-8") == before
    # needs-owner with options and no answer, not from a queue: same refusal
    _put(store, "Q-1", kind="ask", state="needs-owner",
         options=[Option("a", "A", True), Option("b", "B")])
    assert run(tools["transition"], {"id": "Q-1", "to": "in-progress"}) \
        == "error: item waits for the owner"
    assert store.get("Q-1").state == "needs-owner"
    # an orchestrator-filed task without options still runs open → in-progress → done
    made = run_json(tools["file_item"], {"kind": "task", "title": "Tidy", "project": "p1",
                                         "body": ""})
    assert run_json(tools["transition"], {"id": made["id"], "to": "in-progress"})["state"] \
        == "in-progress"
    assert run_json(tools["transition"], {"id": made["id"], "to": "done"})["state"] == "done"
    assert changes.moved == 1 and changes.closed == 1


def test_write_tools_hold_the_store_lock(tools, store, monkeypatch):
    """Lock-held check: every save/transition a write tool makes happens inside
    store.write() (one transaction), so an owner answer cannot land between the tool's
    read and its write."""
    _put(store, "L-1")
    _put(store, "L-2", kind="task")
    real_save, real_transition = store.save, store.transition
    held: list[bool] = []

    def save(item, **k):
        held.append(store.conn.in_transaction)
        return real_save(item, **k)

    def transition(*a, **k):
        held.append(store.conn.in_transaction)
        return real_transition(*a, **k)

    monkeypatch.setattr(store, "save", save)
    monkeypatch.setattr(store, "transition", transition)
    run_json(tools["note"], {"id": "L-1", "text": "hi"})
    run_json(tools["recommend"], {"id": "L-1", "note": "a",
                                  "options": [{"id": "a", "label": "A", "recommended": True}]})
    n = len(held)
    run_json(tools["set_card"], {"id": "L-1", "question": "Ship it?", "why": "",
                                 "options": [{"id": "a", "label": "Ship"}]})
    assert len(held) > n          # set_card saved, under the lock
    run_json(tools["transition"], {"id": "L-2", "to": "in-progress"})
    run_json(tools["done_check"], {"id": "L-2", "note": "ok?"})
    run_json(tools["file_item"], {"kind": "task", "title": "New", "project": "p1", "body": ""})
    assert held and all(held), held


def test_major_pickup_line_must_be_in_pickup_doc(tools, store):
    base = {"kind": "proposal", "title": "Big", "project": "p1", "body": "", "major": True}
    assert run(tools["file_item"], {**base, "pickup_line": "- made up line"}) \
        == "error: pickup_line not found in p1's pickup doc"
    assert run(tools["file_item"], {**base, "project": "p2", "pickup_line": "- x"}) \
        == "error: pickup_line not found in p2's pickup doc"
    ok = run_json(tools["file_item"], {**base, "pickup_line": "  - write the docs "})
    assert store.get(ok["id"]).extra["pickup_line"] == "- write the docs"


def test_recommend_keeps_existing_options(tools, store):
    _put(store, "R-1", kind="ask", state="open",
         options=[Option("a", "A"), Option("b", "B"), Option("c", "C")])
    text = run(tools["recommend"], {"id": "R-1", "note": "x",
                                    "options": [{"id": "z", "label": "Z", "recommended": True}]})
    assert text == "error: this item already has options; pick one of: a, b, c"
    assert [o.id for o in store.get("R-1").options] == ["a", "b", "c"]
    item = run_json(tools["recommend"], {"id": "R-1", "note": "b is safest",
                                         "options": [{"id": "b", "label": "renamed",
                                                      "recommended": True}]})
    assert [(o["id"], o["label"], o["recommended"]) for o in item["options"]] == [
        ("a", "A", False), ("b", "B", True), ("c", "C", False)]
    assert item["state"] == "needs-owner"


def test_recommend_refuses_done_check(tools, store):
    _put(store, "P-9", kind="proposal", state="in-progress")
    check = run_json(tools["done_check"], {"id": "P-9", "note": "done?"})
    text = run(tools["recommend"], {"id": check["id"], "note": "x",
                                    "options": [{"id": "no", "label": "No",
                                                 "recommended": True}]})
    assert text == "error: done-check items keep their yes/no options"
    assert [(o.id, o.recommended) for o in store.get(check["id"]).options] == [
        ("yes", True), ("no", False)]


def test_file_item_skips_existing_ids(tools, store):
    _put(store, "ORC-1", title="hand made")
    made = run_json(tools["file_item"], {"kind": "task", "title": "Fresh", "project": "p1",
                                         "body": ""})
    assert made["id"] == "ORC-2"
    assert store.get("ORC-1").title == "hand made"


def test_free_id_uses_db_not_files(tools, store):
    # A file with no row does not block its id: the database decides, not the projection.
    (store.items_dir / "ORC-1.md").write_text("not an item\n", encoding="utf-8")
    made = run_json(tools["file_item"], {"kind": "task", "title": "One", "project": "p1",
                                         "body": ""})
    assert made["id"] == "ORC-1" and store.get("ORC-1").title == "One"
    # ...and the file is not overwritten: its bytes are kept as a .conflict copy.
    copies = sorted(store.items_dir.glob("ORC-1.md.conflict-*"))
    assert [c.read_text(encoding="utf-8") for c in copies] == ["not an item\n"]
    assert (store.items_dir / "ORC-1.md").read_text(encoding="utf-8") != "not an item\n"
    # A row with no file does.
    _put(store, "ORC-2", title="row only")
    (store.items_dir / "ORC-2.md").unlink()
    made = run_json(tools["file_item"], {"kind": "task", "title": "Two", "project": "p1",
                                         "body": ""})
    assert made["id"] == "ORC-3"
    assert store.get("ORC-2").title == "row only"


def test_laptop_items_invisible_to_orchestrator(tools, store):
    store.save(Item(id="lq_1", kind="ask", state="needs-owner", title="repo: allow Bash?",
                    body="git status", source="laptop",
                    options=[Option("allow", "Allow"), Option("deny", "Deny")]))
    _put(store, "T-1")
    assert [i["id"] for i in run_json(tools["list_items"])] == ["T-1"]
    assert run_json(tools["list_items"], {"state": "needs-owner"}) == []
    before = store.get("lq_1")
    for name, args in (("get_item", {"id": "lq_1"}),
                       ("transition", {"id": "lq_1", "to": "in-progress"}),
                       ("recommend", {"id": "lq_1", "note": "allow it",
                                      "options": [{"id": "allow", "label": "Allow",
                                                   "recommended": True}]}),
                       ("note", {"id": "lq_1", "text": "x"}),
                       ("done_check", {"id": "lq_1", "note": "x"}),
                       ("set_card", {"id": "lq_1", "question": "Allow it?", "why": "",
                                     "options": [{"id": "allow", "label": "Permit"},
                                                 {"id": "deny", "label": "Refuse"}]})):
        text = run(tools[name], args)
        assert text.startswith("error:") and "no item lq_1" in text, (name, text)
    assert store.get("lq_1") == before


# -- Plan 5c Task 3: set_card, list_items(rough), Changes.cards -----------------------------------

_OLD = "2026-01-02T03:04:05Z"
_LONG_TITLE = "nonce n1 msgid m2 " + "a long rough machine title " * 4   # > 90 chars: rough


def _backdate(s: Store, item_id: str) -> None:
    with s.write() as conn:
        conn.execute("UPDATE items SET updated = ? WHERE id = ?", (_OLD, item_id))


def _ask(store: Store, item_id: str = "A-1", *, state="needs-owner", title=_LONG_TITLE,
         body="", source="orchestrator", extra=None) -> Item:
    store.save(Item(id=item_id, kind="ask", state=state, title=title, body=body, project="p1",
                    source=source, options=[Option("a", "Ship now", True), Option("b", "Wait")],
                    extra=extra or {}))
    _backdate(store, item_id)
    return store.get(item_id)


def _card_args(item_id="A-1", **over):
    args = {"id": item_id, "question": "Ship the docs?", "why": "they are ready",
            "options": [{"id": "a", "label": "Ship", "description": "publish today"},
                        {"id": "b", "label": "Wait"}]}
    args.update(over)
    return args


def test_tool_names_pinned():
    from dragonos.orchestrator.tools import MCP_TOOL_NAMES, TOOL_NAMES
    assert TOOL_NAMES == ("list_items", "get_item", "list_projects", "read_pickup",
                          "import_queues", "file_item", "recommend", "transition", "done_check",
                          "note", "render_brief", "set_card", "set_needs", "set_rubric")
    assert MCP_TOOL_NAMES[-1] == "mcp__dragonos__set_rubric"   # v0.12.0 D3 (Task 9 conversion)
    assert len(MCP_TOOL_NAMES) == len(TOOL_NAMES) == 14


def test_set_card_writes_card_and_ledger(tools, store, changes):
    _ask(store)
    out = run_json(tools["set_card"], _card_args(question="  Ship   the docs?  "))
    row = store.get("A-1")
    card = row.extra["card"]
    assert set(card) == {"question", "why", "options", "by", "at"}
    assert card["question"] == "Ship the docs?" and card["why"] == "they are ready"
    assert card["options"] == [{"id": "a", "label": "Ship", "description": "publish today"},
                               {"id": "b", "label": "Wait"}]
    assert card["by"] == "orchestrator" and isinstance(card["at"], str) and card["at"]
    assert row.updated == _OLD                                   # never bumps updated
    assert [(o.id, o.label, o.recommended) for o in row.options] == [
        ("a", "Ship now", True), ("b", "Wait", False)]           # item options untouched
    assert "A-1 · needs-owner→needs-owner · by: orchestrator · card: Ship the docs?" \
        in _ledger(store)
    assert changes.cards == 1 and not changes.any()
    assert out["question"] == "Ship the docs?" and out["by"] == "orchestrator"
    assert out["rough"] is False
    assert [(o["id"], o["label"], o["recommended"]) for o in out["options"]] == [
        ("a", "Ship", True), ("b", "Wait", False)]
    assert out["meta"]["project"] == "P1"


def test_set_card_answer_with_old_updated_succeeds(tools, store):
    from dragonos.desk.answers import answer_item
    before = _ask(store).updated
    run_json(tools["set_card"], _card_args())
    reply = answer_item(store, None, "A-1", "a", "", "desk", expect_updated=before)
    assert isinstance(reply, dict)
    row = store.get("A-1")
    assert row.state == "done" and row.answer["option_id"] == "a"


@pytest.mark.parametrize("over, reason", [
    ({"options": [{"id": "a", "label": "Ship"}, {"id": "c", "label": "Wait"}]},
     "options must keep the item's option ids"),
    ({"options": [{"id": "a", "label": "Ship"}]}, "options must keep the item's option ids"),
    ({"options": [{"id": "a", "label": "Ship"}, {"id": "b", "label": "Wait"},
                  {"id": "b", "label": "Hang on"}]}, "options must keep the item's option ids"),
    ({"options": [{"id": "a", "label": "Ship", "recommended": True}, {"id": "b", "label": "Wait"}]},
     "set_card never sets recommended; use recommend"),
    ({"options": [{"id": "a", "label": "Ship", "recommended": False},
                  {"id": "b", "label": "Wait"}]},
     "set_card never sets recommended; use recommend"),
    ({"question": "q" * 91}, "question longer than 90"),
    ({"why": "w" * 141}, "why longer than 140"),
    ({"options": [{"id": "a", "label": "s" * 25}, {"id": "b", "label": "Wait"}]},
     "label longer than 24"),
    ({"options": [{"id": "a", "label": "Ship", "description": "d" * 101},
                  {"id": "b", "label": "Wait"}]}, "description longer than 100"),
    ({"question": "   "}, "empty question"),
    ({"options": [{"id": "a", "label": "Later"}, {"id": "b", "label": "Wait"}]},
     "label uses a command word: Later"),
    ({"options": [{"id": "a", "label": "2 weeks"}, {"id": "b", "label": "Wait"}]},
     "label has a number: 2 weeks"),
    ({"options": [{"id": "a", "label": "Go"}, {"id": "b", "label": "go"}]},
     "duplicate label: go"),
])
def test_set_card_refusals(tools, store, changes, over, reason):
    _ask(store)
    before, ledger = store.get("A-1"), _ledger(store)
    assert run(tools["set_card"], _card_args(**over)) == f"error: {reason}"
    assert store.get("A-1") == before and _ledger(store) == ledger and changes.cards == 0


def test_set_card_refuses_laptop_closed_and_owner_cards(tools, store, changes):
    store.save(Item(id="lq_2", kind="ask", state="needs-owner", title="allow?", source="laptop",
                    options=[Option("a", "Allow"), Option("b", "Deny")]))
    assert run(tools["set_card"], _card_args("lq_2")) == "error: no item lq_2"
    _ask(store, "D-1", state="done")
    assert run(tools["set_card"], _card_args("D-1")) == "error: item is closed"
    _ask(store, "X-1", state="dropped")
    assert run(tools["set_card"], _card_args("X-1")) == "error: item is closed"
    owner_card = {"question": "Mine?", "by": "owner", "at": "2026-10-30T09:00:00+00:00",
                  "options": [{"id": "a", "label": "Ship"}, {"id": "b", "label": "Wait"}]}
    before = _ask(store, "W-1", extra={"card": owner_card})
    assert run(tools["set_card"], _card_args("W-1")) == "error: the owner wrote this card"
    assert store.get("W-1") == before
    unstamped = {k: v for k, v in owner_card.items() if k not in ("by", "at")}
    _ask(store, "W-2", extra={"card": unstamped})          # no by: read as the owner's
    assert run(tools["set_card"], _card_args("W-2")) == "error: the owner wrote this card"
    assert run(tools["set_card"], _card_args("nope-1")) == "error: no item nope-1"
    assert changes.cards == 0


def test_set_card_budget(tools, store, changes):
    from dragonos.orchestrator.tools import CARD_BUDGET
    assert CARD_BUDGET == 10
    _ask(store)
    for n in range(10):
        run_json(tools["set_card"], _card_args(question=f"Ship the docs, take {'x' * n}?"))
    assert changes.cards == 10
    assert run(tools["set_card"], _card_args()) == "error: card budget for this tick"
    assert changes.cards == 10
    changes.cards = 0                    # the next tick zeroes Changes in place
    run_json(tools["set_card"], _card_args())
    assert changes.cards == 1


def test_changes_cards_not_activity():
    from dragonos.orchestrator.tools import Changes
    assert Changes(cards=3).any() is False
    assert Changes(cards=3, notes=1).any() is True


def test_list_items_rough(tools, store):
    _ask(store, "R-1", body="x" * 3000)                 # long title: rough
    _ask(store, "N-1", title="Ship the docs?")            # short title: not rough
    _ask(store, "O-1", state="open")                      # rough but not needs-owner
    store.save(Item(id="lq_3", kind="ask", state="needs-owner", title=_LONG_TITLE,
                    source="laptop", options=[Option("allow", "Allow"), Option("deny", "Deny")]))
    rows = run_json(tools["list_items"], {"rough": True})
    assert [r["id"] for r in rows] == ["R-1"]
    card = rows[0]["card"]
    assert card["rough"] is True and card["by"] == "parser"
    assert [o["id"] for o in card["options"]] == ["a", "b"]
    assert len(card["details"]) <= 2000 + len(" …[cut]") and card["details"].endswith("[cut]")
    plain = run_json(tools["list_items"])
    assert {r["id"] for r in plain} == {"R-1", "N-1", "O-1"} and "card" not in plain[0]
    run_json(tools["set_card"], _card_args("R-1"))
    assert run_json(tools["list_items"], {"rough": True}) == []


def test_set_card_schema_and_description():
    from dragonos.orchestrator import tools as mod
    assert mod.SCHEMAS["set_card"]["required"] == ["id", "question", "why", "options"]
    assert "rough" in mod.SCHEMAS["list_items"]["properties"]
    assert "recommended" not in mod.SCHEMAS["set_card"]["properties"]["options"]["items"][
        "properties"]
    assert "Never changes the recommendation" not in mod.DESCRIPTIONS["set_card"]
    assert "never changes the recommendation or the item's updated stamp" \
        in mod.DESCRIPTIONS["set_card"]


# -- final-review fix wave ---------------------------------------------------------------------

_FIVE = [Option("a", "Alpha", True), Option("b", "Bravo"), Option("c", "Charlie"), Option("d", "Delta"),
         Option("e", "Echo")]


def test_list_items_rough_skips_polished_cards(tools, store):
    """A 5-option item stays rough (more than four options on the face) but once the orchestrator or the
    owner wrote its card it is never re-offered for polishing."""
    store.save(Item(id="F-1", kind="ask", state="needs-owner", title="Pick a letter", project="p1",
                    source="orchestrator", options=list(_FIVE)))
    rows = run_json(tools["list_items"], {"rough": True})
    assert [r["id"] for r in rows] == ["F-1"] and rows[0]["card"]["by"] == "parser"
    args = {"id": "F-1", "question": "Which letter?", "why": "",
            "options": [{"id": o.id, "label": o.label} for o in _FIVE]}
    out = run_json(tools["set_card"], args)
    assert out["rough"] is True and out["by"] == "orchestrator"     # rough itself stays as computed
    assert run_json(tools["list_items"], {"rough": True}) == []
    row = store.get("F-1")
    row.extra = {**row.extra, "card": {**row.extra["card"], "by": "owner"}}
    store.save(row, touch=False)
    assert run_json(tools["list_items"], {"rough": True}) == []


def _queue_item(store: Store, item_id="Q-1") -> Item:
    store.save(Item(id=item_id, kind="decision", state="needs-owner", title="nonce n1 Rename the digest",
                    project="p1", source="decision-queue",
                    options=[Option("yes", "yes", True), Option("no", "no"), Option("hold", "hold")],
                    extra={"proposed": "call it daily"}))
    return store.get(item_id)


def test_set_card_refuses_relabelling_fixed_ids(tools, store):
    """R26: yes/no/hold (and the other well-known ids) keep the parser card's label; descriptions are
    allowed; the label check is case- and whitespace-insensitive."""
    _queue_item(store)
    bad = {"id": "Q-1", "question": "Rename the digest?", "why": "",
           "options": [{"id": "yes", "label": "Rename"}, {"id": "no", "label": "Reject"},
                       {"id": "hold", "label": "Hold"}]}
    assert run(tools["set_card"], bad) == "error: the label of yes is fixed"
    bad["options"][0] = {"id": "yes", "label": "Approve"}
    bad["options"][2] = {"id": "hold", "label": "Wait"}
    assert run(tools["set_card"], bad) == "error: the label of hold is fixed"
    good = {"id": "Q-1", "question": "Rename the digest?", "why": "it runs daily",
            "options": [{"id": "yes", "label": " approve ", "description": "call it daily"},
                        {"id": "no", "label": "REJECT"}, {"id": "hold", "label": "Hold"}]}
    out = run_json(tools["set_card"], good)
    assert [(o["id"], o["label"]) for o in out["options"]] == [
        ("yes", "Approve"), ("no", "Reject"), ("hold", "Hold")]
    assert out["options"][0]["description"] == "call it daily"


def test_set_card_generic_yes_no_keeps_command_word_labels(tools, store):
    """A generic item whose yes/no labels are "Yes"/"No" (command words) can still be polished: the fixed
    labels are the item's own chips, so they are not re-checked."""
    store.save(Item(id="G-1", kind="ask", state="needs-owner", title=_LONG_TITLE, project="p1",
                    source="github", options=[Option("yes", "Yes", True), Option("no", "No")]))
    out = run_json(tools["set_card"], {"id": "G-1", "question": "Merge it?", "why": "",
                                       "options": [{"id": "yes", "label": "Yes"},
                                                   {"id": "no", "label": "No"}]})
    assert [o["label"] for o in out["options"]] == ["Yes", "No"] and out["by"] == "orchestrator"


def test_set_card_adapter_ids_keep_todays_rules(tools, store):
    _ask(store)
    out = run_json(tools["set_card"], _card_args())            # ids a/b: free labels, as before
    assert [o["label"] for o in out["options"]] == ["Ship", "Wait"]


def test_set_needs_unions_and_never_removes(tools, store, changes):
    _put(store, "N-1", title="Fix the page in the editor")   # parser finds "browser"
    out = run_json(tools["set_needs"], {"id": "N-1", "needs": ["plotter"], "note": "needs plotter"})
    assert out["extra"]["needs"] == ["browser", "plotter"]
    assert store.get("N-1").extra["needs"] == ["browser", "plotter"]
    run_json(tools["set_needs"], {"id": "N-1", "needs": [], "note": "drop all"})
    assert store.get("N-1").extra["needs"] == ["browser", "plotter"]
    assert "N-1 · open→open · by: orchestrator · extra: needs" in _ledger(store)
    assert changes.needs == 1   # the second call changed nothing: no write, not counted


def test_set_needs_skips_a_write_that_changes_nothing(tools, store, changes):
    """Final review T8: a union equal to the parsed words writes no explicit list, so the item's
    needs keep following its text."""
    _put(store, "N-4", title="Fix the page in the editor")   # parsed: browser
    before = len(_ledger(store))
    out = run_json(tools["set_needs"], {"id": "N-4", "needs": ["browser"], "note": "same"})
    assert "needs" not in store.get("N-4").extra and "needs" not in out["extra"]
    run_json(tools["set_needs"], {"id": "N-4", "needs": [], "note": "nothing"})
    assert "needs" not in store.get("N-4").extra
    assert len(_ledger(store)) == before and changes.needs == 0


def test_set_needs_errors(tools, store, changes):
    _put(store, "N-2")
    text = run(tools["set_needs"], {"id": "N-2", "needs": ["plotter", "teleport"], "note": "x"})
    assert text == "error: unknown capability: teleport"
    assert "needs" not in store.get("N-2").extra
    assert run(tools["set_needs"], {"id": "N-9", "needs": ["plotter"], "note": "x"}) \
        == "error: no item N-9"
    _put(store, "N-3", state="done")
    assert run(tools["set_needs"], {"id": "N-3", "needs": ["plotter"], "note": "x"}) \
        == "error: item is closed"
    assert changes.needs == 0


def test_set_needs_is_listed():
    from dragonos.orchestrator.tools import MCP_TOOL_NAMES
    assert "mcp__dragonos__set_needs" in MCP_TOOL_NAMES


def test_set_needs_description_uses_surface():
    import dataclasses
    from dragonos.orchestrator.tools import tool_descriptions
    zebra = dataclasses.replace(OWNER, capability_words=("zebra-cap", "browser"))
    text = tool_descriptions(zebra)["set_needs"]
    assert "zebra-cap" in text and "plotter" not in text
    assert "plotter" in tool_descriptions(OWNER)["set_needs"]


# -- v0.12.0 D3 (spec G7): set_rubric, the transition rule, the done_check table ----------------

def _rubric(*grades):
    """r1.. with the given met values (True carries evidence)."""
    return [{"id": f"r{n}", "text": f"crit {n}", "met": met, "evidence": "abc123" if met else ""}
            for n, met in enumerate(grades, 1)]


def test_set_rubric_writes_and_ledgers(tools, store, changes):
    _put(store, "R-1", kind="task", state="in-progress")
    before = store.get("R-1").updated
    out = run_json(tools["set_rubric"], {"id": "R-1", "criteria": ["  tests   green ", "branch pushed"],
                                         "note": "from the pickup line"})
    item = store.get("R-1")
    assert item.extra["rubric"] == [
        {"id": "r1", "text": "tests green", "met": None, "evidence": ""},
        {"id": "r2", "text": "branch pushed", "met": None, "evidence": ""}]
    assert out["extra"]["rubric"] == item.extra["rubric"]
    assert item.updated == before                         # not a decision change
    assert "R-1 · in-progress→in-progress · by: orchestrator · rubric: from the pickup line" in _ledger(store)
    assert changes.rubrics == 1 and changes.any()


def test_set_rubric_refused_when_non_empty(tools, store, changes):
    store.save(Item(id="R-2", kind="task", state="open", title="t", project="p1",
                    extra={"rubric": _rubric(None)}))
    assert run(tools["set_rubric"], {"id": "R-2", "criteria": ["x"], "note": "n"}) \
        == "error: the item already has a rubric"
    assert store.get("R-2").extra["rubric"] == _rubric(None) and changes.rubrics == 0


def test_set_rubric_refused_with_lane(tools, store, changes):
    from dragonos.lanes.records import Lane
    _put(store, "R-3")
    LaneStore(store).save(Lane(item_id="R-3", host="vps", cwd="/x", state="idle"))
    assert run(tools["set_rubric"], {"id": "R-3", "criteria": ["x"], "note": "n"}) \
        == "error: the item has a lane; a rubric is set before its lane starts"
    assert "rubric" not in store.get("R-3").extra


def test_set_rubric_refuses_bad_criteria(tools, store, changes):
    _put(store, "R-4")
    _put(store, "R-5", state="done")
    for crit, msg in (([], "criteria must be 1 to 6 texts"), (["a"] * 7, "criteria must be 1 to 6 texts"),
                      (["x" * 201], "a criterion is longer than 200"), (["ok", "  "], "a criterion is empty"),
                      ("a; b", "criteria must be 1 to 6 texts")):
        assert run(tools["set_rubric"], {"id": "R-4", "criteria": crit, "note": "n"}) == f"error: {msg}"
    assert run(tools["set_rubric"], {"id": "R-5", "criteria": ["a"], "note": "n"}) == "error: item is closed"
    assert changes.rubrics == 0


def test_transition_done_refused_with_open_rubric(tools, store, changes):
    store.save(Item(id="R-6", kind="task", state="in-progress", title="t", project="p1",
                    extra={"rubric": _rubric(True, None, False)}))
    assert run(tools["transition"], {"id": "R-6", "to": "done", "note": ""}) \
        == "error: rubric open (r2, r3): use done_check"
    assert store.get("R-6").state == "in-progress" and changes.closed == 0
    # the done_check note carries the rubric table
    check = run_json(tools["done_check"], {"id": "R-6", "note": "lane said Done"})
    body = store.get(check["id"]).body
    assert body.startswith("lane said Done")
    assert "rubric: r1 ✓ abc123; r2 · crit 2; r3 ✗ crit 3" in body


def test_transition_done_allowed_all_met(tools, store, changes):
    store.save(Item(id="R-7", kind="task", state="in-progress", title="t", project="p1",
                    extra={"rubric": _rubric(True, True)}))
    assert run_json(tools["transition"], {"id": "R-7", "to": "done", "note": "ok"})["state"] == "done"
    assert changes.closed == 1


def test_transition_major_unchanged(tools, store):
    store.save(Item(id="R-8", kind="task", state="in-progress", title="t", project="p1", major=True,
                    extra={"rubric": _rubric(True)}))
    assert run(tools["transition"], {"id": "R-8", "to": "done", "note": ""}).startswith(
        "error: only small items")


def test_no_rubric_behaves_as_today(tools, store, changes):
    _put(store, "R-9", state="in-progress")
    assert run_json(tools["transition"], {"id": "R-9", "to": "done", "note": ""})["state"] == "done"
    _put(store, "R-10", kind="proposal", state="in-progress", title="Plain")
    check = run_json(tools["done_check"], {"id": "R-10", "note": "finished"})
    assert store.get(check["id"]).body == "finished"


# -- Hubs Phase 6: a release card is "no item" to the orchestrator, as a laptop item is ---------------------------
def test_release_cards_are_no_item(tools, store):
    from dragonos.release import build as rbuild
    from tests.release import helpers as h
    draft = rbuild.build(h.facts(), h.app(), enabled=True, now=h.NOW, owner="acme-labs")
    store.save(rbuild.to_item(draft))
    before = store.get(draft.id)
    assert draft.id not in [i["id"] for i in run_json(tools["list_items"])]
    for name, args in (("get_item", {"id": draft.id}), ("transition", {"id": draft.id, "to": "done"}),
                       ("note", {"id": draft.id, "text": "x"}),
                       ("set_card", {"id": draft.id, "question": "Ship?", "why": "",
                                     "options": [{"id": "publish", "label": "Go"}, {"id": "hold", "label": "Hold"},
                                                 {"id": "changes", "label": "Edit"}]})):
        text = run(tools[name], args)
        assert text.startswith("error:") and f"no item {draft.id}" in text, (name, text)
    assert store.get(draft.id) == before
