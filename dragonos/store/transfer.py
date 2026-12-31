"""Moving a store between hosts: ``export`` writes one uncompressed tar, ``import-store``
unpacks it into an empty store (Plan 5, the laptop store moving to the box).

The tar holds ``store/`` (a ``VACUUM INTO`` snapshot of store.db and the markdown
projections and sidecars, and the daily briefs), ``config/`` (devices.yml, passcode.json) and
``manifest.json`` (the counts the import checks against). Lane state, backups and the
database's WAL files never travel.
"""
from __future__ import annotations

import datetime as _dt
import io
import json
import os
import shutil
import sqlite3
import tarfile
import tempfile
from pathlib import Path, PurePosixPath

import yaml

from dragonos import __version__
from dragonos import config as cfgmod
from dragonos.config import Config
from dragonos.desk.devices import DeviceError, DeviceRegistry, write_private
from dragonos.store.projects import _under, pure_path
from dragonos.store.schema import SCHEMA_VERSION
from dragonos.store.items import dumps
from dragonos.store.store import ROW_ONLY_SOURCES, Store, _row_item

MANIFEST = "manifest.json"
STORE_FILES = ("ledger.md", "counters.yml", ".gitignore")   # beside store.db, each when present
STORE_DIRS = ("items", "projects", "briefs", "images")      # copied whole (v0.16.0: the card images too)
CONFIG_FILES = ("devices.yml", "passcode.json")
# Never imported even when a tar carries them: runtime state of the host that made it.
SKIPPED = ("lanes", "backups", "store.db-wal", "store.db-shm", "projection.lock")
REKIND = ("desk", "phone")
COUNTS = ("items", "ledger", "projects", "devices")


class TransferError(ValueError):
    """A refused export or import; nothing was written."""


def _stamp() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _device_rows(path: Path) -> list[dict]:
    try:
        return DeviceRegistry(path)._rows()
    except DeviceError as e:
        raise TransferError(str(e)) from None


# -- export -------------------------------------------------------------------------------
def _add_file(tar: tarfile.TarFile, name: str, path: Path) -> None:
    info = tar.gettarinfo(str(path), arcname=name)
    if not info.isfile():
        return   # a link or a device file never travels
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    with path.open("rb") as f:
        tar.addfile(info, f)


def _add_tree(tar: tarfile.TarFile, prefix: str, root: Path) -> None:
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        _add_file(tar, f"{prefix}/{path.relative_to(root).as_posix()}", path)


def export_store(cfg: Config, out: Path, *, config_dir: Path | None = None) -> dict:
    """Write the store at ``cfg.store`` and the config dir's devices and passcode to the tar
    ``out`` (atomically). Returns the manifest. The caller makes sure no desk runs."""
    conf = Path(config_dir) if config_dir is not None else cfgmod.config_dir()
    root = Path(cfg.store)
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    devices = _device_rows(conf / "devices.yml")
    store = Store(root)
    try:
        with tempfile.TemporaryDirectory(dir=out.parent, prefix=".dragonos-export-") as tmp:
            snapshot = Path(tmp) / "store.db"
            store.conn.execute("VACUUM INTO ?", (str(snapshot),))
            conn = sqlite3.connect(str(snapshot))
            try:
                items = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
                ledger = conn.execute("SELECT COUNT(*) FROM ledger").fetchone()[0]
            finally:
                conn.close()
            manifest = {"schema": SCHEMA_VERSION, "items": items, "ledger": ledger,
                        "projects": len(list((root / "projects").glob("*/project.yml"))),
                        "devices": len(devices), "created": _stamp(), "dragonos": __version__}
            partial = Path(tmp) / "out.tar"
            with tarfile.open(partial, "w") as tar:
                data = json.dumps(manifest, indent=2).encode("utf-8")
                info = tarfile.TarInfo(MANIFEST)
                info.size, info.mtime = len(data), int(_dt.datetime.now().timestamp())
                tar.addfile(info, io.BytesIO(data))
                _add_file(tar, "store/store.db", snapshot)
                for name in STORE_FILES:
                    if (root / name).is_file():
                        _add_file(tar, f"store/{name}", root / name)
                for name in STORE_DIRS:
                    if (root / name).is_dir():
                        _add_tree(tar, f"store/{name}", root / name)
                for name in CONFIG_FILES:
                    if (conf / name).is_file():
                        _add_file(tar, f"config/{name}", conf / name)
            os.replace(partial, out)
    finally:
        store.close()
    return manifest


# -- import -------------------------------------------------------------------------------
def _member_parts(member: tarfile.TarInfo) -> tuple[str, ...]:
    """The member's path parts, or TransferError for a name or type the import refuses."""
    name = member.name
    if not name or "\\" in name or pure_path(name).is_absolute() or name[1:2] == ":":
        raise TransferError(f"refusing tar member {name!r}: absolute name")
    parts = tuple(p for p in PurePosixPath(name).parts if p != ".")
    if not parts or ".." in parts:
        raise TransferError(f"refusing tar member {name!r}: '..' in the name")
    if parts != (MANIFEST,) and parts[0] not in ("store", "config"):
        raise TransferError(f"refusing tar member {name!r}: outside store/, config/ "
                            f"and {MANIFEST}")
    if not (member.isfile() or member.isdir()):
        raise TransferError(f"refusing tar member {name!r}: not a regular file or directory")
    if parts == (MANIFEST,) and not member.isfile():
        raise TransferError(f"refusing tar member {name!r}: not a regular file")
    return parts


def _read(tar: tarfile.TarFile, member: tarfile.TarInfo) -> bytes:
    f = tar.extractfile(member)
    if f is None:
        raise TransferError(f"cannot read tar member {member.name!r}")
    with f:
        return f.read()


def _store_empty(root: Path) -> list[str]:
    """What the store at ``root`` already holds (empty list: nothing)."""
    held: list[str] = []
    db = root / "store.db"
    if db.is_file():
        conn = sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)
        try:
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'")}
            for table in ("items", "ledger"):
                if table in tables and conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                    held.append(f"{table} rows")
        finally:
            conn.close()
    if any((root / "items").glob("*.md")):
        held.append("item files")
    ledger = root / "ledger.md"
    if ledger.is_file() and ledger.read_text(encoding="utf-8", errors="replace").strip():
        held.append("ledger lines")
    if any((root / "projects").glob("*/project.yml")):
        held.append("projects")
    return held


def _merge_devices(current: list[dict], incoming: list[dict], *, rekind_laptop: str | None,
                   replace_devices: bool) -> list[dict]:
    if rekind_laptop is not None and rekind_laptop not in REKIND:
        raise TransferError(f"--rekind-laptop must be one of {', '.join(REKIND)}, "
                            f"not {rekind_laptop!r}")
    rows: list[dict] = []
    for row in incoming:
        row = dict(row)
        if row["kind"] == "laptop":
            if rekind_laptop is None:
                raise TransferError(f"device {row['name']} is a laptop-kind device; pass "
                                    f"--rekind-laptop {'|'.join(REKIND)} to import it")
            row["kind"] = rekind_laptop
        rows.append(row)
    names = {row["name"] for row in rows}
    clashes = sorted(row["name"] for row in current if row["name"] in names)
    if clashes and not replace_devices:
        raise TransferError(f"device name(s) already on this host: {', '.join(clashes)}; "
                            "pass --replace-devices to replace them")
    return [row for row in current if row["name"] not in names] + rows


def relativize_sources(store: Store) -> int:
    """Decision-queue items whose absolute ``source_path`` lies under their project's
    ``path`` get the project-relative POSIX form (ids unchanged, R6); relative ones and
    paths outside the project stay. Returns how many changed."""
    from dragonos.adapters.decision_queue import SOURCE
    projects = {p.slug: p for p in store.list_projects()}
    changed = 0
    for item in store.list_items():
        project = projects.get(item.project or "")
        if item.source != SOURCE or not item.source_path or project is None or not project.path:
            continue
        value = pure_path(item.source_path)
        if not value.is_absolute():
            continue
        rest = _under(value, pure_path(project.path))
        if not rest:
            continue
        item.source_path = "/".join(rest)
        store.save(item)
        changed += 1
    return changed


def restamp_projections(store: Store) -> None:
    """Record, for every item file just unpacked, the stat this host gave it: a tar keeps
    mtimes to the second at best and the rows carry the exporting host's (mtime, size), so
    without this every file reads as an owner edit (older rows have no ``file_sha`` to tell
    a touch from an edit) and ``project_item`` would leave each one alone. Only a file
    holding exactly the projection of its row is stamped; one that differs (an owner edit
    the exporter had not swept yet) keeps the row's stamp for the sweep that follows.

    No projection lock: import-store refuses while a desk runs, so nothing else projects
    into this fresh store."""
    from dragonos.store.projection import _read_stable, _record
    rows = store.conn.execute("SELECT * FROM items ORDER BY id").fetchall()
    for row in rows:
        if row["source"] in ROW_ONLY_SOURCES:
            continue
        path = store.items_dir / f"{row['id']}.md"
        try:
            st, raw = _read_stable(path)
        except FileNotFoundError:
            continue
        if raw == dumps(_row_item(row)).encode("utf-8"):
            with store.write() as conn:
                _record(conn, row["id"], st, raw, projected=True)


def _check(store: Store) -> tuple[int, list[str]]:
    from dragonos.cli import _migrate_differences   # the migrate --check comparison
    differences, _, _ = _migrate_differences(store)
    return (1 if differences else 0), differences


def import_store(cfg: Config, tar_path: Path, *, rekind_laptop: str | None = None,
                 replace_devices: bool = False, config_dir: Path | None = None) -> dict:
    """Unpack an ``export`` tar into the empty store at ``cfg.store`` and merge its devices
    into the config dir. Every refusal (TransferError) comes before anything is written.
    Returns ``{"manifest", "store": counts, "check": 0|1, "relativized": n,
    "imported": [owner edits carried in the tar, imported], "conflicts": [rows changed
    since their projection whose file was edited too: row kept, file as .conflict-*],
    "sweep_errors": [(file, reason)], "differences": [...]}``."""
    conf = Path(config_dir) if config_dir is not None else cfgmod.config_dir()
    root = Path(cfg.store)
    try:
        tar = tarfile.open(tar_path, "r:")
    except (OSError, tarfile.TarError) as e:
        raise TransferError(f"cannot read {tar_path}: {e}") from None
    with tar:
        # 1. every member, before any write
        members = [(m, _member_parts(m)) for m in tar.getmembers()]
        by_parts = {parts: m for m, parts in members}
        if (MANIFEST,) not in by_parts:
            raise TransferError(f"no {MANIFEST} in {tar_path}")
        try:
            manifest = json.loads(_read(tar, by_parts[(MANIFEST,)]).decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as e:
            raise TransferError(f"{MANIFEST} is not JSON: {e}") from None
        if not isinstance(manifest, dict):
            raise TransferError(f"{MANIFEST} is not an object")
        schema = manifest.get("schema")
        if not isinstance(schema, int) or schema > SCHEMA_VERSION:
            raise TransferError(f"store schema {schema!r} is newer than this dragonos "
                                f"({SCHEMA_VERSION}); upgrade first")
        if ("store", "store.db") not in by_parts or not by_parts[("store", "store.db")].isfile():
            raise TransferError(f"no store/store.db in {tar_path}")
        incoming: list[dict] = []
        if ("config", "devices.yml") in by_parts:
            try:
                data = yaml.safe_load(_read(tar, by_parts[("config", "devices.yml")]))
            except yaml.YAMLError as e:
                raise TransferError(f"config/devices.yml is not YAML: {e}") from None
            incoming = (data or {}).get("devices", []) if isinstance(data, dict | None) else None
            if not isinstance(incoming, list) or not all(
                    isinstance(r, dict) and all(isinstance(r.get(k), str)
                                                for k in ("name", "kind", "added", "hash"))
                    for r in incoming):
                raise TransferError("config/devices.yml: expected devices: "
                                    "[{name, kind, added, hash}]")
        # 2. the target
        held = _store_empty(root)
        if held:
            raise TransferError(f"store {root.as_posix()} is not empty ({', '.join(held)}); "
                                "import-store needs an empty store")
        registry = DeviceRegistry(conf / "devices.yml")
        current = _device_rows(registry.path)
        merged = _merge_devices(current, incoming, rekind_laptop=rekind_laptop,
                                replace_devices=replace_devices)
        # 3. write: the empty target's database goes, the tar's store/ comes in
        root.mkdir(parents=True, exist_ok=True)
        for name in ("store.db", "store.db-wal", "store.db-shm"):
            (root / name).unlink(missing_ok=True)
        for member, parts in members:
            if parts[0] != "store" or len(parts) < 2 or parts[1] in SKIPPED:
                continue
            dest = root.joinpath(*parts[1:])
            if member.isdir():
                dest.mkdir(parents=True, exist_ok=True)
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            source = tar.extractfile(member)
            if source is None:
                raise TransferError(f"cannot read tar member {member.name!r}")
            with source, dest.open("wb") as f:
                shutil.copyfileobj(source, f)
            os.utime(dest, (member.mtime, member.mtime))
        if incoming:
            registry._save(merged)
        passcode = conf / "passcode.json"
        if ("config", "passcode.json") in by_parts and not passcode.exists():
            write_private(passcode, _read(tar, by_parts[("config", "passcode.json")])
                          .decode("utf-8"))
    store = Store(root)
    try:
        for project in store.list_projects():
            if "laptop" not in (project.paths or {}):
                project.paths = {**(project.paths or {}), "laptop": project.path}
                store.save_project(project)
        restamp_projections(store)
        # Owner edits the exporter had not swept are imported now, while their rows are
        # clean; relativizing first would make each one a conflict (the save dirties the row).
        swept = store.sweep()
        relativized = relativize_sources(store)
        names = {row["name"] for row in _device_rows(registry.path)}
        counts = {
            "items": len(store.list_items()),
            "ledger": store.conn.execute("SELECT COUNT(*) FROM ledger").fetchone()[0],
            "projects": len(store.list_projects()),
            "devices": sum(1 for row in incoming if row["name"] in names),
        }
        check, differences = _check(store)
    finally:
        store.close()
    return {"manifest": manifest, "store": counts, "check": check,
            "relativized": relativized, "imported": swept.imported,
            "conflicts": swept.conflicts, "sweep_errors": swept.errors,
            "differences": differences}
