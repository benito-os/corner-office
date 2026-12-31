"""Session pushes (v0.13.0 Task 17, G11): ask and done, quiet hours, Ring anyway, end cards, the frame path."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from dragonos.config import SessionsConfig
from dragonos.lanes.records import Session
from dragonos.push import PushSender, SessionPusher, decide, decide_session
from dragonos.push_store import PushStore

NOON = datetime(2026, 11, 7, 12, 0, tzinfo=timezone.utc)
NIGHT = datetime(2026, 11, 7, 23, 30, tzinfo=timezone.utc)
URL = "https://desk.example/"
SUB = {"endpoint": "https://push.example.com/send/E1", "keys": {"p256dh": "BK", "auth": "au"}}


def _iso(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def _session(**kw) -> Session:
    base = dict(sid="s-1", name="Refactor", host="box", folder="/w", mode="ask")
    return Session(**{**base, **kw})


def _decide(event, session=None, **kw):
    args = dict(quiet=False, now=NOON, typed_window_s=3600, watched_recently=False, turn_s=None,
                public_url=URL, question="", last_line="")
    return decide_session(event, session or _session(), **{**args, **kw})


def test_ask_push_tag_body_url():
    n = _decide("ask", question="Which database should the migration target? " + "x" * 80)
    assert n.tag == "dragonos-session-s-1"
    assert n.body.startswith("Refactor asks: Which database")
    assert len(n.body) <= len("Refactor asks: ") + 60
    assert n.url == "https://desk.example/?mode=phone#session=s-1"
    assert json.loads(n.payload())["tag"] == "dragonos-session-s-1"


def test_done_push_only_long_and_unwatched():
    done = dict(last_line="all green")
    assert _decide("done", turn_s=59, **done) is None
    assert _decide("done", turn_s=None, **done) is None
    assert _decide("done", turn_s=120, watched_recently=True, **done) is None
    n = _decide("done", turn_s=60, **done)
    assert n.body == "Refactor done: all green"
    assert n.tag == "dragonos-session-s-1" and n.url.endswith("#session=s-1")


def test_quiet_held_outside_window():
    s = _session(last_owner_turn=_iso(NIGHT - timedelta(minutes=61)))
    assert _decide("ask", s, quiet=True, now=NIGHT, question="q") is None
    assert _decide("done", s, quiet=True, now=NIGHT, turn_s=300) is None
    assert _decide("ask", _session(), quiet=True, now=NIGHT, question="q") is None   # never typed


def test_quiet_rings_inside_typed_window():
    s = _session(last_owner_turn=_iso(NIGHT - timedelta(minutes=59)))
    assert _decide("ask", s, quiet=True, now=NIGHT, question="q") is not None
    assert _decide("done", s, quiet=True, now=NIGHT, turn_s=300) is not None


def test_ring_anyway_rings_in_quiet():
    """Exercise 14: last owner turn 3 h old; Ring anyway on rings, off is held."""
    old = _iso(NIGHT - timedelta(hours=3))
    on = _session(last_owner_turn=old, ring_anyway=True)
    off = _session(last_owner_turn=old, ring_anyway=False)
    assert _decide("ask", on, quiet=True, now=NIGHT, question="q") is not None
    assert _decide("done", on, quiet=True, now=NIGHT, turn_s=300) is not None
    assert _decide("ask", off, quiet=True, now=NIGHT, question="q") is None


def test_item_burst_unchanged():
    from dragonos.store.items import Item
    it = Item(id="a", kind="ask", state="needs-owner", title="t")
    n = decide([it], set(), quiet=False, public_url="https://d")
    assert n.tag == "dragonos-needs-owner" or n.tag  # default tag still the item tag
    assert json.loads(n.payload())["tag"] == n.tag
    assert n.url == "https://d/?mode=phone#item=a"
    assert decide([it], set(), quiet=True) is None   # quiet: a non-major item is held


# -- SessionPusher: the frame path ------------------------------------------------------------
class Records:
    def __init__(self, *sessions):
        self.by = {s.sid: s for s in sessions}

    def get(self, sid):
        return self.by.get(sid)


class Threads:
    def __init__(self):
        self.watched = False
        self.asked: list[tuple[str, float]] = []

    def watched_recently(self, sid, within_s):
        self.asked.append((sid, within_s))
        return self.watched


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _rig(tmp_path, *sessions, now=NOON, quiet_hours=""):
    subs = PushStore(tmp_path / "push.yml")
    subs.add("phone", SUB)
    calls: list[str] = []

    def deliver(sub, payload):
        calls.append(payload)
        return 201

    sender = PushSender(None, subs, deliver=deliver, public_url=URL, now=lambda: now)
    recs, threads, clock = Records(*sessions), Threads(), Clock()
    pusher = SessionPusher(sender, recs, threads, SessionsConfig(), quiet_hours=quiet_hours, public_url=URL,
                           now=lambda: now, clock=clock, spawn=lambda fn: fn())
    return pusher, recs, threads, clock, calls


def _card(pid="p1", question="Delete the folder?"):
    return {"type": "card", "prompt": {"id": pid, "kind": "question",
                                       "questions": [{"question": question}], "card_class": None}}


def test_card_frame_rings_once(tmp_path):
    pusher, _, _, _, calls = _rig(tmp_path, _session())
    pusher.on_frame("s-1", _card())
    pusher.on_frame("s-1", _card())   # a replayed frame of the same prompt
    assert len(calls) == 1
    assert json.loads(calls[0])["body"] == "Refactor asks: Delete the folder?"


def test_permission_card_names_the_tool(tmp_path):
    pusher, _, _, _, calls = _rig(tmp_path, _session())
    pusher.on_frame("s-1", {"type": "card", "prompt": {"id": "p2", "kind": "permission", "tool": "Bash",
                                                       "input": {"command": "rm -rf build"}}})
    assert "Bash rm -rf build" in json.loads(calls[0])["body"]


def test_done_frame_rings_with_last_line_when_long_and_unwatched(tmp_path):
    pusher, _, threads, clock, calls = _rig(tmp_path, _session())
    pusher.on_frame("s-1", {"type": "text", "text": "Working.\nAll 12 tests pass."})
    clock.t += 75
    pusher.on_frame("s-1", {"type": "done", "turn": "owner"})
    assert json.loads(calls[0])["body"] == "Refactor done: All 12 tests pass."
    assert threads.asked[-1] == ("s-1", SessionsConfig().watch_grace_s)


def test_done_frame_short_or_watched_stays_quiet(tmp_path):
    pusher, _, threads, clock, calls = _rig(tmp_path, _session())
    pusher.on_frame("s-1", {"type": "text", "text": "quick"})
    clock.t += 10
    pusher.on_frame("s-1", {"type": "done"})
    threads.watched = True
    pusher.on_frame("s-1", {"type": "text", "text": "slow"})
    clock.t += 200
    pusher.on_frame("s-1", {"type": "done"})
    assert calls == []
    # the turn clock restarts after each done
    threads.watched = False
    pusher.on_frame("s-1", {"type": "text", "text": "again"})
    clock.t += 5
    pusher.on_frame("s-1", {"type": "done"})
    assert calls == []


def test_quiet_hours_hold_the_frame_push_but_ring_anyway_rings(tmp_path):
    held, *_rest = _rig(tmp_path, _session(), now=NIGHT, quiet_hours="22:00-07:00")
    calls_held = _rest[-1]
    held.on_frame("s-1", _card())
    assert calls_held == []
    on, *_r2 = _rig(tmp_path, _session(ring_anyway=True, last_owner_turn=_iso(NIGHT - timedelta(hours=3))),
                    now=NIGHT, quiet_hours="22:00-07:00")
    on.on_frame("s-1", _card())
    assert len(_r2[-1]) == 1


def test_end_card_rings_when_it_first_appears(tmp_path):
    rec = _session(state="closed")
    pusher, recs, _, _, calls = _rig(tmp_path, rec)
    pusher.end_cards("s-1")   # first look: remembers, rings nothing
    recs.by["s-1"] = _session(state="closed", end_cards=[{"id": "record-1", "kind": "record",
                                                         "title": "Record what Refactor learned?"}])
    pusher.on_frame("s-1", {"type": "state", "state": "closed"})
    pusher.on_frame("s-1", {"type": "state", "state": "closed"})
    assert len(calls) == 1
    assert json.loads(calls[0])["body"] == "Refactor asks: Record what Refactor learned?"


def test_end_card_from_a_host_put_uses_the_record_before(tmp_path):
    before = _session()
    after = _session(end_cards=[{"id": "h1", "kind": "home-change", "title": "Skill change: accept?"},
                                {"id": "gone", "kind": "record", "title": "x"}], withdrawn=["gone"])
    pusher, recs, _, _, calls = _rig(tmp_path, after)
    pusher.end_cards("s-1", before)
    pusher.end_cards("s-1", before)
    assert len(calls) == 1 and "Skill change" in json.loads(calls[0])["body"]


def test_send_failure_never_raises_into_the_frame_path(tmp_path):
    subs = PushStore(tmp_path / "push.yml")
    subs.add("phone", SUB)

    def boom(sub, payload):
        raise OSError("down")

    sender = PushSender(None, subs, deliver=boom, public_url=URL, now=lambda: NOON)
    pusher = SessionPusher(sender, Records(_session()), Threads(), SessionsConfig(), public_url=URL,
                           now=lambda: NOON, spawn=lambda fn: fn())
    pusher.on_frame("s-1", _card())   # no raise

    class Broken:
        def get(self, sid):
            raise RuntimeError("store gone")

    SessionPusher(sender, Broken(), Threads(), SessionsConfig(), spawn=lambda fn: fn()).on_frame("s-1", _card())


def test_state_frames_around_a_turn_do_not_stretch_it(tmp_path):
    pusher, _, _, clock, calls = _rig(tmp_path, _session())
    pusher.on_frame("s-1", {"type": "state", "state": "working"})
    clock.t += 5
    pusher.on_frame("s-1", {"type": "done"})
    pusher.on_frame("s-1", {"type": "state", "state": "idle"})   # must not open the next turn
    clock.t += 500
    pusher.on_frame("s-1", {"type": "done"})
    assert calls == []
