import json
import logging
import os
import time

import dragonos.lanehost.mirror as mirror_mod
from dragonos.lanehost.client import BoxClient
from dragonos.lanehost.mirror import MIRROR_FILE, SNAPSHOT_S, Mirror

from .fake_box import TOKEN


def _mirror(box, **kw) -> Mirror:
    box.add_item("A")
    return Mirror(BoxClient(box.url, TOKEN, timeout=5), **kw)


def _lane(state: str) -> dict:
    return {"item_id": "A", "host": "laptop", "cwd": "", "state": state}


def _seen(box) -> list[tuple]:
    return [e for e in box.events() if e[0] in ("PUT", "entry")]


def test_mirror_retries_in_order_until_box_back(fake_box):
    mirror = _mirror(fake_box)
    fake_box.down = True
    e1, e2 = {"kind": "text", "text": "one"}, {"kind": "text", "text": "two"}
    mirror.put("A", _lane("running"))
    mirror.append("A", e1)
    mirror.append("A", e2)
    mirror.put("A", _lane("idle"))   # A' takes A's unsent place
    assert mirror.pending() == 3
    assert mirror.flush() is False
    assert mirror.flush() is False
    assert mirror.pending() == 3 and _seen(fake_box) == []
    fake_box.down = False
    assert mirror.flush() is True
    assert mirror.pending() == 0
    assert _seen(fake_box) == [("PUT", "A", _lane("idle")), ("entry", "A", e1), ("entry", "A", e2)]
    assert mirror.flush() is True
    assert len(_seen(fake_box)) == 3   # none twice


def test_put_after_sent_one_is_queued_again(fake_box):
    mirror = _mirror(fake_box)
    mirror.put("A", _lane("running"))
    assert mirror.flush() is True
    mirror.put("A", _lane("idle"))
    assert mirror.flush() is True
    assert [e[2]["state"] for e in fake_box.events("PUT")] == ["running", "idle"]


def test_lease_refused_op_is_kept_until_the_lease_holds(fake_box):
    """Harden H3 fix r1: a 403 ``lease`` (the Dragon host does not hold the poll lease yet: a serve or host restart)
    keeps the queue in order; it goes once serve takes it. Any other 4xx is still dropped."""
    mirror = _mirror(fake_box)
    e1 = {"kind": "text", "text": "one"}
    fake_box.fail("PUT", "/api/lanes/A", 403, times=2, body={"error": "lease"})
    mirror.put("A", _lane("parked"))
    mirror.append("A", e1)
    assert mirror.flush() is False and mirror.flush() is False
    assert mirror.pending() == 2 and _seen(fake_box) == []
    assert mirror.flush() is True
    assert _seen(fake_box) == [("PUT", "A", _lane("parked")), ("entry", "A", e1)]
    fake_box.fail("PUT", "/api/lanes/A", 403, body={"error": "forbidden"})
    mirror.put("A", _lane("idle"))
    assert mirror.flush() is True and mirror.pending() == 0 and len(fake_box.events("PUT")) == 1


def test_refused_op_is_dropped(fake_box, caplog):
    mirror = _mirror(fake_box)
    fake_box.fail("PUT", "/api/lanes/A", 409)
    mirror.put("A", _lane("running"))
    mirror.append("A", {"kind": "text", "text": "after"})
    with caplog.at_level(logging.WARNING, logger="dragonos"):
        assert mirror.flush() is True
    assert _seen(fake_box) == [("entry", "A", {"kind": "text", "text": "after"})]
    assert "409" in caplog.text


def test_refused_session_put_is_noted_for_a_tracked_error(fake_box):
    """R-S2: a session record PUT refused 409 with a tracked error (serve's "a home-change card is open") is dropped
    as any 4xx, and its sid is noted for the session host's next push (``take_refused`` clears it); an untracked
    error, or another status, is not noted."""
    mirror = _mirror(fake_box)
    mirror.tracked_refusals.add("a home-change card is open")
    fake_box.fail("PUT", "/api/sessions/S-1", 409, body={"error": "a home-change card is open"})
    fake_box.fail("PUT", "/api/sessions/S-2", 409, body={"error": "session closed; reopen it first"})
    fake_box.fail("PUT", "/api/sessions/S-3", 400, body={"error": "a home-change card is open"})
    for sid in ("S-1", "S-2", "S-3"):
        mirror.session_put(sid, {"sid": sid, "state": "idle"})
    assert mirror.flush() is True and mirror.pending() == 0
    assert mirror.take_refused("a home-change card is open") == ["S-1"]
    assert mirror.take_refused("a home-change card is open") == []
    mirror.session_put("S-1", {"sid": "S-1", "state": "idle"})   # the retry goes
    assert mirror.flush() is True and fake_box.session_puts[-1][0] == "S-1"


def test_cap_drops_oldest_transcript_entry(fake_box, caplog):
    mirror = _mirror(fake_box, max_ops=3)
    fake_box.down = True
    mirror.put("A", _lane("running"))
    for n in range(3):
        with caplog.at_level(logging.WARNING, logger="dragonos"):
            mirror.append("A", {"kind": "text", "text": str(n)})
    assert mirror.pending() == 3
    assert "dropped" in caplog.text
    fake_box.down = False
    assert mirror.flush() is True
    assert [e[2].get("text") or e[2]["state"] for e in _seen(fake_box)] == ["running", "1", "2"]


def test_appends_batch_per_item(fake_box):
    mirror = _mirror(fake_box)
    fake_box.add_item("B")
    for n in range(5):
        mirror.append("A", {"kind": "text", "text": f"a{n}"})
    mirror.append("B", {"kind": "text", "text": "b0"})
    assert mirror.flush() is True
    posts = [r for r in fake_box.requests if r["method"] == "POST"]
    assert [r["path"] for r in posts] == ["/api/lanes/A/transcript", "/api/lanes/B/transcript"]
    assert [e[2]["text"] for e in _seen(fake_box)] == ["a0", "a1", "a2", "a3", "a4", "b0"]


def test_oversized_entry_becomes_a_note(fake_box):
    mirror = _mirror(fake_box)
    mirror.append("A", {"kind": "text", "text": "x" * (70 * 1024)})
    assert mirror.flush() is True
    (entry,) = [e[2] for e in _seen(fake_box)]
    assert entry["kind"] == "note" and "too big" in entry["text"]


def test_thread_flushes_after_box_back(fake_box):
    mirror = _mirror(fake_box, retry_s=0.05)
    fake_box.down = True
    mirror.start()
    try:
        mirror.put("A", _lane("running"))
        fake_box.down = False
        deadline = time.monotonic() + 5
        while mirror.pending() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert mirror.pending() == 0
    finally:
        mirror.close(timeout=1)
    assert len(fake_box.events("PUT")) == 1


# -- persistence (item 22, R11) ----------------------------------------------


def _lines(path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_queue_snapshot_survives_a_kill(fake_box, tmp_path):
    path = tmp_path / MIRROR_FILE
    mirror = _mirror(fake_box, path=path)
    fake_box.down = True
    entries = [{"kind": "text", "text": str(n)} for n in range(3)]
    mirror.put("A", _lane("running"))
    for e in entries:
        mirror.append("A", e)
    assert mirror.flush() is False
    mirror.snapshot()
    assert [line["kind"] for line in _lines(path)] == ["put", "append", "append", "append"]
    # The process dies here; a new one replays the file before any new op.
    fake_box.down = False
    again = Mirror(BoxClient(fake_box.url, TOKEN, timeout=5), path=path)
    assert again.pending() == 4
    again.append("A", {"kind": "text", "text": "new"})
    assert again.flush() is True
    assert _seen(fake_box) == [("PUT", "A", _lane("running"))] \
        + [("entry", "A", e) for e in entries] + [("entry", "A", {"kind": "text", "text": "new"})]


def test_replayed_put_coalesces_with_a_later_put(fake_box, tmp_path):
    path = tmp_path / MIRROR_FILE
    first = _mirror(fake_box, path=path)
    first.put("A", _lane("running"))
    first.snapshot()
    again = Mirror(BoxClient(fake_box.url, TOKEN, timeout=5), path=path)
    again.put("A", _lane("idle"))
    assert again.pending() == 1
    assert again.flush() is True
    assert _seen(fake_box) == [("PUT", "A", _lane("idle"))]


def test_snapshot_written_by_flusher_at_most_every_2s(fake_box, tmp_path, monkeypatch):
    writes: list = []
    real = mirror_mod.replace_with_retry

    def counting(src, dst):
        writes.append(dst)
        real(src, dst)

    monkeypatch.setattr(mirror_mod, "replace_with_retry", counting)
    now = [0.0]
    mirror = _mirror(fake_box, path=tmp_path / MIRROR_FILE, clock=lambda: now[0])
    fake_box.down = True
    for t in (0.0, 0.5, 1.0):
        now[0] = t
        mirror.append("A", {"kind": "text", "text": str(t)})
        mirror._maybe_snapshot()          # what the flusher thread does each turn
    assert len(writes) == 1
    now[0] = 1.9
    mirror._maybe_snapshot()
    assert len(writes) == 1
    now[0] = SNAPSHOT_S
    mirror._maybe_snapshot()
    assert len(writes) == 2
    assert len(_lines(tmp_path / MIRROR_FILE)) == 3
    mirror._maybe_snapshot()             # nothing changed: no write
    assert len(writes) == 2


def test_failed_flush_writes_snapshot(fake_box, tmp_path):
    path = tmp_path / MIRROR_FILE
    mirror = _mirror(fake_box, path=path)
    fake_box.down = True
    mirror.put("A", _lane("running"))
    assert mirror.flush() is False
    assert len(_lines(path)) == 1


def test_empty_queue_removes_the_file(fake_box, tmp_path):
    path = tmp_path / MIRROR_FILE
    mirror = _mirror(fake_box, path=path)
    fake_box.down = True
    mirror.put("A", _lane("running"))
    mirror.snapshot()
    assert path.exists()
    fake_box.down = False
    assert mirror.flush() is True
    assert not path.exists()


def test_failing_unlink_of_empty_queue_is_throttled_with_one_warning(fake_box, tmp_path, caplog):
    """Final review 6-1: an emptied queue whose file cannot be unlinked (here the path is a
    folder) retries every SNAPSHOT_S, not every 0.05 s, and warns once until a write succeeds."""
    path = tmp_path / MIRROR_FILE
    now = [0.0]
    mirror = _mirror(fake_box, path=path, clock=lambda: now[0])
    path.mkdir()
    (path / "keep").write_text("x")                  # unlink of a non-empty folder fails
    mirror.put("A", _lane("running"))
    with caplog.at_level(logging.DEBUG, logger="dragonos"):
        assert mirror.flush() is True                # empty queue: the unlink fails at once
        assert mirror._snapshot_wait() == SNAPSHOT_S
        now[0] = 1.0
        assert mirror._snapshot_wait() == SNAPSHOT_S - 1.0
        now[0] = SNAPSHOT_S
        assert mirror._snapshot_wait() == 0.0
        mirror._maybe_snapshot()                     # the retry fails again: debug only
        assert mirror._snapshot_wait() == SNAPSHOT_S
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING
                and "snapshot" in r.getMessage()]
    assert len(warnings) == 1
    (path / "keep").unlink()
    path.rmdir()
    path.write_text("stale\n")
    now[0] = 2 * SNAPSHOT_S
    mirror._maybe_snapshot()                         # the retry succeeds: the file goes
    assert not path.exists() and mirror._snapshot_wait() is None


def test_torn_last_line_is_skipped(fake_box, tmp_path, caplog):
    path = tmp_path / MIRROR_FILE
    good = [{"kind": "put", "item_id": "A", "data": _lane("running")},
            {"kind": "append", "item_id": "A", "data": {"kind": "text", "text": "one"}}]
    text = "".join(json.dumps(g) + "\n" for g in good) + '{"kind": "append", "item_id": "A", "da'
    path.write_text(text, encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="dragonos"):
        mirror = _mirror(fake_box, path=path)
    assert mirror.pending() == 2
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1
    assert path.read_text(encoding="utf-8") == text      # kept until the next snapshot
    mirror.snapshot()
    assert _lines(path) == good


def test_unreadable_file_is_set_aside(fake_box, tmp_path, caplog):
    path = tmp_path / MIRROR_FILE
    bad = tmp_path / (MIRROR_FILE + ".bad")
    bad.write_bytes(b"older junk")
    junk = b"\xff\xfe\x00\x81binary\x00junk\x9c"
    path.write_bytes(junk)
    with caplog.at_level(logging.WARNING, logger="dragonos"):
        mirror = _mirror(fake_box, path=path)
    assert mirror.pending() == 0
    assert not path.exists()
    assert bad.read_bytes() == junk
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1


def test_close_with_ops_left_writes_snapshot(fake_box, tmp_path):
    path = tmp_path / MIRROR_FILE
    mirror = _mirror(fake_box, path=path)
    fake_box.down = True
    mirror.put("A", _lane("running"))
    mirror.append("A", {"kind": "text", "text": "one"})
    assert mirror.close(timeout=0.1) is False
    assert [line["kind"] for line in _lines(path)] == ["put", "append"]


def test_no_path_keeps_memory_only(fake_box, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    touched: list = []
    monkeypatch.setattr(mirror_mod, "replace_with_retry", lambda *a: touched.append(a))
    mirror = _mirror(fake_box)
    fake_box.down = True
    mirror.put("A", _lane("running"))
    assert mirror.flush() is False
    mirror.snapshot()
    mirror.close(timeout=0.1)
    assert touched == [] and os.listdir(tmp_path) == []


def test_flusher_snapshots_new_ops_while_box_away_without_retrying_early(fake_box, tmp_path):
    """The real flusher thread: an op queued while the box is away reaches the file within
    about SNAPSHOT_S, and the box is not tried again before retry_s."""
    path = tmp_path / MIRROR_FILE
    mirror = _mirror(fake_box, path=path, retry_s=30.0)
    fake_box.down = True

    def lines_within(n, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if path.exists() and len(path.read_text(encoding="utf-8").splitlines()) == n:
                return True
            time.sleep(0.02)
        return False

    def box_attempts():
        return len([r for r in fake_box.requests if r["path"].startswith("/api/lanes/")])

    mirror.start()
    try:
        mirror.put("A", _lane("running"))
        assert lines_within(1, 5)          # the failed flush wrote its snapshot
        assert box_attempts() == 1
        mirror.append("A", {"kind": "text", "text": "later"})
        assert lines_within(2, SNAPSHOT_S + 1.5)
        assert [line["kind"] for line in _lines(path)] == ["put", "append"]
        assert box_attempts() == 1         # no retry before retry_s
    finally:
        mirror._stop.set()
        mirror._kick.set()
        mirror._thread.join(timeout=2)


# -- D9 (v0.12.0): the box answers last_seq, the mirror trims its queue ---------------------

def _seqd(n: int, run: str = "runA") -> dict:
    return {"kind": "text", "text": f"{run}-{n}", "run": run, "seq": n}


def test_mirror_trims_queue_on_reply(fake_box, caplog):
    """The box already holds run A up to seq 5: once a POST answers last_seq, the queued entries
    of that item and run at or below it go without being sent; the others stay."""
    mirror = _mirror(fake_box)
    fake_box.transcripts["A"] = [_seqd(n) for n in range(1, 6)]
    for n in (4,):
        mirror.append("A", _seqd(n))
    mirror.put("A", _lane("running"))          # splits the appends into two POSTs
    for e in (_seqd(5), _seqd(6), _seqd(1, run="runB"), {"kind": "note", "text": "x"}):
        mirror.append("A", e)
    with caplog.at_level(logging.INFO, logger="dragonos.lanehost"):
        assert mirror.flush() is True
    assert "mirror: A: trimmed 1 entries at or below seq 5" in caplog.text
    posts = [r for r in fake_box.requests if r["method"] == "POST"]
    assert len(posts) == 2                     # [A4] then [A6, B1, note]: A5 never sent
    assert [(e.get("run"), e.get("seq")) for e in fake_box.transcripts["A"]] == \
        [("runA", n) for n in range(1, 7)] + [("runB", 1), (None, None)]


def test_replay_after_restart_no_duplicates(fake_box, tmp_path, caplog):
    """Review Focus 3: the lane host died after the box took entries but before the snapshot
    dropped them. The new Mirror replays mirror.jsonl; the box keeps each (run, seq) once and
    the mirror trims what the reply shows the box has."""
    path = tmp_path / MIRROR_FILE
    first = _mirror(fake_box, path=path)
    fake_box.down = True
    first.append("A", _seqd(1))
    first.put("A", _lane("running"))
    for n in (2, 3):
        first.append("A", _seqd(n))
    assert first.flush() is False
    first.snapshot()                            # A1, put, A2, A3 on disk
    fake_box.down = False
    fake_box.transcripts["A"] = [_seqd(n) for n in (1, 2, 3)]   # the box took them, then the kill
    again = Mirror(BoxClient(fake_box.url, TOKEN, timeout=5), path=path)
    assert again.pending() == 4
    again.append("A", _seqd(4))
    with caplog.at_level(logging.INFO, logger="dragonos.lanehost"):
        assert again.flush() is True
    assert "mirror: A: trimmed 2 entries at or below seq 3" in caplog.text
    keys = [(e["run"], e["seq"]) for e in fake_box.transcripts["A"]]
    assert keys == [("runA", n) for n in (1, 2, 3, 4)]
    assert len(set(keys)) == len(keys)
    assert not path.exists()
