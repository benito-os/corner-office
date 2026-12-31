"""Plan 5a Task 3: an adapter's ``follow_up`` runs on a DragonOS worker after the answer commits, outside the
desk lock, in order per adapter; a failure is ledgered by ``dragonos`` and marks the card ``unfinished``.

Each test writes tiny adapter modules into ``tmp_path / "plug"`` (the ``plug`` fixture, as in test_plugin)."""
from __future__ import annotations

import sys
import threading
import time

import pytest

from dragonos.adapters.followup import FollowUps
from dragonos.adapters.plugin import answer_hooks, load_adapters
from dragonos.config import AdapterSpec
from dragonos.desk.answers import answer_item
from dragonos.store.items import Item, Option
from dragonos.store.store import Store



@pytest.fixture
def plug(tmp_path):
    """``write(name, source)`` writes ``plug/<name>.py``; teardown forgets the modules and the path."""
    folder = tmp_path / "plug"
    folder.mkdir()
    names: list[str] = []

    def write(name: str, source: str) -> AdapterSpec:
        (folder / f"{name}.py").write_text(source, encoding="utf-8")
        names.append(name)
        return AdapterSpec(module=name, path=str(folder))

    yield write
    for n in names:
        sys.modules.pop(n, None)
    sys.path[:] = [p for p in sys.path if p != str(folder)]

SLOW = '''
SOURCE = "slow"
calls = []
fail = set()

def import_items(store, options, *, by):
    return {}

def follow_up(store, item, options):
    if item.id in fail:
        raise RuntimeError("boom")
    calls.append((item.id, item.state, options))
'''


def _item(store: Store, iid: str, source: str = "slow") -> Item:
    store.save(Item(id=iid, kind="decision", state="needs-owner", title="Pick one", source=source,
                    options=[Option("yes", "Yes"), Option("no", "No")]))
    return store.get(iid)


def _wait(cond, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "store")
    yield s
    s.close()


def _adapter(plug, options=None):
    spec = plug("slow_plug", SLOW)
    spec.options = options or {"k": "v"}
    adapters, errors = load_adapters([spec])
    assert not errors
    return adapters[0], sys.modules["slow_plug"]


def test_follow_up_runs_after_gate_released(plug, store):
    adapter, mod = _adapter(plug)
    gate = threading.Lock()
    followups = FollowUps(store, gate=gate)
    try:
        _item(store, "SLOW-1")
        hooks = answer_hooks([adapter], followups)
        with gate:   # the desk lock, held by the answering caller
            reply = answer_item(store, None, "SLOW-1", "yes", "", "desk", hooks=hooks)
            assert reply["state"] == "done"
            time.sleep(0.2)
            assert mod.calls == []
        assert _wait(lambda: mod.calls == [("SLOW-1", "done", {"k": "v"})])
    finally:
        followups.close()


def test_follow_up_order_per_adapter(plug, store):
    adapter, mod = _adapter(plug)
    gate = threading.Lock()
    followups = FollowUps(store, gate=gate)
    try:
        for n in (1, 2, 3):
            _item(store, f"SLOW-{n}")
        with gate:
            for n in (1, 2, 3):
                followups.submit(adapter, f"SLOW-{n}")
        assert _wait(lambda: len(mod.calls) == 3)
        assert [c[0] for c in mod.calls] == ["SLOW-1", "SLOW-2", "SLOW-3"]
        assert any(t.name == "dragonos-follow-slow" for t in threading.enumerate())
    finally:
        followups.close()


def test_follow_up_failure_ledgers_and_marks_unfinished(plug, store):
    adapter, mod = _adapter(plug)
    mod.fail.add("SLOW-1")
    followups = FollowUps(store)
    try:
        _item(store, "SLOW-1")
        _item(store, "SLOW-2")
        followups.submit(adapter, "SLOW-1")
        assert _wait(lambda: store.get("SLOW-1").extra.get("unfinished") is not None)
        assert store.get("SLOW-1").extra["unfinished"] == "follow-up failed: boom"
        lines = store.ledger_for("SLOW-1")
        failed = [ln for ln in lines if "adapter slow: follow-up failed: boom" in ln]
        assert failed and "by: dragonos · " in failed[-1]
        followups.submit(adapter, "SLOW-2")   # the worker goes on
        assert _wait(lambda: [c[0] for c in mod.calls] == ["SLOW-2"])
    finally:
        followups.close()


def test_answer_hooks_submit_follow_up(plug, store):
    adapter, mod = _adapter(plug)
    assert not hasattr(mod, "on_answer")
    followups = FollowUps(store)
    try:
        hooks = answer_hooks([adapter], followups)
        assert set(hooks) == {"slow"}
        _item(store, "SLOW-1")
        reply = answer_item(store, None, "SLOW-1", "yes", "", "desk", hooks=hooks)
        assert reply["state"] == "done"
        assert _wait(lambda: [c[0] for c in mod.calls] == ["SLOW-1"])
    finally:
        followups.close()
    # Without followups the hook exists (the adapter has follow_up) but does nothing for it.
    bare = answer_hooks([adapter])
    assert set(bare) == {"slow"}
    _item(store, "SLOW-2")
    answer_item(store, None, "SLOW-2", "yes", "", "desk", hooks=bare)
    time.sleep(0.1)
    assert [c[0] for c in mod.calls] == ["SLOW-1"]


def test_answer_hooks_on_answer_then_submit(plug, store):
    spec = plug("both_plug", '''
SOURCE = "both"
order = []

def import_items(store, options, *, by):
    return {}

def on_answer(store, item, options):
    order.append("on_answer")

def follow_up(store, item, options):
    order.append("follow_up")
''')
    adapters, _ = load_adapters([spec])
    mod = sys.modules["both_plug"]
    followups = FollowUps(store)
    try:
        _item(store, "BOTH-1", source="both")
        answer_item(store, None, "BOTH-1", "yes", "", "desk", hooks=answer_hooks(adapters, followups))
        assert _wait(lambda: mod.order == ["on_answer", "follow_up"])
    finally:
        followups.close()


def test_on_answer_raising_skips_follow_up(plug, store):
    spec = plug("raise_plug", '''
SOURCE = "raiser"
order = []

def import_items(store, options, *, by):
    return {}

def on_answer(store, item, options):
    raise RuntimeError("no")

def follow_up(store, item, options):
    order.append("follow_up")
''')
    adapters, _ = load_adapters([spec])
    mod = sys.modules["raise_plug"]
    followups = FollowUps(store)
    try:
        _item(store, "RAISE-1", source="raiser")
        answer_item(store, None, "RAISE-1", "yes", "", "desk", hooks=answer_hooks(adapters, followups))
        time.sleep(0.3)
        assert mod.order == []
    finally:
        followups.close()


def test_close_drains_queue(plug, store):
    adapter, mod = _adapter(plug)
    gate = threading.Lock()
    followups = FollowUps(store, gate=gate)
    for n in range(1, 6):
        _item(store, f"SLOW-{n}")
    with gate:
        for n in range(1, 6):
            followups.submit(adapter, f"SLOW-{n}")
    followups.close()
    assert [c[0] for c in mod.calls] == [f"SLOW-{n}" for n in range(1, 6)]
    assert not any(t.name == "dragonos-follow-slow" and t.is_alive() for t in threading.enumerate())
    followups.submit(adapter, "SLOW-1")   # closed: dropped, never raises
    time.sleep(0.1)
    assert len(mod.calls) == 5


def test_submit_never_raises(plug, store):
    adapter, mod = _adapter(plug)
    followups = FollowUps(store)
    try:
        followups.submit(adapter, "NO-SUCH-1")   # the worker's store.get fails: logged, not ledgered
        _item(store, "SLOW-1")
        followups.submit(adapter, "SLOW-1")
        assert _wait(lambda: [c[0] for c in mod.calls] == ["SLOW-1"])
    finally:
        followups.close()


# -- follow-ups 0.10.1 item 8: resume at serve start ---------------------------------------------------

def test_resume_resubmits_pending_done_items(plug, store):
    adapter, mod = _adapter(plug)
    plain_spec = plug("plain_plug", 'SOURCE = "plain"\ndef import_items(store, options, *, by):\n    return {}\n')
    [plain], errors = load_adapters([plain_spec])
    assert not errors
    for iid, state, extra in (("SLOW-1", "done", {"pending": "merge requested"}),
                              ("SLOW-2", "done", {"pending": "close requested"}),
                              ("SLOW-3", "done", {}),
                              ("SLOW-4", "needs-owner", {"pending": "merge requested"})):
        store.save(Item(id=iid, kind="decision", state=state, title="Pick one", source="slow", extra=extra))
    store.save(Item(id="PLAIN-1", kind="decision", state="done", title="t", source="plain",
                    extra={"pending": "x"}))
    followups = FollowUps(store)
    try:
        assert followups.resume([adapter, plain]) == 2
        assert _wait(lambda: len(mod.calls) == 2)
        time.sleep(0.1)
        assert sorted(c[0] for c in mod.calls) == ["SLOW-1", "SLOW-2"]
        assert not any(t.name == "dragonos-follow-plain" for t in threading.enumerate())
    finally:
        followups.close()
