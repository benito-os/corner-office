"""Hubs build Phase 8, audit wave: a host's fixed agents/ lines (``GUARDED_UNDONE``, ``AGENTS_RELINKED``) become one
notice per kind, host and day on serve (Seen only, never pushed); any other note stays a ledger line, and no host text
reaches a notice."""
from __future__ import annotations

from urllib.parse import quote

from dragonos.claudehome.boxlinks import AGENTS_RELINKED
from dragonos.claudehome.sync import GUARDED_UNDONE
from dragonos.notices import is_notice
from dragonos.roles import NOTICE_SOURCE

from tests.desk.test_host_api import laptop, served  # noqa: F401 - the fixture


def test_agents_lines_become_one_notice_per_kind_host_and_day(served):  # noqa: F811
    s = served
    for note in (GUARDED_UNDONE, GUARDED_UNDONE, AGENTS_RELINKED, "agents: something else the host wrote"):
        assert laptop(s, "GET", f"/api/host/work?wait=0&note={quote(note, safe='')}")[0] == 200
    got = sorted(s.store.list_items(source=NOTICE_SOURCE), key=lambda i: i.id)
    assert [i.extra["agents_notice"] for i in got] == [{"kind": "relinked", "host": "laptop"},
                                                       {"kind": "undone", "host": "laptop"}]
    assert all(is_notice(i) for i in got)
    assert all("something else" not in i.title + i.body for i in got)
    assert any("something else the host wrote" in line for line in s.store.ledger_tail(20))


def test_a_branch_line_becomes_a_notice(served):  # noqa: F811
    from dragonos.claudehome.sync import GUARDED_BRANCH
    s = served
    assert laptop(s, "GET", f"/api/host/work?wait=0&note={quote(GUARDED_BRANCH, safe='')}")[0] == 200
    [n] = s.store.list_items(source=NOTICE_SOURCE)
    assert n.extra["agents_notice"] == {"kind": "branch", "host": "laptop"} and is_notice(n)
