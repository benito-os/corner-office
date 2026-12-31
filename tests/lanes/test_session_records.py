"""Session records (v0.13.0 G1): Session, SessionStore, the Lane mode/session fields, the store .gitignore line."""
import shutil
from dataclasses import asdict

from dragonos.lanes.records import (Lane, LaneStore, Prompt, Session, SessionStore, lane_from_dict,
                                    session_from_dict)
from dragonos.store.projection import write_gitignore
from dragonos.store.store import Store


def _sess(sid="S-1", **kw):
    return Session(sid=sid, name="Dragon", host="box", folder="/home/x", mode="ask", **kw)


def test_session_roundtrip(store_root):
    ss = SessionStore(Store(store_root))
    p = Prompt(id="p1", kind="permission", created="2026-11-07T10:00:00Z", tool="Bash", input={"command": "ls"})
    s = _sess(claude_session_id="c1", state="asks", pinned=True, pending=p, turns=3, cost_usd=0.5,
              end_cards=[{"kind": "record"}], proposals={"items": [{"title": "t"}], "notes": [], "status": []})
    ss.save(s)
    back = ss.get("S-1")
    assert back == s and back.pending.tool == "Bash"
    assert ss.get("S-9") is None
    assert (store_root / "sessions" / "S-1" / "session.yml").exists()
    assert _sess().proposals == {"items": [], "notes": [], "status": []}
    assert _sess().end_cards is not _sess().end_cards
    assert session_from_dict({**asdict(s), "future": 1}).sid == "S-1"   # unknown keys are ignored


def test_new_sid_monotonic_across_instances(store_root):
    store = Store(store_root)
    a = SessionStore(store)
    assert (a.new_sid(), a.new_sid()) == ("S-1", "S-2")
    assert SessionStore(store).new_sid() == "S-3"
    a.save(_sess("S-3"))
    shutil.rmtree(store_root / "sessions" / "S-3")   # never reused, even when the folder is gone
    assert SessionStore(store).new_sid() == "S-4"


def test_old_lane_yaml_reads_mode_ask():
    lane = lane_from_dict({"item_id": "X-1", "host": "laptop", "cwd": "/p"})
    assert (lane.mode, lane.session) == ("ask", "")
    lane = lane_from_dict({"item_id": "X-1", "host": "laptop", "cwd": "/p", "mode": "auto", "session": "S-2"})
    assert (lane.mode, lane.session) == ("auto", "S-2")


def _fill(ss, sid, n, pad=200):
    for i in range(1, n + 1):
        ss.append(sid, {"kind": "text", "text": "x" * pad, "run": "r1", "seq": i})


def test_rotation_at_size(store_root):
    ss = SessionStore(Store(store_root), rotate_mb=0.001, rotate_keep=2)   # about 1 KB
    ss.save(_sess())
    _fill(ss, "S-1", 40)
    d = store_root / "sessions" / "S-1"
    assert (d / "transcript.1.jsonl").exists() and (d / "transcript.2.jsonl").exists()
    assert not (d / "transcript.3.jsonl").exists()
    deleted = ss.pop_deleted()
    assert deleted and all(n.startswith("S-1/transcript.") for n in deleted) and ss.pop_deleted() == []
    seqs = [e["seq"] for e in ss.transcript("S-1", after=0, limit=1000)]
    assert seqs[-1] == 40 and len(seqs) < 40            # the oldest were deleted
    assert seqs == list(range(seqs[0], 41))             # in seq order, no gap across the files
    # a replayed entry is still a duplicate after rotation
    assert ss.append("S-1", {"kind": "text", "text": "again", "run": "r1", "seq": 40}) is None
    assert ss.last_seq("S-1") == {"r1": 40}


def test_transcript_after_and_before(store_root):
    ss = SessionStore(Store(store_root))
    ss.save(_sess())
    _fill(ss, "S-1", 10, pad=1)

    def seqs(**kw):
        return [e["seq"] for e in ss.transcript("S-1", **kw)]

    assert seqs(after=7) == [8, 9, 10]
    assert seqs(before=4) == [1, 2, 3]
    assert seqs(after=2, before=6) == [3, 4, 5]
    assert seqs(after=0, limit=2) == [1, 2]
    assert seqs(before=11, limit=2) == [9, 10]
    assert seqs(limit=3) == [8, 9, 10]
    assert ss.transcript("S-99") == []


def test_store_gitignore_gains_sessions_line(tmp_path):
    root = tmp_path / "s"
    root.mkdir()
    (root / ".gitignore").write_bytes(b"store.db\r\nlanes/\r\n\xff")
    write_gitignore(root)
    assert (root / ".gitignore").read_bytes() == b"store.db\r\nlanes/\r\n\xff\nsessions/\n"
    write_gitignore(root)   # idempotent
    assert (root / ".gitignore").read_bytes().count(b"sessions/") == 1
    fresh = tmp_path / "f"
    fresh.mkdir()
    write_gitignore(fresh)
    assert "sessions/" in (fresh / ".gitignore").read_text(encoding="utf-8").splitlines()


def test_session_and_lane_lists_are_separate(store_root):
    store = Store(store_root)
    ls, ss = LaneStore(store), SessionStore(store)
    ls.save(Lane(item_id="S-1", host="laptop", cwd="/p"))
    ss.save(_sess("S-1"))
    ss.save(_sess("S-2"))
    assert [x.item_id for x in ls.list()] == ["S-1"]
    assert sorted(s.sid for s in ss.list()) == ["S-1", "S-2"]
    assert (store_root / "lanes" / "S-1" / "lane.yml").exists()
    assert (store_root / "sessions" / "S-1" / "session.yml").exists()


def _two_runs(ss, pad=1):
    for run, count in (("r1", 5), ("r2", 3)):
        for i in range(1, count + 1):
            ss.append("S-1", {"kind": "text", "text": "x" * pad, "run": run, "seq": i})


def test_n_cursor_spans_runs(store_root):
    ss = SessionStore(Store(store_root))
    ss.save(_sess())
    _two_runs(ss)

    def ns(**kw):
        return [(e["run"], e["seq"]) for e in ss.transcript("S-1", **kw)]

    assert [e["n"] for e in ss.transcript("S-1")] == list(range(1, 9))
    assert ns(after=5) == [("r2", 1), ("r2", 2), ("r2", 3)]
    assert ns(before=7, limit=3) == [("r1", 4), ("r1", 5), ("r2", 1)]
    assert ns(before=4, limit=2) == [("r1", 2), ("r1", 3)]
    assert ns(after=3, before=7) == [("r1", 4), ("r1", 5), ("r2", 1)]
    # a duplicate takes no n; a new instance continues the count
    assert ss.append("S-1", {"kind": "text", "run": "r2", "seq": 3}) is None
    assert SessionStore(Store(store_root)).append("S-1", {"kind": "text", "run": "r2", "seq": 4})["n"] == 9


def test_n_survives_rotation_and_torn_n_file(store_root):
    ss = SessionStore(Store(store_root), rotate_mb=0.001, rotate_keep=2)
    ss.save(_sess())
    for run, count in (("r1", 15), ("r2", 15)):
        for i in range(1, count + 1):
            ss.append("S-1", {"kind": "text", "text": "x" * 200, "run": run, "seq": i})
    assert (store_root / "sessions" / "S-1" / "transcript.1.jsonl").exists()
    got = ss.transcript("S-1", after=0, limit=1000)
    ns = [e["n"] for e in got]
    assert ns[-1] == 30 and ns == list(range(ns[0], 31))
    assert {e["run"] for e in ss.transcript("S-1", after=15, limit=1000)} == {"r2"}
    page = ss.transcript("S-1", before=ns[-1], limit=3)
    assert [e["n"] for e in page] == [27, 28, 29]
    (store_root / "sessions" / "S-1" / "n.json").write_text("{torn", encoding="utf-8")
    nxt = SessionStore(Store(store_root), rotate_mb=0.001).append(
        "S-1", {"kind": "text", "text": "y", "run": "r2", "seq": 16})
    assert nxt["n"] == 31   # rebuilt from the lines, never reusing an n
