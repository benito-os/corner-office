"""Plan 5 Task 7: serve's sync cycle (store commits, queue write-back commits, pushes, the import timer)."""
from __future__ import annotations

import json
import shutil
import sys
import threading
from pathlib import Path

import pytest

from dragonos import sync
from dragonos.adapters.decision_queue import import_file, project_file_detail
from dragonos.config import Config
from dragonos.desk.answers import answer_item
from dragonos.store.items import Item, Option
from dragonos.store.projects import Project
from dragonos.store.store import Store
from dragonos.sync import SyncCycle

FIXTURE = Path(__file__).parent / "adapters" / "fixtures" / "garden-ops-decision-queue.md"
FAKE_GIT = Path(__file__).parent / "fixtures" / "fake_git.py"
GIT_CMD = (sys.executable, str(FAKE_GIT))
STAMP = "2026-10-29T12:00:00Z"
PACK_QUEUE = "# Decision queue\n\n## Open\n\nPAK-1 · ship the icon pack · nonce: QQ11\n"


@pytest.fixture
def fake_git(tmp_path, monkeypatch):
    log = tmp_path / "git.log"
    monkeypatch.setenv("FAKE_GIT_LOG", str(log))
    monkeypatch.delenv("FAKE_GIT_SCRIPT", raising=False)

    class Fake:
        @staticmethod
        def set(script: dict) -> None:
            monkeypatch.setenv("FAKE_GIT_SCRIPT", json.dumps(script))

        @staticmethod
        def calls() -> list[tuple[str, list[str]]]:
            if not log.is_file():
                return []
            return [(r["repo"], r["args"]) for r in map(json.loads, log.read_text(encoding="utf-8").splitlines())]

    return Fake


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "store")
    yield s
    s.close()


def _cfg(store: Store, tmp_path: Path, **kw) -> Config:
    kw = {"repos_dir": tmp_path / "repos", "git_commit": True, "import_minutes": 30,
          "host_role": "vps", **kw}
    return Config(store=store.root, **kw)


def _clone(store: Store, tmp_path: Path, name: str, queue: str, *, git_dir: bool = True) -> Path:
    """A fake clone ``repos/<name>`` (a bare ``.git`` dir) with a decision queue, and its project."""
    clone = tmp_path / "repos" / name
    clone.mkdir(parents=True)
    if git_dir:
        (clone / ".git").mkdir()
    (clone / "decision-queue.md").write_bytes(queue.encode("utf-8"))
    store.save_project(Project(slug=name, path=clone.as_posix(), name=name))
    return clone


def _cycle(store: Store, cfg: Config, *, clock=None, git_cmd=GIT_CMD, lock=None) -> SyncCycle:
    return SyncCycle(store, cfg, lock or threading.Lock(), git_cmd=git_cmd,
                     clock=clock or (lambda: 0.0), now=lambda: STAMP)


def _queue_ids(store: Store) -> set[str]:
    return {i.extra.get("queue_id") for i in store.list_items() if i.source == "decision-queue"}


# -- the commit pass ----------------------------------------------------------
def test_store_tick_commits_and_never_blocks(tmp_path, store, fake_git):
    (store.root / ".git").mkdir()
    t = [0.0]
    cycle = _cycle(store, _cfg(store, tmp_path, repos_dir=None), clock=lambda: t[0])
    fake_git.set({"*": {"rc": 128, "err": "fatal: not a git repository (or any of the parent directories): .git\n"}})
    cycle.store_tick()   # no raise
    assert cycle.errors() == [["git", "git: store: fatal: not a git repository "
                                      "(or any of the parent directories): .git"]]

    fake_git.set({"status --porcelain": {"out": " M ledger.md\n"}})
    t[0] = 30.0
    before = len(fake_git.calls())
    cycle.store_tick()   # under COMMIT_EVERY: nothing runs
    assert len(fake_git.calls()) == before
    t[0] = 60.0
    cycle.store_tick()
    args = [a for _, a in fake_git.calls()[before:]]
    assert ["add", "-A"] in args and ["commit", "-q", "-m", f"store {STAMP}"] in args
    assert cycle.errors() == []   # cleared by the next success


def test_store_tick_pushes_when_ahead_with_a_remote(tmp_path, store, fake_git):
    (store.root / ".git").mkdir()
    t = [0.0]
    cycle = _cycle(store, _cfg(store, tmp_path, repos_dir=None), clock=lambda: t[0])
    fake_git.set({"remote": {"out": "origin\n"}, "rev-list --count @{u}..HEAD": {"out": "1\n"}})
    cycle.store_tick()
    t[0] = 120.0
    cycle.store_tick()   # a second commit pass, but the push waits for its 10 minutes
    t[0] = 600.0
    cycle.store_tick()
    assert sum(1 for _, a in fake_git.calls() if a == ["push"]) == 2


def test_store_tick_without_a_repo_reports_it(tmp_path, store, fake_git):
    cycle = _cycle(store, _cfg(store, tmp_path, repos_dir=None))
    cycle.store_tick()
    assert cycle.errors() == [["git", "git: store: not a git repository"]]
    assert fake_git.calls() == []


def test_store_commit_never_has_laptop_items(tmp_path, store, real_git):
    real_git("init", "-q", "-b", "main", cwd=store.root)
    store.save(Item(id="lq_abc", kind="ask", state="needs-owner", title="repo: allow Bash?", body="git status",
                    source="laptop", options=[Option("allow", "Allow"), Option("deny", "Deny")],
                    extra={"laptop_kind": "permission", "voice_allowable": True}))
    store.save(Item(id="X-1", kind="task", state="open", title="Do X-1"))
    store.sweep()
    cycle = SyncCycle(store, _cfg(store, tmp_path, repos_dir=None), threading.Lock(), now=lambda: STAMP)
    cycle.store_tick()
    assert cycle.errors() == []
    tree = real_git("ls-tree", "-r", "--name-only", "HEAD", cwd=store.root).splitlines()
    assert "items/X-1.md" in tree
    assert "items/lq_abc.md" not in tree
    assert not any(name.startswith(("store.db", "backups/", "lanes/")) for name in tree)
    assert real_git("log", "-1", "--format=%s", cwd=store.root).strip() == f"store {STAMP}"


def test_queue_commit_body_is_the_answer_lines(tmp_path, store, real_git, bare_clone):
    real_git("init", "-q", "-b", "main", cwd=store.root)
    clone = bare_clone("repos/garden-ops", {"decision-queue.md": FIXTURE.read_text(encoding="utf-8")})
    store.save_project(Project(slug="garden-ops", path=clone.as_posix(), name="garden-ops"))
    queue = clone / "decision-queue.md"
    import_file(store, queue, project="garden-ops", base=clone)
    item = next(i for i in store.list_items() if i.extra.get("queue_id") == "OPS-1" and i.state == "needs-owner")
    answer_item(store, None, item.id, "yes", "", "desk")
    assert project_file_detail(store, queue, base=clone, project="garden-ops").moved   # the write-back
    cycle = SyncCycle(store, _cfg(store, tmp_path), threading.Lock(), now=lambda: STAMP)
    cycle.store_tick()
    assert cycle.errors() == []
    subject, _, body = real_git("log", "-1", "--format=%B", cwd=clone).strip().partition("\n\n")
    assert subject == f"dragonos {STAMP}"
    lines = body.strip().splitlines()
    assert len(lines) == 1 and lines[0].startswith("OPS-1 · ") and lines[0].endswith("· via: dragonos")
    # pushed on the same pass (due, ahead, a remote)
    remote = tmp_path / "repos_garden-ops.remote.git"
    assert real_git("log", "-1", "--format=%s", "main", cwd=remote).strip() == f"dragonos {STAMP}"


def test_queue_commit_skips_clones_that_are_no_project(tmp_path, store, fake_git):
    (store.root / ".git").mkdir()
    stray = tmp_path / "repos" / "stray"
    (stray / ".git").mkdir(parents=True)
    (stray / "decision-queue.md").write_text("## Open\n", encoding="utf-8")
    fake_git.set({"status --porcelain": {"out": " M decision-queue.md\n"}})
    _cycle(store, _cfg(store, tmp_path)).store_tick()
    assert not any(repo == "stray" and a[0] == "commit" for repo, a in fake_git.calls())


def test_rejected_queue_push_reports_diverged_and_others_keep_syncing(tmp_path, store, fake_git):
    (store.root / ".git").mkdir()
    _clone(store, tmp_path, "garden-ops", FIXTURE.read_text(encoding="utf-8"))
    _clone(store, tmp_path, "nova", PACK_QUEUE)
    rejected = " ! [rejected]        main -> main (fetch first)\nerror: failed to push some refs\n"
    fake_git.set({"remote": {"out": "origin\n"}, "rev-list --count @{u}..HEAD": {"out": "1\n"},
                  "garden-ops:push": {"rc": 1, "err": rejected},
                  "garden-ops:rebase @{u}": {"rc": 1, "err": "CONFLICT (content): Merge conflict\n"}})
    cycle = _cycle(store, _cfg(store, tmp_path))
    cycle.store_tick()
    assert cycle.errors() == [["git", "git: garden-ops diverged"]]
    calls = fake_git.calls()
    assert ("garden-ops", ["rebase", "--abort"]) in calls
    assert ("nova", ["push"]) in calls and ("store", ["push"]) in calls


# -- the import timer ---------------------------------------------------------
def test_pull_never_touches_the_clone_while_the_desk_lock_is_held(tmp_path, store, real_git, bare_clone):
    """Ruling T7b: the fetch runs outside the desk lock, the working-tree fast-forward only under it, so an
    answer write-back (under the lock) never races git rewriting the queue file."""
    clone = bare_clone("repos/nova", {"decision-queue.md": PACK_QUEUE})
    store.save_project(Project(slug="nova", path=clone.as_posix(), name="nova"))
    seed = tmp_path / "repos_nova.seed"   # a routine adds an item upstream
    (seed / "decision-queue.md").write_bytes((PACK_QUEUE + "PAK-2 · second item · nonce: QQ22\n").encode("utf-8"))
    real_git("commit", "-q", "-am", "routine: PAK-2", cwd=seed)
    real_git("push", "-q", "origin", "main", cwd=seed)
    queue = clone / "decision-queue.md"
    before = queue.read_bytes()
    head = real_git("rev-parse", "HEAD", cwd=clone).strip()
    lock = threading.Lock()
    cycle = SyncCycle(store, _cfg(store, tmp_path), lock, now=lambda: STAMP)
    lock.acquire()
    worker = threading.Thread(target=cycle.import_tick, daemon=True)
    try:
        worker.start()
        fetched = clone / ".git" / "FETCH_HEAD"
        waited = threading.Event()
        for _ in range(200):   # up to 20 s for the fetch, which needs no lock
            if fetched.is_file():
                break
            waited.wait(0.1)
        assert fetched.is_file()
        waited.wait(0.5)       # time enough for a merge that did not wait for the lock
        assert worker.is_alive()
        assert queue.read_bytes() == before
        assert real_git("rev-parse", "HEAD", cwd=clone).strip() == head
    finally:
        lock.release()
    worker.join(timeout=30)
    assert not worker.is_alive()
    assert b"PAK-2" in queue.read_bytes()
    assert {"PAK-1", "PAK-2"} <= _queue_ids(store)
    assert cycle.errors() == []


def test_import_tick_pulls_then_imports(tmp_path, store, fake_git, monkeypatch):
    _clone(store, tmp_path, "garden-ops", FIXTURE.read_text(encoding="utf-8"))
    _clone(store, tmp_path, "nova", PACK_QUEUE)
    fake_git.set({"rev-list --count @{u}..HEAD": {"out": "0\n"}})
    lock = threading.Lock()
    seen = {}
    real = sync.run_import

    def spy(store_, cfg_, **kw):
        seen["pulls_before"] = sorted(r for r, a in fake_git.calls() if a == ["merge", "--ff-only", "@{u}"])
        seen["locked"] = lock.locked()
        return real(store_, cfg_, **kw)

    monkeypatch.setattr(sync, "run_import", spy)
    t = [0.0]
    cycle = _cycle(store, _cfg(store, tmp_path), clock=lambda: t[0], lock=lock)
    cycle.import_tick()
    assert seen == {"pulls_before": ["garden-ops", "nova"], "locked": True}
    assert {"OPS-1", "PAK-1"} <= _queue_ids(store)
    assert cycle.errors() == []
    seen.clear()
    t[0] = 29 * 60.0
    cycle.import_tick()
    assert seen == {}   # not due yet
    t[0] = 30 * 60.0
    cycle.import_tick()
    assert seen["locked"]


def test_diverged_clone_skipped_others_import(tmp_path, store, fake_git):
    _clone(store, tmp_path, "garden-ops", FIXTURE.read_text(encoding="utf-8"))
    _clone(store, tmp_path, "nova", PACK_QUEUE)
    fake_git.set({"rev-list --count @{u}..HEAD": {"out": "0\n"},
                  "garden-ops:merge --ff-only": {"rc": 128, "err": "hint: Diverging branches can't be fast-forwarded\n"
                                                                "fatal: Not possible to fast-forward, aborting.\n"}})
    cycle = _cycle(store, _cfg(store, tmp_path))
    cycle.import_tick()
    assert cycle.errors() == [["git", "git: garden-ops diverged"]]
    ids = _queue_ids(store)
    assert "PAK-1" in ids and "OPS-1" not in ids


def test_import_errors_show_until_the_next_import(tmp_path, store, fake_git):
    clone = _clone(store, tmp_path, "nova", PACK_QUEUE, git_dir=False)
    (clone / "decision-queue.md").write_bytes(b"## Open\n\nAB-1 \xff\xfe broken\n")
    t = [0.0]
    cycle = _cycle(store, _cfg(store, tmp_path), clock=lambda: t[0])
    cycle.import_tick()
    errors = cycle.errors()
    assert len(errors) == 1 and errors[0][0] == "import"
    assert errors[0][1].startswith(f"{(clone / 'decision-queue.md').resolve().as_posix()}: ")
    (clone / "decision-queue.md").write_bytes(PACK_QUEUE.encode("utf-8"))
    t[0] = 30 * 60.0
    cycle.import_tick()
    assert cycle.errors() == []


def test_import_minutes_zero_never_imports(tmp_path, store, fake_git, monkeypatch):
    _clone(store, tmp_path, "nova", PACK_QUEUE)
    monkeypatch.setattr(sync, "run_import", lambda *a, **kw: pytest.fail("imported"))
    t = [0.0]
    cycle = _cycle(store, _cfg(store, tmp_path, import_minutes=0), clock=lambda: t[0])
    for t[0] in (0.0, 3600.0, 86400.0):
        cycle.import_tick()
    assert fake_git.calls() == [] and _queue_ids(store) == set()


def test_git_commit_false_runs_no_git(tmp_path, store, fake_git):
    (store.root / ".git").mkdir()
    _clone(store, tmp_path, "nova", PACK_QUEUE)
    cycle = _cycle(store, _cfg(store, tmp_path, git_commit=False))
    cycle.store_tick()
    cycle.import_tick()
    assert fake_git.calls() == []
    assert "PAK-1" in _queue_ids(store)   # the import still runs
    assert cycle.errors() == []


def test_ticks_never_raise(tmp_path, store, monkeypatch):
    def boom(*a, **kw):
        raise RuntimeError("bug")

    monkeypatch.setattr(sync, "run_import", boom)
    cycle = _cycle(store, _cfg(store, tmp_path, repos_dir=None, git_commit=False))
    cycle.import_tick()
    assert cycle.errors() == [["import", "bug"]]
    cycle = _cycle(store, _cfg(store, tmp_path, repos_dir=None))
    monkeypatch.setattr(cycle, "_commit_store", boom)
    cycle.store_tick()


def test_run_import_passes_base_for_every_queue(tmp_path, store, monkeypatch):
    clone = _clone(store, tmp_path, "nova", PACK_QUEUE, git_dir=False)
    seen = []
    real = sync.import_file
    monkeypatch.setattr(sync, "import_file", lambda s, p, **kw: seen.append(kw) or real(s, p, **kw))
    cfg = _cfg(store, tmp_path)
    report = sync.run_import(store, cfg)
    assert seen == [{"project": "nova", "base": clone, "surface": cfg.surface}]
    assert report.new == 1 and [f for f, _ in report.files] == [(clone / "decision-queue.md").resolve().as_posix()]
    assert report.found == [clone / "decision-queue.md"]


# --- v0.10.1 (supersedes 5e final review Issue 1): a lane works in its own worktree, the clone syncs ----------
def test_clone_syncs_while_a_lane_works_in_its_worktree(tmp_path, store, real_git, bare_clone, caplog):
    real_git("init", "-q", "-b", "main", cwd=store.root)
    clone = bare_clone("repos/nova", {"decision-queue.md": PACK_QUEUE})
    store.save_project(Project(slug="nova", path=clone.as_posix(), name="nova"))
    remote = tmp_path / "repos_nova.remote.git"
    seed = tmp_path / "repos_nova.seed"
    lane = tmp_path / "repos" / "_lanes" / "nova" / "X-1"
    real_git("worktree", "add", "--no-track", "-b", "dragon/X-1", lane.as_posix(), cwd=clone)
    (lane / "wip.txt").write_bytes(b"lane work in progress\n")
    queue = clone / "decision-queue.md"
    queue.write_bytes((PACK_QUEUE + "PAK-1 answer · via: dragonos\n").encode("utf-8"))   # a desk write-back
    (seed / "other.txt").write_bytes(b"routine\n")
    real_git("add", "other.txt", cwd=seed)
    real_git("commit", "-q", "-m", "routine: other", cwd=seed)
    real_git("push", "-q", "origin", "main", cwd=seed)
    t = [0.0]
    cycle = SyncCycle(store, _cfg(store, tmp_path), threading.Lock(), clock=lambda: t[0], now=lambda: STAMP)
    assert [r.path.name for r in cycle._clones()] == ["nova"]   # _lanes holds worktrees, not a clone
    with caplog.at_level("INFO", logger="dragonos.sync"):
        cycle.store_tick()                                       # commit, then push (rebased on origin)
        real_git("pull", "-q", "--rebase", "origin", "main", cwd=seed)
        (seed / "later.txt").write_bytes(b"later\n")
        real_git("add", "later.txt", cwd=seed)
        real_git("commit", "-q", "-m", "routine: later", cwd=seed)
        real_git("push", "-q", "origin", "main", cwd=seed)
        cycle.import_tick()                                      # pull fast-forward
    assert real_git("rev-parse", "--abbrev-ref", "HEAD", cwd=clone).strip() == "main"
    assert real_git("log", "-1", "--format=%s", "HEAD~1", cwd=clone).strip() == f"dragonos {STAMP}"
    assert (clone / "other.txt").is_file() and (clone / "later.txt").is_file()
    assert real_git("rev-parse", "main", cwd=remote).strip() == real_git("rev-parse", "HEAD", cwd=clone).strip()
    assert "dragon/X-1" not in real_git("branch", "-a", cwd=remote)               # nothing pushed for the lane
    assert real_git("rev-parse", "--abbrev-ref", "HEAD", cwd=lane).strip() == "dragon/X-1"
    assert (lane / "wip.txt").read_bytes() == b"lane work in progress\n"
    assert not any("a lane holds it" in r.getMessage() for r in caplog.records)
    assert cycle.errors() == []


def test_import_tick_fetches_outside_desk_lock(tmp_path, store, monkeypatch):
    import importlib

    from dragonos.config import AdapterSpec
    folder = tmp_path / "plug"
    folder.mkdir()
    (folder / "lockspy_plug.py").write_text(
        'SOURCE = "lockspy"\nlock = None\nseen = {}\n'
        'def fetch(options):\n    seen["fetch"] = lock.locked()\n    return "x"\n'
        'def import_items(store, options, *, by, fetched):\n    seen["import"] = lock.locked()\n'
        '    seen["fetched"] = fetched\n    return {}\n', encoding="utf-8")
    monkeypatch.syspath_prepend(str(folder))
    module = importlib.import_module("lockspy_plug")
    monkeypatch.setitem(sys.modules, "lockspy_plug", module)
    lock = threading.Lock()
    module.lock = lock
    cfg = _cfg(store, tmp_path, repos_dir=None, git_commit=False, import_minutes=1,
               adapters=[AdapterSpec(module="lockspy_plug", path=str(folder))])
    cycle = SyncCycle(store, cfg, lock)
    cycle.import_tick()
    assert module.seen == {"fetch": False, "import": True, "fetched": "x"}
    assert cycle.errors() == []


def test_store_tick_publishes_without_git_commit(tmp_path, store, real_git, bare_clone):
    from dragonos.brief import render_brief, write_brief
    from dragonos.config import BriefPublish
    from dragonos.lanes.records import LaneStore
    clone = bare_clone("pub")
    real_git("checkout", "-q", "-b", "briefs", cwd=clone)
    real_git("push", "-q", "-u", "origin", "briefs", cwd=clone)
    store.save(Item(id="N-1", kind="ask", state="needs-owner", title="Pick"))
    write_brief(store, LaneStore(store), "2026-10-31")
    cfg = _cfg(store, tmp_path, git_commit=False, brief_publish=BriefPublish(clone, "briefs", "ops/brief"))
    cycle = _cycle(store, cfg, git_cmd=("git",))
    assert cycle.brief_status() is None
    cycle.store_tick()
    shown = real_git("show", "briefs:ops/brief/2026-10-31.md", cwd=tmp_path / "pub.remote.git")
    assert shown == render_brief(store, LaneStore(store), "2026-10-31", redacted=True)
    assert cycle.brief_status() == "brief: published 2026-10-31"


def test_brief_status_none_without_brief_publish(tmp_path, store):
    cycle = _cycle(store, _cfg(store, tmp_path, git_commit=False))
    cycle.store_tick()
    assert cycle.brief_status() is None


# -- v0.18.0: hub repos' PRs every hubs.import_minutes ---------------------------------------------------------------

def _gh_spy(monkeypatch):
    from dragonos.adapters import github
    calls = []

    def fetch(options):
        calls.append(("fetch", list(options["repos"])))
        return {r: {"open": [], "closed": {}} for r in options["repos"]}

    def import_items(store, options, *, by, fetched=None):
        calls.append(("import", list(options["repos"])))
        return {}

    monkeypatch.setattr(github, "fetch", fetch)
    monkeypatch.setattr(github, "import_items", import_items)
    return calls


def _gh_cfg(store, tmp_path, **kw):
    from dragonos.config import AdapterSpec, HubMap, HubsConfig, ProactiveConfig, WakerConfig
    spec = AdapterSpec("dragonos.adapters.github", options={
        "repos": ["o/nova-app", "o/site", "o/other"], "token_file": "t", "project_map": {"o/site": "nova"}})
    cfg = _cfg(store, tmp_path, repos_dir=None, git_commit=False, adapters=[spec], **kw)
    cfg.hubs = HubsConfig(map={"nova": HubMap(("nova",), ("o/nova-app",))})
    cfg.waker = WakerConfig(enabled=True, proactive=ProactiveConfig(enabled=True))
    return cfg


def test_hub_repos_import_every_five_minutes_others_every_thirty(tmp_path, store, monkeypatch):
    calls = _gh_spy(monkeypatch)
    t = [0.0]
    cycle = _cycle(store, _gh_cfg(store, tmp_path), clock=lambda: t[0])
    cycle.import_tick()                                    # the full import: every repo
    assert calls == [("fetch", ["o/nova-app", "o/site", "o/other"]), ("import", ["o/nova-app", "o/site", "o/other"])]
    calls.clear()
    for t[0] in (60.0, 299.0):
        cycle.import_tick()
    assert calls == []
    t[0] = 300.0                                           # 5 minutes: the hub repos only
    cycle.import_tick()
    assert calls == [("fetch", ["o/nova-app", "o/site"]), ("import", ["o/nova-app", "o/site"])]
    calls.clear()
    t[0] = 1800.0                                          # 30 minutes: the full import again
    cycle.import_tick()
    assert calls == [("fetch", ["o/nova-app", "o/site", "o/other"]), ("import", ["o/nova-app", "o/site", "o/other"])]
    assert cycle.errors() == []


def test_hub_import_off_without_hubs_or_at_zero(tmp_path, store, monkeypatch):
    from dragonos.config import HubsConfig
    calls = _gh_spy(monkeypatch)
    t = [0.0]
    cfg = _gh_cfg(store, tmp_path, import_minutes=0)
    cfg.hubs = HubsConfig(map=cfg.hubs.map, import_minutes=0)
    cycle = _cycle(store, cfg, clock=lambda: t[0])
    for t[0] in (0.0, 300.0, 3600.0):
        cycle.import_tick()
    cfg.hubs = HubsConfig()
    cfg.import_minutes = 30
    for t[0] in (4000.0, 4300.0):
        cycle.import_tick()
    assert calls == [("fetch", ["o/nova-app", "o/site", "o/other"]), ("import", ["o/nova-app", "o/site", "o/other"])]


def test_hub_import_runs_with_import_minutes_off_and_reports_errors(tmp_path, store, monkeypatch):
    from dragonos.adapters import github
    calls = _gh_spy(monkeypatch)
    t = [0.0]
    cycle = _cycle(store, _gh_cfg(store, tmp_path, import_minutes=0), clock=lambda: t[0])
    cycle.import_tick()
    assert calls == [("fetch", ["o/nova-app", "o/site"]), ("import", ["o/nova-app", "o/site"])]
    monkeypatch.setattr(github, "fetch", lambda options: (_ for _ in ()).throw(RuntimeError("boom")))
    t[0] = 300.0
    cycle.import_tick()
    assert cycle.errors() == [["import", "hub repos: adapter dragonos.adapters.github: boom"]]
    # backoff: 10 minutes after one failure, 20 after two, at most 60
    tries = []
    monkeypatch.setattr(github, "fetch", lambda options: (tries.append(t[0]), (_ for _ in ()).throw(
        RuntimeError("boom")))[1])
    for t[0] in [float(x) for x in range(360, 7200, 60)]:
        cycle.import_tick()
    assert tries == [900.0, 2100.0, 4500.0]   # the next wait is capped at 60 minutes (8100 s, past this loop)


def test_hub_import_off_while_proactive_is_off(tmp_path, store, monkeypatch):
    from dragonos.config import WakerConfig
    calls = _gh_spy(monkeypatch)
    t = [0.0]
    cfg = _gh_cfg(store, tmp_path, import_minutes=0)
    cfg.waker = WakerConfig()
    cycle = _cycle(store, cfg, clock=lambda: t[0])
    for t[0] in (0.0, 300.0, 3600.0):
        cycle.import_tick()
    assert calls == []


@pytest.mark.parametrize("enabled", [False, True])
def test_import_hands_the_planner_flag_to_the_adapters(tmp_path, monkeypatch, enabled):
    """v0.18.0 planner: an import loads the adapters with config ``planner.enabled`` (the GitHub adapter reads each
    mapped repo's last push only then)."""
    from dragonos.adapters import plugin
    from dragonos.config import PlannerConfig
    seen = []
    monkeypatch.setattr(plugin, "load_adapters", lambda specs, **kw: (seen.append(kw), ([], []))[1])
    cfg = Config(store=tmp_path / "store", planner=PlannerConfig(enabled=enabled))
    sync._run_adapters(Store(tmp_path / "store"), cfg, sync.ImportReport())
    assert seen == [{"planner": enabled, "worker_refs": {}}]   # Hubs Phase 9: worker_refs off


def test_hub_import_backs_off_on_a_repo_github_refused(tmp_path, store, monkeypatch):
    from dragonos.adapters import github
    from dragonos.adapters.github_api import GitHubError
    _gh_spy(monkeypatch)
    tries = []

    def fetch(options):
        tries.append(t[0])
        return {"o/nova-app": GitHubError(429, "rate limited"), "o/site": {"open": [], "closed": {}}}

    monkeypatch.setattr(github, "fetch", fetch)
    t = [0.0]
    cycle = _cycle(store, _gh_cfg(store, tmp_path, import_minutes=0), clock=lambda: t[0])
    for t[0] in [float(x) for x in range(0, 3000, 60)]:
        cycle.import_tick()
    assert tries == [0.0, 600.0, 1800.0]                     # 10, then 20 minutes: the 429 counts as a failure
    assert len(cycle.errors()) == 1 and cycle.errors()[0][1].startswith("hub repos: o/nova-app: ")


def test_hub_import_needs_the_waker_on_and_passes_the_planner_flag(tmp_path, store, monkeypatch):
    from dragonos.adapters import plugin
    from dragonos.config import PlannerConfig
    calls = _gh_spy(monkeypatch)
    t = [0.0]
    cfg = _gh_cfg(store, tmp_path, import_minutes=0)
    cfg.waker.enabled = False
    cycle = _cycle(store, cfg, clock=lambda: t[0])
    cycle.import_tick()
    assert calls == []
    cfg.waker.enabled = True
    cfg.planner = PlannerConfig(enabled=True)
    seen = []
    real = plugin.load_adapters
    monkeypatch.setattr(plugin, "load_adapters", lambda specs, **kw: (seen.append(kw), real(specs, **kw))[1])
    t[0] = 300.0
    cycle.import_tick()
    assert seen == [{"planner": True, "worker_refs": {}}] and calls[0] == ("fetch", ["o/nova-app", "o/site"])


def test_imports_hand_the_hub_repos_as_worker_refs_only_while_on(tmp_path, store, monkeypatch):
    """Hubs Phase 9: with hubs.worker_refs on, the full and the hub import load the GitHub adapter with the hub repos
    as its worker_refs option (it reads their worker branches); off, none."""
    from dragonos.adapters import github
    seen = []

    def fetch(options):
        seen.append(dict(options.get("worker_refs") or {}))
        return {r: {"open": [], "closed": {}} for r in options["repos"]}

    monkeypatch.setattr(github, "fetch", fetch)
    monkeypatch.setattr(github, "import_items", lambda store, options, *, by, fetched=None: {})
    t = [0.0]
    cfg = _gh_cfg(store, tmp_path)
    cycle = _cycle(store, cfg, clock=lambda: t[0])
    cycle.import_tick()
    assert seen == [{}]
    cfg.hubs.worker_refs = True
    t[0] = 300.0
    cycle.import_tick()   # the hub import
    t[0] = 3600.0
    cycle.import_tick()   # the full import
    assert seen[1:] == [{"o/nova-app": "nova", "o/site": "nova"}] * 2   # each repo with the hub that owns it


def test_run_import_with_proactive_on_reads_class_fields_and_the_merged_table(tmp_path, store, monkeypatch):
    from dragonos.config import ProactiveConfig, WakerConfig, queue_surface
    _clone(store, tmp_path, "nova", PACK_QUEUE, git_dir=False)
    seen = []
    real = sync.import_file
    monkeypatch.setattr(sync, "import_file", lambda s, p, **kw: seen.append(kw) or real(s, p, **kw))
    cfg = _cfg(store, tmp_path)
    cfg.waker = WakerConfig(proactive=ProactiveConfig(enabled=True))
    sync.run_import(store, cfg)
    assert seen[0]["proactive"] is True and seen[0]["surface"] == queue_surface(cfg) != cfg.surface
