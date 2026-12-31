import json
import logging
from pathlib import Path

import pytest
import yaml

from dragonos.lanes.records import Lane, LaneStore, Prompt, lane_from_dict
from dragonos.store.store import Store


def test_lane_round_trip_with_pending_prompt(store_root):
    ls = LaneStore(Store(store_root))
    p = Prompt(id="p1", kind="question", created="2026-10-28T10:00:00Z",
               questions=[{"question": "Ship?", "header": "Ship", "multiSelect": False,
                           "options": [{"label": "Yes (Recommended)", "description": "go"}, {"label": "No", "description": "wait"}]}])
    ls.save(Lane(item_id="OPS-1@abc", host="laptop", cwd="/p", session_id="s1", state="idle", pending=p))
    back = ls.get("OPS-1@abc")
    assert back.pending.questions[0]["options"][0]["label"] == "Yes (Recommended)" and back.state == "idle"
    assert ls.get("nope") is None


def test_transcript_append_and_tail(store_root):
    ls = LaneStore(Store(store_root))
    for n in range(5):
        ls.append("X-1", {"kind": "text", "role": "assistant", "text": str(n)})
    assert [e["text"] for e in ls.transcript("X-1", limit=2)] == ["3", "4"]
    assert all(e["t"].endswith("Z") for e in ls.transcript("X-1"))
    assert ls.transcript("none") == []


def test_budget_counts_per_host_and_resets_by_day(store_root, monkeypatch):
    ls = LaneStore(Store(store_root))
    assert ls.count_start("laptop") == 1 and ls.count_start("laptop") == 2 and ls.starts_today("vps") == 0
    monkeypatch.setattr("dragonos.lanes.records._local_today", lambda: "2099-01-01")
    assert ls.starts_today("laptop") == 0


def _clock_at(monkeypatch, stamp: str, hours: int = -5):
    """The process clock (cfg.timezone, dragonos.clock) reads ``stamp``: local wall time in a fixed
    UTC-5 zone (no tzdata needed on Windows)."""
    import datetime as dt

    from dragonos import clock
    tz = dt.timezone(dt.timedelta(hours=hours))
    now = [dt.datetime.fromisoformat(stamp).replace(tzinfo=tz)]
    monkeypatch.setattr(clock, "now", lambda name=None: now[0])
    return now


def test_usage_adds_per_project_and_counts_unknown(store_root, monkeypatch):
    _clock_at(monkeypatch, "2026-11-05T10:00:00")
    ls = LaneStore(Store(store_root))
    assert ls.usage_today("p") == (0.0, 0, 0)
    assert ls.add_usage("p", 0.02) == pytest.approx(0.02)
    assert ls.add_usage("p", 0.03) == pytest.approx(0.05)
    assert ls.add_usage("p", None) == pytest.approx(0.05)
    assert ls.add_usage("q", 0.0) == 0.0
    usd, results, unknown = ls.usage_today("p")
    assert (round(usd, 6), results, unknown) == (0.05, 2, 1)
    assert ls.usage_today("q") == (0.0, 1, 0)
    data = yaml.safe_load((ls.root / "usage.yml").read_text(encoding="utf-8"))
    assert data["date"] == "2026-11-05" and set(data["projects"]) == {"p", "q"}
    assert set(data["projects"]["p"]) == {"usd", "results", "unknown"}


def test_usage_day_rolls_at_local_midnight(store_root, monkeypatch):
    import datetime as dt
    now = _clock_at(monkeypatch, "2026-11-05T23:59:00")
    ls = LaneStore(Store(store_root))
    ls.add_usage("p", 0.05)
    assert ls.usage_today("p")[0] == pytest.approx(0.05)
    now[0] = now[0] + dt.timedelta(minutes=2)   # 00:01 local (05:01 UTC)
    assert ls.usage_today("p") == (0.0, 0, 0)
    assert ls.add_usage("p", 0.01) == pytest.approx(0.01)


def test_usage_file_unreadable_counts_as_zero(store_root, monkeypatch):
    _clock_at(monkeypatch, "2026-11-05T10:00:00")
    ls = LaneStore(Store(store_root))
    ls.root.mkdir(parents=True)
    (ls.root / "usage.yml").write_text(": not yaml [", encoding="utf-8")
    assert ls.usage_today("p") == (0.0, 0, 0)
    assert ls.add_usage("p", 0.01) == pytest.approx(0.01)


def test_ceiling_for_project_value_else_host_default():
    from dragonos.config import Config
    from dragonos.lanes.records import ceiling_for
    from dragonos.store.projects import Project
    cfg = Config(store=Path("s"), usage_ceiling_day=0.5)
    p = Project(slug="p", path="/r/p", name="P")
    assert ceiling_for(p, cfg) == 0.5
    p.usage_ceiling_day = 0.05
    assert ceiling_for(p, cfg) == 0.05
    p.usage_ceiling_day = 0.0   # the project turns it off under a host default
    assert ceiling_for(p, cfg) == 0.0
    assert ceiling_for(Project(slug="p", path="/r/p", name="P"), Config(store=Path("s"))) == 0.0


def test_list_skips_unreadable_lane(store_root):
    ls = LaneStore(Store(store_root))
    ls.save(Lane(item_id="A-1", host="laptop", cwd="/p", state="idle"))
    ls.save(Lane(item_id="C-1", host="laptop", cwd="/p", state="stopped"))
    ls.dir("B-1").mkdir(parents=True)
    (ls.dir("B-1") / "lane.yml").write_text(": not yaml [", encoding="utf-8")
    assert sorted(lane.item_id for lane in ls.list()) == ["A-1", "C-1"]


def test_malformed_budget_counts_as_zero(store_root):
    import datetime as dt
    ls = LaneStore(Store(store_root))
    ls.root.mkdir(parents=True, exist_ok=True)
    (ls.root / "budget-laptop.yml").write_text(
        f"date: '{dt.date.today().isoformat()}'\nstarts: many\n", encoding="utf-8")
    assert ls.starts_today("laptop") == 0
    assert ls.count_start("laptop") == 1
    assert ls.starts_today("laptop") == 1
    (ls.root / "budget-laptop.yml").write_text(": not yaml [", encoding="utf-8")
    assert ls.starts_today("laptop") == 0


def test_bad_item_id_rejected(store_root):
    with pytest.raises(ValueError):
        LaneStore(Store(store_root)).dir("../x")


def test_old_record_with_restore_branch_still_loads(store_root):
    # 0.10.0 records may carry ``restore_branch`` (5e Task 6b, superseded by per-lane worktrees):
    # the key is dropped on load and never written again.
    from dragonos.lanes.records import lane_from_dict
    lanes = LaneStore(Store(store_root))
    lanes.save(Lane(item_id="X-1", host="laptop", cwd="/p", session_id="s"))
    path = lanes.dir("X-1") / "lane.yml"
    path.write_text(path.read_text(encoding="utf-8") + "restore_branch: style-rollout\n",
                    encoding="utf-8")
    lane = lanes.get("X-1")
    assert (lane.item_id, lane.cwd, lane.session_id) == ("X-1", "/p", "s")
    assert not hasattr(lane, "restore_branch")
    lanes.save(lane)
    assert "restore_branch" not in path.read_text(encoding="utf-8")
    for junk in (5, "", ["x"], "main"):
        assert lane_from_dict({"item_id": "X-1", "host": "laptop", "cwd": "/p",
                               "restore_branch": junk}).cwd == "/p"


# -- D9 (v0.12.0): run and seq on transcript entries, idempotent append --------------------

def _seqd(n: int, run: str = "runA", **kw) -> dict:
    return {"kind": "text", "role": "assistant", "text": f"{run}-{n}", "run": run, "seq": n, **kw}


def test_lane_run_field_defaults_empty_and_round_trips(store_root):
    ls = LaneStore(Store(store_root))
    assert lane_from_dict({"item_id": "X-1", "host": "laptop", "cwd": "/p"}).run == ""
    ls.save(Lane(item_id="X-1", host="laptop", cwd="/p", run="abc123def456"))
    assert ls.get("X-1").run == "abc123def456"


def test_append_duplicate_stored_once(store_root, caplog):
    ls = LaneStore(Store(store_root))
    first = ls.append("X-1", _seqd(1))
    assert first is not None and first["seq"] == 1
    with caplog.at_level(logging.INFO, logger="dragonos.lanes"):
        assert ls.append("X-1", _seqd(1)) is None
    assert [(e["run"], e["seq"]) for e in ls.transcript("X-1")] == [("runA", 1)]
    assert ls.last_seq("X-1") == {"runA": 1}
    assert "lanes: X-1: dropped duplicate run runA seq 1" in caplog.text
    # Entries without run/seq are stored as today, every time.
    ls.append("X-1", {"kind": "note", "text": "n"})
    ls.append("X-1", {"kind": "note", "text": "n"})
    assert [e["kind"] for e in ls.transcript("X-1")] == ["text", "note", "note"]
    assert ls.last_seq("none") == {}


def test_append_gap_stored_and_logged(store_root, caplog):
    ls = LaneStore(Store(store_root))
    ls.append("X-1", _seqd(1))
    with caplog.at_level(logging.INFO, logger="dragonos.lanes"):
        assert ls.append("X-1", _seqd(4)) is not None
        assert ls.append("X-1", _seqd(3)) is None       # at or below the last: a duplicate
        assert ls.append("X-1", _seqd(2, run="runB")) is not None   # a new run's own counter
    assert "lanes: X-1: gap run runA seq 1 -> 4" in caplog.text
    assert "lanes: X-1: gap run runB seq 0 -> 2" in caplog.text
    assert [(e["run"], e["seq"]) for e in ls.transcript("X-1")] == \
        [("runA", 1), ("runA", 4), ("runB", 2)]
    assert ls.last_seq("X-1") == {"runA": 4, "runB": 2}


def test_entries_not_checked_without_a_valid_run_and_seq(store_root):
    ls = LaneStore(Store(store_root))
    for junk in ({"run": "", "seq": 1}, {"run": "r", "seq": 0}, {"run": "r", "seq": True},
                 {"run": "r", "seq": "1"}, {"run": 5, "seq": 1}, {"seq": 1}, {"run": "r"}):
        assert ls.append("X-1", {"kind": "text", **junk}) is not None
        assert ls.append("X-1", {"kind": "text", **junk}) is not None
    assert len(ls.transcript("X-1")) == 14
    assert ls.last_seq("X-1") == {}


def test_old_entries_without_seq_read(store_root):
    """A pre-0.12 transcript file reads unchanged through transcript() and undelivered()."""
    ls = LaneStore(Store(store_root))
    old = [{"kind": "note", "text": "lane started", "t": "2026-10-01T09:00:00Z"},
           {"kind": "queued", "text": "plan 4", "t": "2026-10-01T09:00:01Z"},
           {"kind": "delivery", "id": "a" * 32, "type": "send", "text": "one",
            "t": "2026-10-01T09:00:02Z"},
           {"kind": "delivery", "id": "b" * 32, "type": "send", "text": "two",
            "t": "2026-10-01T09:00:03Z"},
           {"kind": "delivered", "ref": "a" * 32, "t": "2026-10-01T09:00:04Z"},
           {"kind": "text", "role": "assistant", "text": "ok", "t": "2026-10-01T09:00:05Z"}]
    ls.dir("X-1").mkdir(parents=True)
    (ls.dir("X-1") / "transcript.jsonl").write_text(
        "".join(json.dumps(e) + "\n" for e in old), encoding="utf-8")
    assert ls.transcript("X-1") == old
    assert ls.undelivered("X-1") == [old[1], old[3]]
    assert ls.last_seq("X-1") == {}
    assert ls.append("X-1", _seqd(1)) is not None     # a new run on an old file
    assert ls.transcript("X-1")[:-1] == old
    assert ls.undelivered("X-1") == [old[1], old[3]]
    assert ls.last_seq("X-1") == {"runA": 1}


def test_stale_writer_lower_seq_dropped(store_root, caplog):
    """Review Focus 3: run A seq 1..5 stored; a second (stale) writer for the same run sends
    seq 3: dropped and logged, never raised; its entries without seq still go in."""
    store = Store(store_root)
    ls = LaneStore(store)
    for n in range(1, 6):
        ls.append("X-1", _seqd(n))
    stale = LaneStore(store)            # another writer on the same lane dir
    with caplog.at_level(logging.INFO, logger="dragonos.lanes"):
        assert stale.append("X-1", _seqd(3, text="stale")) is None
        assert stale.append("X-1", {"kind": "note", "text": "stale note"}) is not None
    assert "lanes: X-1: dropped duplicate run runA seq 3" in caplog.text
    seqs = [e.get("seq") for e in ls.transcript("X-1")]
    assert seqs == [1, 2, 3, 4, 5, None]
    assert not any(e.get("text") == "stale" for e in ls.transcript("X-1"))
    assert ls.append("X-1", _seqd(6)) is not None


def test_last_seq_catches_up_past_a_lagging_or_bad_seq_file(store_root):
    """A crash between the transcript line and seq.json leaves seq.json behind: the lines past
    its recorded size are scanned, so the entry still counts. A torn or missing file: a full scan."""
    ls = LaneStore(Store(store_root))
    for n in (1, 2):
        ls.append("X-1", _seqd(n))
    path = ls.dir("X-1") / "transcript.jsonl"
    with open(path, "a", encoding="utf-8", newline="\n") as f:   # written, seq.json not updated
        f.write(json.dumps(_seqd(3)) + "\n")
    assert ls.last_seq("X-1") == {"runA": 3}
    assert ls.append("X-1", _seqd(3)) is None
    (ls.dir("X-1") / "seq.json").write_text("{torn", encoding="utf-8")
    assert ls.last_seq("X-1") == {"runA": 3}
    assert ls.append("X-1", _seqd(2)) is None
    (ls.dir("X-1") / "seq.json").unlink()
    assert ls.append("X-1", _seqd(1)) is None
    assert ls.append("X-1", _seqd(4)) is not None
    assert [e["seq"] for e in ls.transcript("X-1")] == [1, 2, 3, 4]


def test_concurrent_stamped_appends_all_kept(store_root):
    """The stamp, the check and the line go together: threads stamping one run never make a
    later seq land first (which would drop the earlier one as a duplicate)."""
    import threading
    ls = LaneStore(Store(store_root))
    counter = [0]

    def stamp(item_id, entry):
        counter[0] += 1
        entry["run"], entry["seq"] = "runA", counter[0]

    ls.stamp = stamp
    errors = []

    def worker():
        try:
            for _ in range(40):
                assert ls.append("X-1", {"kind": "text", "text": "x"}) is not None
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert [e["seq"] for e in ls.transcript("X-1", limit=1000)] == list(range(1, 241))
    assert ls.last_seq("X-1") == {"runA": 240}
