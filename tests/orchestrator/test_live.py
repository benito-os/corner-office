"""One opt-in orchestrator tick against the real Claude CLI.

Runs only with DRAGONOS_LIVE=1 (from a shell with CLAUDE_CODE_PLUGIN_DIRS unset). It uses the
default SDK client factory, the logged-in Claude subscription and one lane start.
DRAGONOS_LIVE_CLI optionally names the CLI to use; unset means the SDK's bundled CLI.
"""
import json
import os
import time

import pytest

from dragonos.adapters.decision_queue import import_file
from dragonos.config import Config
from dragonos.lanes.records import ORCHESTRATOR_ID, _local_today
from dragonos.lanes.runner import Runner
from dragonos.orchestrator.tools import MCP_TOOL_NAMES
from dragonos.store.items import Item, Option
from dragonos.store.projects import Project
from dragonos.store.store import Store

TICK_TIMEOUT = 300.0

STATUS = """# Widget shop — status

## Now

The widget shop sells widgets.

## Next

1. Write the widget price list.
2. Photograph the three widget colours.
"""

QUEUE = """# Decision queue

## Open

TQ-1 · Decide the widget colour · proposed: blue · by: 2026-12-01 · if silent: hold · nonce: AB12

## Resolved
"""


def _last_text_line(transcript):
    texts = [e.get("text") or "" for e in transcript if e.get("kind") == "text"]
    for text in reversed(texts):
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        if lines:
            return lines[-1]
    return ""


@pytest.mark.live
@pytest.mark.skipif(os.environ.get("DRAGONOS_LIVE") != "1",
                    reason="set DRAGONOS_LIVE=1 to run against the real Claude CLI")
def test_live_orchestrator_tick(tmp_path):
    proj = tmp_path / "widgets"
    (proj / "docs").mkdir(parents=True)
    (proj / "docs" / "status.md").write_text(STATUS, encoding="utf-8")
    (proj / "decision-queue.md").write_text(QUEUE, encoding="utf-8")
    store_root = tmp_path / "store"
    store_root.mkdir()
    store = Store(store_root)
    store.save_project(Project(slug="widgets", path=proj.as_posix(), name="Widgets",
                               pickup=(proj / "docs" / "status.md").as_posix(), host="laptop"))
    new, _ = import_file(store, proj / "decision-queue.md", project="widgets")
    assert new == 1
    queue_item = next(i for i in store.list_items() if i.extra.get("queue_id") == "TQ-1")
    # An owner-waiting item with options and no recommendation: the one recommend must touch.
    # (Imported asks already carry the adapter's recommended "yes", so they prove nothing.)
    store.save(Item(id="WG-1", kind="task", state="needs-owner", project="widgets",
                    title="Pick a colour for the widget", source="test",
                    options=[Option("red", "Red"), Option("blue", "Blue")]))

    cfg = Config(store=store_root, orchestrator=True, brief_hour=0, tick_minutes=20,
                 host_role="laptop", lane_hosts=["laptop"], max_lanes=1,
                 claude_cli=os.environ.get("DRAGONOS_LIVE_CLI") or None)
    runner = Runner(store, cfg)
    runner.start_thread()
    print(f"\nlive: cli {cfg.claude_cli or 'bundled'}")
    try:
        runner.tick_now()
        deadline = time.monotonic() + TICK_TIMEOUT
        while runner.orchestrator_view()["last_tick"] is None:
            lane = runner.lanes.get(ORCHESTRATOR_ID)
            assert not (lane is not None and lane.state == "stopped"), "orchestrator stopped"
            assert time.monotonic() < deadline, f"no tick result within {TICK_TIMEOUT:.0f}s"
            time.sleep(2)
        view = runner.orchestrator_view()
        print(f"live: summary {view['last_summary']!r}; changes {view['changes']}")

        assert store.get(queue_item.id).options == queue_item.options   # recommend left it alone
        seeded = store.get("WG-1")
        assert sum(1 for o in seeded.options if o.recommended) == 1, seeded.options
        assert "[orchestrator " in seeded.body, seeded.body
        assert any(" · WG-1 · " in line and "recommended" in line and "by: orchestrator" in line
                   for line in store.ledger_tail(200)), store.ledger_tail(20)
        tasks = [i for i in store.list_items() if i.id.startswith("ORC-") and i.kind == "task"
                 and i.extra.get("pickup_line")]
        assert tasks, [i.id for i in store.list_items()]
        assert (store_root / "briefs" / f"{_local_today()}.md").exists()
        last = _last_text_line(runner.lanes.transcript(ORCHESTRATOR_ID))
        assert last.startswith("Tick:"), last
        # C1: the session is confined to the dragonos MCP server, with no built-in tools.
        init = next(e for e in runner.lanes.transcript(ORCHESTRATOR_ID)
                    if e.get("kind") == "system" and e.get("subtype") == "init")
        print(f"live: init tools {init.get('tools')}; mcp_servers {init.get('mcp_servers')}")
        assert set(init["tools"]) == set(MCP_TOOL_NAMES), init["tools"]
        servers = [s.get("name") if isinstance(s, dict) else s for s in init["mcp_servers"]]
        assert servers == ["dragonos"], init["mcp_servers"]
    finally:
        try:
            print("live transcript tail:")
            for entry in runner.lanes.transcript(ORCHESTRATOR_ID)[-15:]:
                print("  " + json.dumps(entry)[:400])   # ASCII: a cp1252 console prints it
            print("live ledger tail:")
            for line in store.ledger_tail(20):
                print("  " + line[:400].encode("ascii", "backslashreplace").decode("ascii"))
        except Exception as e:  # noqa: BLE001 - the tails are diagnostics only
            print(f"live tails unavailable: {e}")
        finally:
            runner.shutdown()
