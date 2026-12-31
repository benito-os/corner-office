"""Owner adapters (Plan 4c Task 7): modules named in config.yml ``adapters:``, run by ``dragonos import``,
with an optional ``on_answer`` hook called after the owner's answer commits.

Each test writes tiny adapter modules into ``tmp_path / "plug"`` and the ``plug`` fixture removes them from
``sys.modules`` and ``sys.path`` afterwards.
"""
from __future__ import annotations

import json
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest

from dragonos.adapters.plugin import (RESERVED_SOURCES, AdapterError, ImportCounts, LoadedAdapter,
                                      answer_hooks, load_adapter, load_adapters, run_fetches, run_imports)
from dragonos.config import AdapterSpec, Config, VoiceConfig
from dragonos.desk.answers import answer_item
from dragonos.store.items import Item, Option
from dragonos.store.store import Store


@pytest.fixture
def plug(tmp_path):
    """``write(name, source)`` writes ``plug/<name>.py``; teardown forgets every written module and the path."""
    folder = tmp_path / "plug"
    folder.mkdir()
    names: list[str] = []
    before = list(sys.path)

    def write(name: str, source: str) -> AdapterSpec:
        (folder / f"{name}.py").write_text(source, encoding="utf-8")
        names.append(name)
        return AdapterSpec(module=name, path=str(folder))

    write.folder = folder
    yield write
    for n in names:
        sys.modules.pop(n, None)
    sys.path[:] = [p for p in sys.path if p != str(folder)]
    assert str(folder) not in sys.path and sys.path == [p for p in before if p != str(folder)]


DEMO = '''
SOURCE = "demo"
seen = []

def import_items(store, options, *, by):
    seen.append((options, by))
    return {"new": 1}

def on_answer(store, item, options):
    seen.append(("answer", item.id, item.state, options))
'''


def _item(store: Store, iid: str = "DEMO-1", source: str = "demo") -> Item:
    item = Item(id=iid, kind="decision", state="needs-owner", title="Pick one", source=source,
                options=[Option("yes", "Yes"), Option("no", "No")])
    store.save(item)
    return store.get(iid)


def test_load_adapter_from_path(plug):
    spec = plug("demo_plug", DEMO)
    spec.options = {"pack": "/somewhere"}
    loaded = load_adapter(spec)
    assert isinstance(loaded, LoadedAdapter)
    assert loaded.source == "demo" and loaded.spec is spec and loaded.module.__name__ == "demo_plug"
    assert sys.path[0] == str(plug.folder)
    load_adapter(spec)   # the path goes in once
    assert sys.path.count(str(plug.folder)) == 1


def test_bad_adapters_raise_adapter_error(plug):
    assert {"decision-queue", "laptop", "tv", "orchestrator", "lane", "gmail-queue", "mail-brief",
            "release", "roles-opportunities", "roles-monday", "roles-notice", "hub"} == RESERVED_SOURCES
    # + Hubs build Phase 7b (mail), Phase 6 (release) and Phase 8 (roles)
    with pytest.raises(AdapterError, match="no_such_plug"):
        load_adapter(AdapterSpec(module="no_such_plug", path=str(plug.folder)))
    reserved = plug("reserved_plug", 'SOURCE = "laptop"\ndef import_items(store, options, *, by): return {}\n')
    with pytest.raises(AdapterError, match="reserved_plug"):
        load_adapter(reserved)
    bad = plug("badsource_plug", 'SOURCE = "Bad!"\ndef import_items(store, options, *, by): return {}\n')
    with pytest.raises(AdapterError, match="badsource_plug"):
        load_adapter(bad)
    nosrc = plug("nosource_plug", 'def import_items(store, options, *, by): return {}\n')
    with pytest.raises(AdapterError, match="nosource_plug"):
        load_adapter(nosrc)
    noimp = plug("noimport_plug", 'SOURCE = "noimp"\n')
    with pytest.raises(AdapterError, match="noimport_plug"):
        load_adapter(noimp)
    broken = plug("broken_plug", 'raise RuntimeError("at import")\n')
    with pytest.raises(AdapterError, match="broken_plug"):
        load_adapter(broken)
    good = plug("demo_plug", DEMO)
    loaded, errors = load_adapters([noimp, good, reserved])
    assert [a.source for a in loaded] == ["demo"]
    assert len(errors) == 2 and all(isinstance(e, AdapterError) for e in errors)


def test_run_imports_isolates_failures(plug, tmp_path):
    first = plug("boom_plug", 'SOURCE = "boom"\ndef import_items(store, options, *, by):\n'
                              '    raise RuntimeError("boom")\n')
    second = plug("two_plug", 'SOURCE = "two"\nseen = []\ndef import_items(store, options, *, by):\n'
                             '    seen.append(by)\n    return {"new": 2}\n')
    third = plug("counts_plug", 'from dragonos.adapters.plugin import ImportCounts\nSOURCE = "three"\n'
                                'def import_items(store, options, *, by):\n'
                                '    return ImportCounts(updated=1, closed=3)\n')
    adapters, errors = load_adapters([first, second, third])
    assert errors == []
    store = Store(tmp_path / "store")
    try:
        results = run_imports(store, adapters)
    finally:
        store.close()
    assert [a.source for a, _ in results] == ["boom", "two", "three"]
    assert isinstance(results[0][1], RuntimeError) and str(results[0][1]) == "boom"
    assert results[1][1] == ImportCounts(new=2)
    assert results[2][1] == ImportCounts(updated=1, closed=3)
    assert sys.modules["two_plug"].seen == ["adapter:two"]


FETCHING = '''
from dragonos.store.items import Item, Option
SOURCE = "fetching"

def fetch(options):
    return {"n": 3}

def import_items(store, options, *, by, fetched):
    for i in range(fetched["n"]):
        store.save(Item(id=f"FET-{i + 1}", kind="decision", state="needs-owner", title="t", source=SOURCE,
                        options=[Option("yes", "Yes")]))
    return {"new": fetched["n"]}
'''


def test_fetch_result_reaches_import_items(plug, tmp_path):
    adapters, errors = load_adapters([plug("fetching_plug", FETCHING)])
    assert errors == []
    fetched = run_fetches(adapters, timeout=5)
    assert fetched == {"fetching": {"n": 3}}
    store = Store(tmp_path / "store")
    try:
        results = run_imports(store, adapters, fetched=fetched)
        assert results[0][1] == ImportCounts(new=3)
        assert {i.id for i in store.list_items()} == {"FET-1", "FET-2", "FET-3"}
        assert run_imports(store, adapters)[0][1] == ImportCounts(new=3)   # fetched=None: fetch runs inline
    finally:
        store.close()


def test_import_items_without_fetched_param_still_called(plug, tmp_path):
    old = plug("oldsig_plug", 'SOURCE = "oldsig"\nseen = []\ndef fetch(options):\n    return "data"\n'
                              'def import_items(store, options, *, by):\n    seen.append(by)\n'
                              '    return {"updated": 1}\n')
    kw = plug("kwargs_plug", 'SOURCE = "kwsig"\nseen = []\ndef fetch(options):\n    return "data"\n'
                             'def import_items(store, options, **kw):\n    seen.append(kw)\n'
                             '    return {"new": 1}\n')
    adapters, _ = load_adapters([old, kw])
    store = Store(tmp_path / "store")
    try:
        results = run_imports(store, adapters, fetched=run_fetches(adapters, timeout=5))
    finally:
        store.close()
    assert results[0][1] == ImportCounts(updated=1) and results[1][1] == ImportCounts(new=1)
    assert sys.modules["oldsig_plug"].seen == ["adapter:oldsig"]
    assert sys.modules["kwargs_plug"].seen == [{"by": "adapter:kwsig", "fetched": "data"}]


def test_fetch_raises_skips_import(plug, tmp_path):
    down = plug("down_plug", 'SOURCE = "down"\ncalled = False\ndef fetch(options):\n'
                             '    raise RuntimeError("down")\ndef import_items(store, options, *, by, fetched):\n'
                             '    global called\n    called = True\n    return {}\n')
    nxt = plug("next_plug", 'SOURCE = "next"\ndef import_items(store, options, *, by):\n    return {"new": 4}\n')
    adapters, _ = load_adapters([down, nxt])
    fetched = run_fetches(adapters, timeout=5)
    assert set(fetched) == {"down"}   # adapters without fetch are absent
    store = Store(tmp_path / "store")
    try:
        results = run_imports(store, adapters, fetched=fetched)
    finally:
        store.close()
    assert isinstance(results[0][1], RuntimeError) and str(results[0][1]) == "down"
    assert sys.modules["down_plug"].called is False
    assert results[1][1] == ImportCounts(new=4)


def test_fetch_timeout(plug):
    slow = plug("slow_plug", 'import time\nSOURCE = "slow"\ndef fetch(options):\n    time.sleep(5)\n'
                             'def import_items(store, options, *, by): return {}\n')
    adapters, _ = load_adapters([slow])
    started = time.monotonic()
    fetched = run_fetches(adapters, timeout=0.2)
    assert time.monotonic() - started < 1
    assert isinstance(fetched["slow"], TimeoutError)
    assert str(fetched["slow"]) == "fetch timed out after 0.2 s"


def test_fetch_and_follow_up_must_be_callable(plug):
    bad_fetch = plug("badfetch_plug", 'SOURCE = "badf"\nfetch = 3\ndef import_items(store, options, *, by): '
                                      'return {}\n')
    with pytest.raises(AdapterError, match="fetch is not callable"):
        load_adapter(bad_fetch)
    bad_follow = plug("badfollow_plug", 'SOURCE = "badu"\nfollow_up = "x"\n'
                                        'def import_items(store, options, *, by): return {}\n')
    with pytest.raises(AdapterError, match="follow_up is not callable"):
        load_adapter(bad_follow)


def test_answer_hook_runs_after_commit(plug, tmp_path):
    spec = plug("demo_plug", DEMO)
    spec.options = {"k": "v"}
    adapters, _ = load_adapters([spec])
    hooks = answer_hooks(adapters)
    assert set(hooks) == {"demo"}
    store = Store(tmp_path / "store")
    try:
        _item(store)
        _item(store, "OTHER-1", source="elsewhere")
        reply = answer_item(store, None, "DEMO-1", "yes", "", "desk", hooks=hooks)
        assert reply["state"] == "done" and reply["adapter"] == "written"
        assert sys.modules["demo_plug"].seen == [("answer", "DEMO-1", "done", {"k": "v"})]
        other = answer_item(store, None, "OTHER-1", "no", "", "desk", hooks=hooks)
        assert "adapter" not in other
        assert len(sys.modules["demo_plug"].seen) == 1
    finally:
        store.close()


def test_answer_hook_failure_is_ledgered_not_fatal(plug, tmp_path):
    spec = plug("fail_plug", 'SOURCE = "demo"\ndef import_items(store, options, *, by): return {}\n'
                             'def on_answer(store, item, options):\n    raise RuntimeError("boom")\n')
    adapters, _ = load_adapters([spec])
    store = Store(tmp_path / "store")
    try:
        _item(store)
        reply = answer_item(store, None, "DEMO-1", "yes", "", "desk", hooks=answer_hooks(adapters))
        assert reply["adapter"] == "failed: boom"
        assert store.get("DEMO-1").state == "done"
        assert "adapter demo: answer not written back: boom" in store.ledger_for("DEMO-1")[-1]
    finally:
        store.close()


def test_hooks_skip_adapters_without_on_answer(plug):
    spec = plug("quiet_plug", 'SOURCE = "quiet"\ndef import_items(store, options, *, by): return {}\n')
    adapters, _ = load_adapters([spec])
    assert answer_hooks(adapters) == {}


def test_desk_and_engine_pass_hooks(plug, tmp_path, login):
    from dragonos.desk.server import make_server
    from dragonos.voice.engine import VoiceEngine
    from dragonos.voice.undo import Held

    calls: list[str] = []

    def hook(store, item):
        calls.append(item.id)

    hooks = {"demo": hook}
    store = Store(tmp_path / "store")
    server = make_server(store, Config(store=store.root, port=0), answer_hooks=hooks)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        _item(store)
        host, port = server.server_address[:2]
        login(server)   # the answer route needs a session (Plan 5)
        req = urllib.request.Request(f"http://{host}:{port}/api/items/DEMO-1/answer",
                                     data=json.dumps({"option_id": "yes"}).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=10) as r:
            body = json.loads(r.read())
        assert body["adapter"] == "written" and calls == ["DEMO-1"]
        # the default engine make_server builds carries the hooks too
        assert server.engine.answer_hooks is hooks
    finally:
        server.shutdown()
        server.server_close()
        server.engine.close()
        thread.join(timeout=5)
    engine = VoiceEngine(store, server.hub, VoiceConfig(), desk_lock=threading.Lock(), answer_hooks=hooks)
    try:
        item = _item(store, "DEMO-2")
        engine._commit(Held("DEMO-2", "yes", "", item.updated, item.title, "Yes", 0.0))
        assert store.get("DEMO-2").state == "done" and calls == ["DEMO-1", "DEMO-2"]
    finally:
        engine.close()
        store.close()


# -- follow-ups 0.10.1 item 9: adapter status lines for dragonos status ----------------------------------

def test_status_lines(plug):
    from dragonos.adapters.plugin import status_lines
    base = 'def import_items(store, options, *, by):\n    return {}\n'
    specs = [plug("st_ok", 'SOURCE = "stok"\n' + base + 'def status_line(options):\n    return f"stok: {options[\'k\']}"\n'),
             plug("st_none", 'SOURCE = "stnone"\n' + base + 'def status_line(options):\n    return None\n'),
             plug("st_boom", 'SOURCE = "stboom"\n' + base + 'def status_line(options):\n    raise RuntimeError("bad")\n'),
             plug("st_bare", 'SOURCE = "stbare"\n' + base)]
    specs[0].options = {"k": "v"}
    adapters, errors = load_adapters(specs)
    assert not errors
    assert status_lines(adapters) == ["stok: v", "stboom: status failed: bad"]
