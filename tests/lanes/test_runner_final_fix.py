"""Plan 5e final review fixes on the Runner: a lane that ends on its own (Issue 2), a start that fails
after the worktree is made (Issue 2), the round trip that must not resume a stale session (Issue 3),
the start timeout that covers git (Issue 5), the SQL handoff-request pass (Minor 8), the origin/HEAD
note (T4)."""
import datetime as dt
import subprocess
import threading
import time

import pytest

from dragonos.config import Config
from dragonos.lanes import branch
from dragonos.lanes import runner as runner_mod
from dragonos.lanes.records import LaneStore
from dragonos.lanes.runner import (CALL_TIMEOUT, START_CALL_TIMEOUT, LaneBudget, LaneError,
                                   LaneStartSlow, Runner)
from dragonos.store.projects import Project
from dragonos.store.store import Store

from .fake import init, make_factory, result, said
from .test_runner import (_box, _git, _head_branch, _needs, _on_rollout,
                          _origin_project, _spy_lane_server, _state, _store, _ago,
                          _wt, wait)
from .test_runner import created, git_env, runner, script  # noqa: F401 - fixtures


def _stamp(offset_s: float = 0.0) -> str:
    then = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=offset_s)
    return then.strftime("%Y-%m-%dT%H:%M:%SZ")


def _notes(runner, item_id="X-1"):
    return [e["text"] for e in runner.lanes.transcript(item_id) if e["kind"] == "note"]


# --- Issue 2: a lane that ends on its own runs the git half of the stop ---------------------------------
END = threading.Event()


@pytest.fixture
def end_gate():
    END.clear()
    yield END
    END.set()


# (5e Issue 2's "a lane whose stream ends commits, pushes, notes and restores" is now
# test_runner.py::test_ended_stream_runs_push_and_release: the git half ends in the worktree's removal.)
@pytest.mark.parametrize("script", [{0: [init("sess-1"), said("Hello"), result("sess-1"),
                                         ("hold", END), "end"]}])
def test_ended_lane_whose_push_fails_is_flagged_unpushed(runner, created, tmp_path, git_env,
                                                        end_gate):
    origin, work = _on_rollout(runner, tmp_path)
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    _git(_wt(runner), "commit", "-q", "--allow-empty", "-m", "lane work")
    _git(work, "remote", "set-url", "origin", (tmp_path / "gone.git").as_posix())
    end_gate.set()
    wait(lambda: _state(runner, "X-1") == "stopped" and runner.live_ids() == [], timeout=20)
    flag = runner.store.get("X-1").extra["unpushed"]
    assert flag["host"] == "laptop" and flag["reason"]
    assert any(t.startswith("push failed") for t in _notes(runner))
    assert _wt(runner).is_dir()   # a failed push keeps the worktree


@pytest.mark.parametrize("script", [{0: [init("sess-1"), said("Hello"), result("sess-1"),
                                         ("hold", END), "end"]}])
def test_start_during_the_ended_lanes_git_half_waits_for_it(runner, created, tmp_path, git_env,
                                                            end_gate):
    origin, work = _on_rollout(runner, tmp_path)
    calls, entered, release = [], threading.Event(), threading.Event()

    def run(argv, cwd):
        calls.append(argv)
        if argv[1] == "push":
            entered.set()
            assert release.wait(20)
        return branch._run(argv, cwd)

    runner.git_run = run
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    end_gate.set()
    assert entered.wait(10)
    assert runner.live_ids() == ["X-1"]   # still registered while its git half runs
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(1) as pool:
        starting = pool.submit(runner.start, "X-1")
        time.sleep(0.2)
        assert not starting.done()
        release.set()
        lane = starting.result(timeout=20)
    assert lane.state in ("running", "idle") and len(created) == 2


# --- Issue 2, worktree form: a start that fails after ensure drops the worktree it just made ---------------
def test_connect_failure_after_ensure_removes_the_fresh_worktree(runner, created, script,
                                                                 tmp_path, git_env):
    _, work = _on_rollout(runner, tmp_path)
    runner.client_factory = make_factory(script, created, fail_connects=1)
    with pytest.raises(LaneError, match="lane failed to start"):
        runner.start("X-1")
    assert _head_branch(work) == "style-rollout" and not _wt(runner).exists()
    assert runner.lanes.get("X-1").state == "stopped"
    assert _git(work, "rev-parse", "--verify", "-q", "refs/heads/dragon/X-1")   # the branch stays


def test_connect_failure_with_a_dirtied_fresh_worktree_keeps_it_with_a_note(runner, created,
                                                                            script, tmp_path,
                                                                            git_env):
    _, work = _on_rollout(runner, tmp_path)
    gate = threading.Event()
    runner.client_factory = make_factory(script, created, fail_connects=1, gate=gate)
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(1) as pool:
        starting = pool.submit(runner.start, "X-1")
        wait(lambda: runner.live_ids() == ["X-1"])
        (_wt(runner) / "a.txt").write_text("dirty")
        gate.set()
        with pytest.raises(LaneError, match="lane failed to start"):
            starting.result(timeout=20)
    assert (_wt(runner) / "a.txt").read_text() == "dirty"   # git will not remove a dirty worktree
    assert any(t.startswith("worktree kept: ") for t in _notes(runner))
    assert _head_branch(work) == "style-rollout"


def test_budget_raise_after_ensure_removes_the_fresh_worktree(runner, created, tmp_path, git_env,
                                                              monkeypatch):
    _, work = _on_rollout(runner, tmp_path)
    real, calls = runner._check_budget, []

    def second_call_raises(item_id, project=None):
        calls.append(item_id)
        if len(calls) == 2:
            raise LaneBudget("daily start ceiling reached (3)")
        real(item_id, project)

    monkeypatch.setattr(runner, "_check_budget", second_call_raises)
    with pytest.raises(LaneBudget):
        runner.start("X-1")
    assert _head_branch(work) == "style-rollout" and not _wt(runner).exists()
    assert runner.lanes.get("X-1") is None and created == []


def test_budget_raise_with_a_failed_remove_notes_the_kept_worktree(runner, created, tmp_path,
                                                                   git_env, monkeypatch):
    _, work = _on_rollout(runner, tmp_path)

    def run(argv, cwd):
        if argv[1:3] == ["worktree", "remove"]:
            return subprocess.CompletedProcess(argv, 1, "", "fatal: remove refused\n")
        return branch._run(argv, cwd)

    runner.git_run = run
    real, calls = runner._check_budget, []

    def second_call_raises(item_id, project=None):
        calls.append(item_id)
        if len(calls) == 2:
            raise LaneBudget("2 lanes live on laptop; stop one first")
        real(item_id, project)

    monkeypatch.setattr(runner, "_check_budget", second_call_raises)
    with pytest.raises(LaneBudget):
        runner.start("X-1")
    assert _head_branch(work) == "style-rollout" and _wt(runner).is_dir()
    assert runner.lanes.get("X-1") is None
    assert _notes(runner) == ["worktree kept: fatal: remove refused"]
    runner.git_run = branch._run
    lane = runner.start("X-1")   # the next start reuses the kept worktree
    wait(lambda: _state(runner, "X-1") == "idle")
    assert lane.cwd == _wt(runner).as_posix()


# --- Issue 3: laptop -> box -> laptop starts fresh with the box's note ------------------------------------
def test_round_trip_laptop_box_laptop_starts_fresh_with_the_boxs_note(store_root, tmp_path,
                                                                     monkeypatch):
    notes = _spy_lane_server(monkeypatch)
    laptop_dir, box_dir = tmp_path / "laptop-p", tmp_path / "box-p"
    laptop_dir.mkdir()
    box_dir.mkdir()
    seed = _store(store_root, laptop_dir)
    seed.save_project(Project(slug="p", path=laptop_dir.as_posix(), name="P",
                              paths={"laptop": laptop_dir.as_posix(), "vps": box_dir.as_posix()}))
    seed.close()
    script = {0: [init("sess-1"), said("Hello"), result("sess-1")]}
    made_l, made_b = [], []
    laptop_store, box_store = Store(store_root), Store(store_root)
    laptop = Runner(laptop_store,
                    Config(store=store_root, host_role="laptop", lane_hosts=["laptop", "vps"],
                           max_lanes=2, daily_starts=5),
                    lanes=LaneStore(laptop_store, root=tmp_path / "laptop-lanes"),
                    client_factory=make_factory(script, made_l))
    box = Runner(box_store,
                 Config(store=store_root, host_role="vps", lane_hosts=["vps", "laptop"],
                        max_lanes=2, daily_starts=5),
                 lanes=LaneStore(box_store, root=tmp_path / "box-lanes"),
                 client_factory=make_factory(script, made_b))
    laptop.start_thread()
    box.start_thread()
    try:
        laptop.start("X-1")                                   # 1. the laptop works it
        wait(lambda: _state(laptop, "X-1") == "idle")
        laptop._call(notes[0]({"done": "laptop half", "next": "box half", "open": ""}))
        laptop.stop("X-1", note="handoff")
        assert laptop.lanes.get("X-1").session_id == "sess-1"
        box.start("X-1")                                      # 2. the box takes it over
        wait(lambda: _state(box, "X-1") == "idle")
        assert "Last handoff (from laptop, " in made_b[0].queries[0]
        box._call(notes[1]({"done": "box half", "next": "ship it", "open": ""}))
        box.stop("X-1", note="handoff")
        # v0.10.1 (R6): the box's note must be newer than the laptop record's start by more than
        # NOTE_SKEW_S; this test runs in seconds, so the laptop's start is set two minutes back.
        record = laptop.lanes.get("X-1")
        record.started = _stamp(-120)
        laptop.lanes.save(record)
        laptop.start("X-1")                                   # 3. back on the laptop
        wait(lambda: len(made_l) == 2 and len(made_l[1].queries) >= 1)
        assert "resume" not in made_l[1].options and made_l[1].options["session_id"]
        first = made_l[1].queries[0]
        assert "Last handoff (from box, " in first and "Done: box half" in first
        assert "Next: ship it" in first
    finally:
        laptop.shutdown()
        box.shutdown()


def test_own_host_note_newer_than_the_record_starts_fresh(runner, created):
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    runner.stop("X-1")
    item = runner.store.get("X-1")
    note = dict(item.extra["handoff"], written=_stamp(120), done="later work")
    runner.store.set_extra("X-1", {"handoff": note}, by="dragonos")
    runner.start("X-1")
    wait(lambda: len(created) == 2 and len(created[1].queries) >= 1)
    assert "resume" not in created[1].options
    assert "Done: later work" in created[1].queries[0]


def test_own_stop_note_still_resumes(runner, created):
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    runner.stop("X-1")
    assert runner.store.get("X-1").extra["handoff"]["host_from"] == "laptop"
    runner.start("X-1")
    wait(lambda: len(created) == 2)
    assert created[1].options["resume"] == "sess-1"


# --- Issue 5: the start's sync wait covers git ------------------------------------------------------------
def test_start_call_timeout_covers_three_git_calls():
    assert START_CALL_TIMEOUT == CALL_TIMEOUT + 3 * branch.GIT_TIMEOUT_S


def test_slow_git_start_times_out_as_start_slow_and_goes_on(runner, created, tmp_path, git_env,
                                                           monkeypatch):
    _origin_project(runner, tmp_path)
    release = threading.Event()

    def run(argv, cwd):
        if argv[1] == "fetch":
            assert release.wait(20)
        return branch._run(argv, cwd)

    runner.git_run = run
    monkeypatch.setattr(runner_mod, "START_CALL_TIMEOUT", 0.2)
    with pytest.raises(LaneStartSlow) as info:
        runner.start("X-1")
    assert not info.value.future.done() and runner.lanes.get("X-1") is None
    release.set()
    lane = info.value.future.result(timeout=20)
    assert lane.state in ("running", "idle") and len(created) == 1


# --- Minor 8: the tick's handoff-request pass filters in SQL ---------------------------------------------
def test_items_with_extra_filters_in_sql(runner):
    _needs(runner, "X-2", handoff_request={"to": "laptop", "at": _ago(5)})
    _needs(runner, "X-3", host_pin="laptop")
    assert [i.id for i in runner.store.items_with_extra("handoff_request")] == ["X-2"]
    assert [i.id for i in runner.store.items_with_extra("host_pin")] == ["X-3"]
    with pytest.raises(ValueError):
        runner.store.items_with_extra("a') OR 1=1 --")


def test_tick_reads_handoff_requests_without_listing_items(runner, created, monkeypatch):
    _box(runner)
    _needs(runner, "X-1", handoff_request={"to": "mars", "at": _ago(5)})
    monkeypatch.setattr(runner.store, "list_items",
                        lambda **kw: (_ for _ in ()).throw(AssertionError("list_items called")))
    runner.tick()
    assert "handoff_request" not in runner.store.get("X-1").extra
    assert _notes(runner) == ["handoff failed: mars has no directory for p"]


# --- T4: a local-only current branch: the new branch starts from it, with a note ---------------------------
def test_local_only_branch_names_the_start_point(runner, created, tmp_path, git_env):
    _, work = _on_rollout(runner, tmp_path)               # style-rollout, never pushed
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    assert "style-rollout is not on origin: dragon/X-1 starts from the local branch" in _notes(runner)
    assert _git(work, "merge-base", "--is-ancestor", "style-rollout", "dragon/X-1") == ""
