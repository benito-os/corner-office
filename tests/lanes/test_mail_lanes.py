"""Hubs build Phase 7b audit fix: a mail item (untrusted mail text) never gets a lane, here or on a remote lane
host, and its text never picks a host (placement parses no capability words from it)."""
from __future__ import annotations

import pytest

from dragonos.lanes.errors import LAPTOP_NO_LANE, MAIL_NO_LANE
from dragonos.lanes.runner import LaneError, Runner
from dragonos.store.items import Item

from .fake import init, make_factory, result, said
from .test_runner import _box, _cfg, _store


@pytest.fixture
def runner(store_root, tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    store = _store(store_root, proj, ids=("X-1",))
    for iid, source in (("G-1@00000000", "gmail-queue"), ("MAIL-2026-12-01", "mail-brief")):
        store.save(Item(id=iid, kind="ask", state="needs-owner", title="Weekly deals", project="p", source=source))
    r = Runner(store, _cfg(store), client_factory=make_factory({0: [init("s"), said("Hi"), result("s")]}, []))
    r.start_thread()
    yield r
    r.shutdown()


@pytest.mark.parametrize("iid", ["G-1@00000000", "MAIL-2026-12-01"])
def test_a_mail_item_never_gets_a_local_lane(runner, iid):
    with pytest.raises(LaneError) as e:
        runner.start(iid)
    assert str(e.value) == MAIL_NO_LANE != LAPTOP_NO_LANE
    assert runner.lanes.get(iid) is None


@pytest.mark.parametrize("iid", ["G-1@00000000", "MAIL-2026-12-01"])
def test_a_mail_item_never_gets_a_remote_lane(runner, iid):
    """The box asks a remote host for a lane through ``_request`` (also on a send to a remote item): refused there
    too, whatever placed it."""
    _box(runner)
    with pytest.raises(LaneError, match="untrusted mail"):
        runner.start(iid)
    with pytest.raises(LaneError, match="untrusted mail"):
        runner._request(iid, "laptop")
    assert runner.lanes.get(iid) is None


@pytest.mark.parametrize("iid", ["G-1@00000000", "MAIL-2026-12-01"])
def test_a_mail_item_is_never_handed_off(runner, iid):
    """``dragonos handoff`` words a mail item's refusal as a mail item, not as a laptop question."""
    with pytest.raises(LaneError) as e:
        runner.handoff(iid, to="vps")
    assert str(e.value) == MAIL_NO_LANE
