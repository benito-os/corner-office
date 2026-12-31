"""v0.12.1 G2: leftover lane worktrees swept at lane-host and serve start (R6, R7), against real git.

Each worktree is made with ``worktree.ensure`` at ``lane_path(root, slug, id)`` and its lane record left
``stopped``, the way a lane host killed mid-lane leaves it."""
from __future__ import annotations

from pathlib import Path

import pytest

from dragonos.config import Config
from dragonos.lanes import worktree
from dragonos.lanes.records import Lane, LaneStore
from dragonos.lanes.runner import Runner
from dragonos.lanes.worktree import SETTINGS_REL, lane_path
from dragonos.store.items import Item
from dragonos.store.projects import Project
from dragonos.store.store import Store
from .fake import make_factory

IDS = ("X-1", "X-2", "X-3", "X-4")


@pytest.fixture
def git(real_git):
    def call(cwd: Path, *args: str) -> str:
        return real_git(*args, cwd=cwd).strip()
    return call


def _store(store_root: Path, proj: Path) -> Store:
    store = Store(store_root)
    store.save_project(Project(slug="p", path=proj.as_posix(), name="P"))
    for item_id in IDS:
        store.save(Item(id=item_id, kind="task", state="open", title=f"Do {item_id}", project="p"))
    return store


def _cfg(store: Store, lanes_dir: Path) -> Config:
    return Config(store=store.root, host_role="laptop", lane_hosts=["laptop", "vps"],
                  max_lanes=2, daily_starts=3, lanes_dir=lanes_dir)


@pytest.fixture
def env(bare_clone, store_root, tmp_path):
    proj = bare_clone("proj")
    store = _store(store_root, proj)
    return store, proj, _cfg(store, tmp_path / "lanes")


def _leftover(store: Store, cfg: Config, proj: Path, item_id: str, state: str = "stopped") -> Path:
    path = lane_path(cfg.lanes_dir, "p", item_id)
    worktree.ensure(str(proj), path, item_id)
    LaneStore(store).save(Lane(item_id=item_id, host="laptop", cwd=path.as_posix(), state=state))
    return path


def _commit(git, cwd: Path, name: str, text: str = "x") -> None:
    (cwd / name).write_text(text, encoding="utf-8")
    git(cwd, "add", name)
    git(cwd, "commit", "-q", "-m", name)


def _start(store: Store, cfg: Config, sweep: bool = True) -> Runner:
    r = Runner(store, cfg, client_factory=make_factory({}, []))
    if sweep:
        r.start_thread(sweep=True)
    else:
        r.start_thread()
    r.shutdown()
    return r


def _notes(store: Store, item_id: str) -> list[str]:
    return [e["text"] for e in LaneStore(store).transcript(item_id) if e["kind"] == "note"]


def _unpushed(store: Store, item_id: str):
    return (store.get(item_id).extra or {}).get("unpushed")


def test_sweep_removes_clean_pushed_worktree(env, git):
    store, proj, cfg = env
    path = _leftover(store, cfg, proj, "X-1")
    _commit(git, path, "work.txt")
    git(path, "push", "-q", "-u", "origin", "dragon/X-1")
    _start(store, cfg)
    assert not path.exists()
    assert git(proj, "rev-parse", "--verify", "-q", "refs/heads/dragon/X-1")   # the branch stays
    swept = f"worktree swept: {path.as_posix()}"
    assert any("X-1" in ln and swept in ln for ln in store.ledger_tail(10))
    assert _unpushed(store, "X-1") is None
    assert _notes(store, "X-1") == []


def test_sweep_keeps_dirty_worktree(env, git):
    store, proj, cfg = env
    path = _leftover(store, cfg, proj, "X-2")
    (path / "README.md").write_text("edited\n", encoding="utf-8")
    _start(store, cfg)
    assert (path / "README.md").read_text(encoding="utf-8") == "edited\n"
    reason = f"worktree kept: uncommitted changes left in {path.as_posix()}"
    assert reason in _notes(store, "X-2")
    assert _unpushed(store, "X-2")["reason"] == reason
    assert not any("worktree swept" in ln for ln in store.ledger_tail(10))


@pytest.mark.parametrize("kind", ["untracked", "unpushed"])
def test_sweep_keeps_untracked_and_unpushed(env, git, kind):
    store, proj, cfg = env
    path = _leftover(store, cfg, proj, "X-3")
    if kind == "untracked":
        (path / "new.txt").write_text("new\n", encoding="utf-8")
        detail = f"untracked files left in {path.as_posix()}"
    else:
        _commit(git, path, "work.txt")
        detail = f"unpushed commits on dragon/X-3 in {path.as_posix()}"
    _start(store, cfg)
    assert path.is_dir()
    assert f"worktree kept: {detail}" in _notes(store, "X-3")
    assert _unpushed(store, "X-3")["reason"] == f"worktree kept: {detail}"


def test_sweep_keeps_off_branch(env, git):
    store, proj, cfg = env
    path = _leftover(store, cfg, proj, "X-4")
    git(path, "switch", "-q", "-c", "other")
    _start(store, cfg)
    assert path.is_dir()
    reason = "worktree kept: HEAD is on other, not dragon/X-4"
    assert reason in _notes(store, "X-4")
    assert _unpushed(store, "X-4")["reason"] == reason


def test_sweep_no_origin_committed_is_removed(store_root, tmp_path, real_git, git):
    proj = tmp_path / "solo"
    proj.mkdir()
    git(proj, "init", "-q", "-b", "main")
    _commit(git, proj, "a.txt")
    store = _store(store_root, proj)
    cfg = _cfg(store, tmp_path / "lanes")
    path = _leftover(store, cfg, proj, "X-1")
    _commit(git, path, "work.txt")
    _start(store, cfg)
    assert not path.exists()
    assert git(proj, "rev-parse", "--verify", "-q", "refs/heads/dragon/X-1")
    assert _unpushed(store, "X-1") is None


def test_sweep_removes_worktree_holding_only_the_settings_copy(env, git):
    # Ruling T2-a: the sweep's own settings copy (``worktree.copy_settings``) is not owner work.
    store, proj, cfg = env
    (proj / SETTINGS_REL).parent.mkdir(parents=True, exist_ok=True)
    (proj / SETTINGS_REL).write_text("{}", encoding="utf-8")
    path = _leftover(store, cfg, proj, "X-1")
    assert (path / SETTINGS_REL).is_file()
    _start(store, cfg)
    assert not path.exists()
    assert (proj / SETTINGS_REL).is_file()           # the owner's own file untouched


def test_sweep_skips_live_lane(env, git):
    store, proj, cfg = env
    path = _leftover(store, cfg, proj, "X-1", state="requested")
    (path / "README.md").write_text("edited\n", encoding="utf-8")
    _start(store, cfg)
    assert path.is_dir()
    assert _notes(store, "X-1") == []
    assert _unpushed(store, "X-1") is None


def test_start_thread_without_sweep_touches_no_worktree(env, git):
    store, proj, cfg = env
    path = _leftover(store, cfg, proj, "X-1")
    git(path, "push", "-q", "-u", "origin", "dragon/X-1")
    _start(store, cfg, sweep=False)
    assert path.is_dir()
    assert not any("worktree swept" in ln for ln in store.ledger_tail(10))


def test_sweep_ignores_lane_record_folders(bare_clone, store_root, tmp_path, git):
    # The laptop layout: lane worktrees and lane records share one folder.
    proj = bare_clone("proj")
    store = _store(store_root, proj)
    lanes = LaneStore(store)
    cfg = _cfg(store, lanes.root)
    lanes.save(Lane(item_id="X-1", host="laptop", cwd=proj.as_posix(), state="stopped"))
    record = lanes.dir("X-1") / "lane.yml"
    before = record.read_bytes()
    notes = lanes.root / "proj" / "notes"
    notes.mkdir(parents=True)
    (notes / "a.txt").write_text("mine", encoding="utf-8")
    path = _leftover(store, cfg, proj, "X-2")
    git(path, "push", "-q", "-u", "origin", "dragon/X-2")
    r = Runner(store, cfg, client_factory=make_factory({}, []))
    try:
        r.start_thread(sweep=True)
    finally:
        r.shutdown()
    assert record.read_bytes() == before
    assert (notes / "a.txt").read_text(encoding="utf-8") == "mine"
    assert not path.exists()
    assert r._sweep_worktrees() == []                # nothing left to sweep
