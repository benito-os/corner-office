from pathlib import Path

import yaml

from dragonos.store.projects import Project, host_dir, rebase
from dragonos.store.store import Store


def test_host_dir_legacy_and_per_host():
    legacy = Project(slug="a", path="C:/x/a", name="A")
    assert host_dir(legacy, "vps") == Path("C:/x/a")
    assert host_dir(legacy, "laptop") == Path("C:/x/a")
    split = Project(slug="a", path="C:/x/a", name="A", paths={"laptop": "C:/x/a"})
    assert host_dir(split, "vps") is None
    assert host_dir(split, "laptop") == Path("C:/x/a")


def test_rebase_relative_and_absolute(tmp_path):
    vps = tmp_path / "repos" / "garden-ops"
    p = Project(slug="garden-ops", path="C:/x/garden-ops", name="garden-ops",
                paths={"laptop": "C:/x/garden-ops", "vps": vps.as_posix()})
    assert rebase(p, None, "vps") is None
    assert rebase(p, "decision-queue.md", "vps") == vps / "decision-queue.md"
    assert rebase(p, "C:/x/garden-ops/docs/status.md", "vps") == vps / "docs" / "status.md"
    # Windows paths compare case-insensitively, either slash
    assert rebase(p, "c:\\X\\Garden-Ops\\docs\\status.md", "vps") == vps / "docs" / "status.md"
    # a path under the box's own directory goes back to the laptop's
    assert rebase(p, (vps / "decision-queue.md").as_posix(), "laptop") == \
        Path("C:/x/garden-ops") / "decision-queue.md"
    # absolute and outside every root: as is
    assert rebase(p, "/etc/other.md", "vps") == Path("/etc/other.md")
    assert rebase(p, "C:/x/garden-ops-2/a.md", "vps") == Path("C:/x/garden-ops-2/a.md")
    # POSIX-style root
    q = Project(slug="q", path="/home/me/q", name="q", paths={"vps": vps.as_posix()})
    assert rebase(q, "/home/me/q/NEXT.md", "vps") == vps / "NEXT.md"
    # no directory on this host
    assert rebase(q, "NEXT.md", "laptop") is None
    assert rebase(q, "/home/me/q/NEXT.md", "laptop") is None


def test_paths_round_trip_in_project_yml(tmp_path):
    s = Store(tmp_path / "store")
    s.save_project(Project(slug="p", path="C:/x/p", name="P",
                           paths={"laptop": "C:/x/p", "vps": "/home/dragonos/repos/p"}))
    data = yaml.safe_load((tmp_path / "store" / "projects" / "p" / "project.yml")
                          .read_text(encoding="utf-8"))
    assert data["paths"] == {"laptop": "C:/x/p", "vps": "/home/dragonos/repos/p"}
    assert s.get_project("p").paths == {"laptop": "C:/x/p", "vps": "/home/dragonos/repos/p"}
    s.save_project(Project(slug="old", path="C:/x/old", name="Old"))
    assert s.get_project("old").paths == {}
    s.close()
