"""v0.13.0 Task 12 (spec G12, Exercise 9): capacity on the box session host, with a fake clock."""
from dragonos.sessionhost.capacity import GIB, Admit, Capacity, cgroup_reader, memory_figure


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def _cap(clock, max_live=3, mem=None, park_after_s=600):
    return Capacity(max_live, park_after_s, clock, (lambda: mem) if mem is not None else None)


def test_fourth_session_parks_longest_idle():
    clock = Clock()
    cap = _cap(clock)
    for sid in ("S-2", "S-1", "S-3"):   # S-2 went quiet first: the longest idle
        cap.observe(sid, "working")
        cap.observe(sid, "idle")
        clock.t += 60
    cap.observe("S-1", "working")       # at work again: not a victim
    assert cap.admit("S-4") == Admit("park_then_run", "S-2")
    cap.drop("S-2")
    assert cap.admit("S-4") == Admit("run")
    assert cap.admit("S-3") == Admit("run")   # a live session's own next message never waits


def test_three_working_fourth_waits_box_busy():
    clock = Clock()
    cap = _cap(clock)
    for sid in ("S-1", "S-2", "S-3"):
        cap.observe(sid, "starting")
        cap.observe(sid, "working")
    assert cap.admit("S-4") == Admit("wait", "box busy: 3 sessions working")
    cap.observe("S-2", "asks")          # a card is open: quiet, so it parks for the fourth
    assert cap.admit("S-4") == Admit("park_then_run", "S-2")
    cap.observe("S-2", "closed")
    assert cap.admit("S-4") == Admit("run")


def test_memory_over_80_parks_then_refuses_with_figure():
    clock = Clock()
    cap = _cap(clock, mem=(int(3.0 * GIB), int(3.5 * GIB)))   # 86 %
    cap.observe("S-1", "idle")
    cap.observe("S-2", "working")
    assert cap.admit("S-3") == Admit("park_then_run", "S-1")
    cap.drop("S-1")
    # Fix round 1 (B-37): a message waits at the memory line; only a start is refused with the figure.
    assert cap.admit("S-3") == Admit("wait", "box memory 3.0 of 3.5 GB")
    assert cap.admit_memory("S-3") == Admit("refuse", memory_figure(int(3.0 * GIB), int(3.5 * GIB)))
    # At or under 80 %: only the count rule.
    low = _cap(clock, mem=(int(2.8 * GIB), int(3.5 * GIB)))
    assert low.admit("S-9") == Admit("run")
    # No figure (not Linux, no limit): the memory rule is skipped.
    assert _cap(clock).admit_memory("S-9") == Admit("run")


def test_due_after_park_after_s():
    clock = Clock()
    cap = _cap(clock, park_after_s=600)
    cap.observe("S-1", "idle")
    clock.t += 300
    cap.observe("S-2", "asks")
    assert cap.due() == []
    clock.t += 300
    assert cap.due() == ["S-1"]
    clock.t += 300
    assert cap.due() == ["S-1", "S-2"]


def test_cgroup_reader(tmp_path):
    unit = tmp_path / "system.slice" / "x.service"
    unit.mkdir(parents=True)
    (unit / "memory.current").write_text("3221225472\n", encoding="utf-8")
    (unit / "memory.max").write_text("3758096384\n", encoding="utf-8")
    assert cgroup_reader("system.slice/x.service", root=tmp_path)() == (3221225472, 3758096384)
    own = tmp_path / "cgroup"
    own.write_text("0::/system.slice/x.service\n", encoding="utf-8")
    assert cgroup_reader(root=tmp_path, self_cgroup=own)() == (3221225472, 3758096384)
    (unit / "memory.max").write_text("max\n", encoding="utf-8")
    assert cgroup_reader("system.slice/x.service", root=tmp_path)() is None
    assert cgroup_reader("nope", root=tmp_path)() is None
    assert cgroup_reader(root=tmp_path, self_cgroup=tmp_path / "missing")() is None


def test_cgroup_reader_leaves_out_inactive_page_cache(tmp_path):
    """F-7: memory.current counts page cache (clones, installs, builds); the working set the memory line reads is
    memory.current minus memory.stat's inactive_file, floor 0. No memory.stat (or no inactive_file): current."""
    unit = tmp_path / "system.slice" / "x.service"
    unit.mkdir(parents=True)
    (unit / "memory.current").write_text(f"{3 * GIB}\n", encoding="utf-8")
    (unit / "memory.max").write_text(f"{3 * GIB + GIB // 2}\n", encoding="utf-8")
    (unit / "memory.stat").write_text(f"anon {GIB // 2}\nfile {2 * GIB}\nactive_file {GIB // 4}\n"
                                      f"inactive_file {2 * GIB}\n", encoding="utf-8")
    read = cgroup_reader("system.slice/x.service", root=tmp_path)
    assert read() == (GIB, 3 * GIB + GIB // 2)
    cap = Capacity(3, 600, lambda: 0.0, read)
    assert cap.admit_memory("S-1") == Admit("run")   # 1.0 of 3.5 GB: under the line
    (unit / "memory.stat").write_text(f"inactive_file {4 * GIB}\n", encoding="utf-8")
    assert read() == (0, 3 * GIB + GIB // 2)
    (unit / "memory.stat").write_text("anon 1\n", encoding="utf-8")
    assert read() == (3 * GIB, 3 * GIB + GIB // 2)
