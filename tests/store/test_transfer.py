"""Plan 5 Task 8: export the laptop store into a tar, import it into an empty store (the box)."""
import io
import json
import tarfile

import pytest
import yaml

import dragonos
from dragonos.adapters.decision_queue import SOURCE as QUEUE
from dragonos.config import Config
from dragonos.desk.devices import DeviceRegistry
from dragonos.store.items import Item
from dragonos.store.projects import Project
from dragonos.store.store import Store
from dragonos.store.transfer import TransferError, export_store, import_store, relativize_sources


def _source(tmp_path, *, devices=(("tv-1", "tv"), ("phone-1", "phone")), queue_path=None):
    """A laptop: store with 2 projects, 3 items (one laptop-source), ledger lines, lanes and
    backups; a config dir with devices and a passcode. Returns (cfg, config dir)."""
    root = tmp_path / "laptop"
    cfg = Config(store=root / "store")
    conf = root / "cfg"
    conf.mkdir(parents=True)
    registry = DeviceRegistry(conf / "devices.yml")
    for name, kind in devices:
        registry.add(name, kind)
    (conf / "passcode.json").write_text('{"hash": "x"}', encoding="utf-8")
    s = Store(cfg.store)
    try:
        s.save_project(Project(slug="garden-ops", path="C:/x/garden-ops", name="garden-ops"))
        s.save_project(Project(slug="nova", path="C:/x/nova", name="nova",
                               paths={"laptop": "C:/x/nova"}))
        s.save(Item(id="K-1", kind="ask", state="open", title="one", project="garden-ops"))
        s.save(Item(id="OPS-1@abcd1234", kind="ask", state="needs-owner", title="queue",
                    project="garden-ops", source=QUEUE,
                    source_path=queue_path or "C:/x/garden-ops/decision-queue.md",
                    extra={"queue_id": "OPS-1"}))
        s.save(Item(id="lq_1", kind="ask", state="needs-owner", title="allow?", source="laptop",
                    extra={"laptop_kind": "permission"}))
        s.transition("K-1", "needs-owner", by="owner", note="asked")
        s.next_id("K")
    finally:
        s.close()
    (cfg.store / "lanes" / "K-1").mkdir(parents=True)
    (cfg.store / "lanes" / "K-1" / "lane.yml").write_text("state: idle\n", encoding="utf-8")
    (cfg.store / "backups").mkdir()
    (cfg.store / "backups" / "store-2026-10-28.db").write_bytes(b"old")
    (cfg.store / "briefs").mkdir()
    (cfg.store / "briefs" / "2026-10-28.md").write_text("# Brief 2026-10-28\n", encoding="utf-8")
    return cfg, conf


def _target(tmp_path, devices=()):
    root = tmp_path / "box"
    conf = root / "cfg"
    conf.mkdir(parents=True)
    registry = DeviceRegistry(conf / "devices.yml")
    for name, kind in devices:
        registry.add(name, kind)
    return Config(store=root / "store"), conf


def _export(tmp_path, **kw):
    cfg, conf = _source(tmp_path, **kw)
    out = tmp_path / "move.tar"
    manifest = export_store(cfg, out, config_dir=conf)
    return out, manifest


def _rows(conf):
    return yaml.safe_load((conf / "devices.yml").read_text(encoding="utf-8"))["devices"]


def test_export_import_round_trip(tmp_path):
    out, manifest = _export(tmp_path)
    assert {k: manifest[k] for k in ("items", "ledger", "projects", "devices")} == \
        {"items": 3, "ledger": 1, "projects": 2, "devices": 2}
    assert manifest["schema"] == 2 and manifest["created"]
    assert manifest["dragonos"] == dragonos.__version__
    cfg, conf = _target(tmp_path)
    result = import_store(cfg, out, config_dir=conf)
    assert result["check"] == 0
    assert result["manifest"] == manifest
    assert {k: result["store"][k] for k in ("items", "ledger", "projects", "devices")} == \
        {"items": 3, "ledger": 1, "projects": 2, "devices": 2}
    assert result["relativized"] == 1
    assert (conf / "passcode.json").read_text(encoding="utf-8") == '{"hash": "x"}'
    s = Store(cfg.store)
    try:
        swept = s.sweep()               # unpacked files read as untouched projections
        assert swept.imported == swept.inserted == swept.conflicts == swept.errors == []
        laptop = s.get("lq_1")
        assert laptop.source == "laptop"
        assert not (cfg.store / "items" / "lq_1.md").exists()   # row-only stays row-only
        projects = {p.slug: p for p in s.list_projects()}
        assert projects["garden-ops"].paths == {"laptop": "C:/x/garden-ops"}
        assert projects["nova"].paths == {"laptop": "C:/x/nova"}
        assert s.next_id("K") == "K-2"   # counters came along
    finally:
        s.close()
    assert not (cfg.store / "lanes").exists() and not (cfg.store / "backups").exists()
    # final review F5: the brief history moves too, so the box does not write a second one today
    assert (cfg.store / "briefs" / "2026-10-28.md").read_text(encoding="utf-8") == \
        "# Brief 2026-10-28\n"


def test_export_excludes_lanes_and_backups(tmp_path):
    out, _ = _export(tmp_path)
    with tarfile.open(out) as tar:
        names = tar.getnames()
    assert not [n for n in names if n.startswith(("store/lanes", "store/backups"))]
    assert not [n for n in names if n.endswith(("-wal", "-shm", "projection.lock"))]
    assert {"manifest.json", "store/store.db", "store/ledger.md", "store/counters.yml",
            "store/.gitignore", "config/devices.yml", "config/passcode.json",
            "store/projects/garden-ops/project.yml", "store/items/K-1.md"} <= set(names)


def test_import_refuses_non_empty_store(tmp_path):
    out, _ = _export(tmp_path)
    cfg, conf = _target(tmp_path)
    s = Store(cfg.store)
    s.save_project(Project(slug="already", path="/x", name="already"))
    s.close()
    with pytest.raises(TransferError, match="not empty"):
        import_store(cfg, out, config_dir=conf)
    assert sorted(p.name for p in (cfg.store / "projects").iterdir()) == ["already"]
    assert not (cfg.store / "items" / "K-1.md").exists()


def _tar_with(tmp_path, name):
    path = tmp_path / "evil.tar"
    with tarfile.open(path, "w") as tar:
        manifest = json.dumps({"schema": 2, "items": 0, "ledger": 0, "projects": 0,
                               "devices": 0}).encode()
        info = tarfile.TarInfo("manifest.json"); info.size = len(manifest)
        tar.addfile(info, io.BytesIO(manifest))
        info = tarfile.TarInfo(name); info.size = 1
        tar.addfile(info, io.BytesIO(b"x"))
    return path


@pytest.mark.parametrize("name", ["../x", "/etc/x", "store/../../x", "other/x", "C:/x"])
def test_import_refuses_unsafe_member(tmp_path, name):
    cfg, conf = _target(tmp_path)
    before = sorted(p.name for p in conf.iterdir())
    with pytest.raises(TransferError):
        import_store(cfg, _tar_with(tmp_path, name), config_dir=conf)
    assert not cfg.store.exists()
    assert not (tmp_path / "x").exists() and not (tmp_path / "box" / "x").exists()
    assert sorted(p.name for p in conf.iterdir()) == before


def test_import_refuses_link_member(tmp_path):
    path = tmp_path / "link.tar"
    with tarfile.open(path, "w") as tar:
        info = tarfile.TarInfo("store/store.db")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        tar.addfile(info)
    cfg, conf = _target(tmp_path)
    with pytest.raises(TransferError, match="regular"):
        import_store(cfg, path, config_dir=conf)
    assert not cfg.store.exists()


def test_import_refuses_laptop_kind_unless_rekind(tmp_path):
    out, _ = _export(tmp_path, devices=(("tv-1", "tv"), ("lap", "laptop")))
    source_hash = {r["name"]: r["hash"] for r in _rows(tmp_path / "laptop" / "cfg")}["lap"]
    cfg, conf = _target(tmp_path)
    with pytest.raises(TransferError, match="laptop"):
        import_store(cfg, out, config_dir=conf)
    assert not cfg.store.exists() and not (conf / "devices.yml").exists()
    with pytest.raises(TransferError, match="rekind"):
        import_store(cfg, out, rekind_laptop="tv", config_dir=conf)
    result = import_store(cfg, out, rekind_laptop="desk", config_dir=conf)
    assert result["check"] == 0
    rows = {r["name"]: r for r in _rows(conf)}
    assert rows["lap"]["kind"] == "desk" and rows["lap"]["hash"] == source_hash


def test_import_merges_devices(tmp_path):
    out, _ = _export(tmp_path)
    cfg, conf = _target(tmp_path, devices=(("desk-box", "desk"), ("tv-1", "tv")))
    theirs = {r["name"]: r["hash"] for r in _rows(tmp_path / "laptop" / "cfg")}
    mine = {r["name"]: r["hash"] for r in _rows(conf)}
    with pytest.raises(TransferError, match="tv-1"):
        import_store(cfg, out, config_dir=conf)
    assert not cfg.store.exists()
    result = import_store(cfg, out, replace_devices=True, config_dir=conf)
    assert result["store"]["devices"] == 2
    rows = {r["name"]: r["hash"] for r in _rows(conf)}
    assert set(rows) == {"desk-box", "tv-1", "phone-1"}
    assert rows["desk-box"] == mine["desk-box"]          # target row kept
    assert rows["tv-1"] == theirs["tv-1"]                # replaced by the imported one


def test_import_keeps_target_passcode(tmp_path):
    out, _ = _export(tmp_path)
    cfg, conf = _target(tmp_path)
    (conf / "passcode.json").write_text('{"hash": "box"}', encoding="utf-8")
    import_store(cfg, out, config_dir=conf)
    assert (conf / "passcode.json").read_text(encoding="utf-8") == '{"hash": "box"}'


def test_import_store_relativizes_queue_items(tmp_path):
    out, _ = _export(tmp_path, queue_path="c:/X/Garden-Ops/decision-queue.md")   # other case
    cfg, conf = _target(tmp_path)
    result = import_store(cfg, out, config_dir=conf)
    assert result["relativized"] == 1 and result["check"] == 0
    s = Store(cfg.store)
    try:
        item = s.get("OPS-1@abcd1234")          # id unchanged
        assert item.source_path == "decision-queue.md"
        assert item.state == "needs-owner"
    finally:
        s.close()


def _as_laptop_export(tmp_path, *, edit=None, dirty=None):
    """The laptop -> box case: the source rows carry no ``file_sha`` (older rows) and the
    tar's member mtimes are whole seconds, so no unpacked file matches its row's recorded
    (mtime, size) pair. ``edit`` (id, old, new) is an owner edit of that item's file made on
    the laptop after its projection and never swept, so the tar carries it. ``dirty`` (an
    id) is a row changed since its last projection (``projected_at`` NULL)."""
    cfg, conf = _source(tmp_path)
    s = Store(cfg.store)
    try:
        with s.write() as conn:
            conn.execute("UPDATE items SET file_sha = NULL")
            if dirty is not None:
                conn.execute("UPDATE items SET projected_at = NULL WHERE id = ?", (dirty,))
    finally:
        s.close()
    if edit is not None:
        item_id, old, new = edit
        path = cfg.store / "items" / f"{item_id}.md"
        path.write_bytes(path.read_bytes().replace(old.encode(), new.encode(), 1))
    exported = tmp_path / "exported.tar"
    export_store(cfg, exported, config_dir=conf)
    out = tmp_path / "move.tar"
    with tarfile.open(exported) as src, tarfile.open(out, "w", format=tarfile.USTAR_FORMAT) as dst:
        for member in src.getmembers():
            member.mtime = int(member.mtime) - 7      # whole seconds, and not the source's
            member.pax_headers = {}
            dst.addfile(member, src.extractfile(member) if member.isfile() else None)
    return out


def test_import_from_another_filesystem_restamps_projections(tmp_path):
    out = _as_laptop_export(tmp_path)
    cfg, conf = _target(tmp_path)
    result = import_store(cfg, out, config_dir=conf)
    assert result["differences"] == [] and result["check"] == 0
    assert result["relativized"] == 1
    assert result["imported"] == result["conflicts"] == result["sweep_errors"] == []
    text = (cfg.store / "items" / "OPS-1@abcd1234.md").read_text(encoding="utf-8")
    assert "source_path: decision-queue.md" in text and "C:/x/garden-ops" not in text
    s = Store(cfg.store)
    try:
        before = {i.id: i for i in s.list_items()}
        swept = s.sweep()
        assert swept.imported == swept.inserted == swept.conflicts == swept.errors == []
        assert {i.id: i for i in s.list_items()} == before
        assert s.get("OPS-1@abcd1234").source_path == "decision-queue.md"
    finally:
        s.close()
    assert not [p for p in (cfg.store / "items").iterdir() if ".conflict-" in p.name]


@pytest.mark.parametrize("item_id, title", [("K-1", "one"), ("OPS-1@abcd1234", "queue")])
def test_import_takes_in_an_unswept_owner_edit(tmp_path, item_id, title):
    """An owner edit the laptop never swept is imported by import-store, before the queue
    rows are relativized (a relativized row would be dirty: its edit a conflict)."""
    out = _as_laptop_export(tmp_path, edit=(item_id, f"title: {title}",
                                            f"title: {title}, edited"))
    cfg, conf = _target(tmp_path)
    result = import_store(cfg, out, config_dir=conf)
    assert result["imported"] == [item_id]
    assert result["conflicts"] == [] and result["sweep_errors"] == []
    assert result["relativized"] == 1
    assert result["differences"] == [] and result["check"] == 0
    queue = (cfg.store / "items" / "OPS-1@abcd1234.md").read_text(encoding="utf-8")
    assert "source_path: decision-queue.md" in queue
    assert not [p for p in (cfg.store / "items").iterdir() if ".conflict-" in p.name]
    s = Store(cfg.store)
    try:
        assert s.get(item_id).title == f"{title}, edited"
        assert s.get("OPS-1@abcd1234").source_path == "decision-queue.md"
        before = {i.id: i for i in s.list_items()}
        swept = s.sweep()
        assert swept.imported == swept.inserted == swept.conflicts == swept.errors == []
        assert {i.id: i for i in s.list_items()} == before
    finally:
        s.close()


def test_import_keeps_an_edit_of_a_row_dirty_at_export_as_a_conflict(tmp_path):
    """A row changed since its last projection whose file the owner also edited (the
    laptop could not project over the edit): the row wins, the edit is kept and named."""
    out = _as_laptop_export(tmp_path, edit=("K-1", "title: one", "title: one, edited"),
                            dirty="K-1")
    cfg, conf = _target(tmp_path)
    result = import_store(cfg, out, config_dir=conf)
    assert result["imported"] == [] and result["conflicts"] == ["K-1"]
    assert result["check"] == 0
    copies = [p for p in (cfg.store / "items").iterdir() if ".conflict-" in p.name]
    assert len(copies) == 1 and b"title: one, edited" in copies[0].read_bytes()
    s = Store(cfg.store)
    try:
        assert s.get("K-1").title == "one"
    finally:
        s.close()


def test_relativize_sources_mixed_store(store_root):
    s = Store(store_root)
    try:
        s.save_project(Project(slug="garden-ops", path="C:/x/garden-ops", name="garden-ops"))
        s.save_project(Project(slug="other", path="/srv/other", name="other"))
        s.save(Item(id="A@1", kind="ask", state="open", title="abs", project="garden-ops",
                    source=QUEUE, source_path="C:/x/garden-ops/sub/decision-queue.md"))
        s.save(Item(id="B@2", kind="ask", state="open", title="rel", project="garden-ops",
                    source=QUEUE, source_path="decision-queue.md"))
        s.save(Item(id="C@3", kind="ask", state="open", title="elsewhere", project="garden-ops",
                    source=QUEUE, source_path="D:/y/decision-queue.md"))
        s.save(Item(id="D@4", kind="ask", state="open", title="not a queue", project="garden-ops",
                    source="manual", source_path="C:/x/garden-ops/notes.md"))
        assert relativize_sources(s) == 1
        assert s.get("A@1").source_path == "sub/decision-queue.md"
        assert s.get("B@2").source_path == "decision-queue.md"
        assert s.get("C@3").source_path == "D:/y/decision-queue.md"
        assert s.get("D@4").source_path == "C:/x/garden-ops/notes.md"
        assert relativize_sources(s) == 0
    finally:
        s.close()
