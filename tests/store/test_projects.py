from pathlib import Path

import pytest
import yaml

from dragonos.store.projects import Project, bootstrap, discover
from dragonos.store.store import Store


def _touch(path: Path, text: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_discover_finds_projects_and_skips_archive_and_wt(tree):
    slugs = sorted(p.slug for p in discover([tree]))
    assert slugs == ["diary", "garden-ops", "juniper"]


def test_pickup_and_private(tree):
    by = {p.slug: p for p in discover([tree])}
    assert by["juniper"].pickup.endswith("docs/status.md")
    assert by["diary"].private is True and by["garden-ops"].private is False


def test_bootstrap_never_overwrites(tree, store_root):
    s = Store(store_root)
    first = bootstrap(s, [tree]); assert len(first) == 3
    p = s.get_project("garden-ops"); p.goal = "edited by owner"; s.save_project(p)
    assert bootstrap(s, [tree]) == [] and s.get_project("garden-ops").goal == "edited by owner"


def _mk(root: Path, rel: str, git: bool = True) -> Path:
    d = root / rel
    d.mkdir(parents=True)
    if git:
        (d / ".git").mkdir()
    return d


def test_slug_dedup(tmp_path):
    _mk(tmp_path, "a/App")
    _mk(tmp_path, "b/app")
    _mk(tmp_path, "c/My App!")
    slugs = [p.slug for p in discover([tmp_path])]
    assert slugs == ["app", "app-2", "my-app"]


def test_pickup_order_and_handoff(tmp_path):
    both = _mk(tmp_path, "both", git=False)
    _touch(both / "STATUS.md"); _touch(both / "docs/status.md")
    ho = _mk(tmp_path, "ho", git=False)
    _touch(ho / "HANDOFF-2026-10-01.md")
    by = {p.slug: p for p in discover([tmp_path])}
    assert by["both"].pickup.endswith("/both/docs/status.md")
    assert by["ho"].pickup.endswith("/ho/HANDOFF-2026-10-01.md")


def test_max_depth(tmp_path):
    _mk(tmp_path, "a/b/c/deep")
    assert discover([tmp_path], max_depth=3) == []
    assert [p.slug for p in discover([tmp_path], max_depth=4)] == ["deep"]


def test_no_descent_into_project(tmp_path):
    outer = _mk(tmp_path, "outer")
    _mk(outer, "sub/inner")
    assert [p.slug for p in discover([tmp_path])] == ["outer"]


def test_list_projects_sorted_and_get_missing(store_root):
    s = Store(store_root)
    for slug in ("zeta", "alpha", "mid"):
        s.save_project(Project(slug=slug, path="/x", name=slug))
    assert [p.slug for p in s.list_projects()] == ["alpha", "mid", "zeta"]
    with pytest.raises(KeyError):
        s.get_project("nope")
    with pytest.raises(KeyError):
        s.get_project("../evil")


def test_bad_sidecar_recorded(store_root):
    s = Store(store_root)
    s.save_project(Project(slug="good", path="/x", name="good"))
    bad = store_root / "projects/bad/project.yml"
    bad.parent.mkdir()
    bad.write_text("a: [unclosed", encoding="utf-8")
    assert [p.slug for p in s.list_projects()] == ["good"]
    assert [path for path, _ in s.errors] == [bad]
    s.errors = []
    with pytest.raises(KeyError):
        s.get_project("bad")
    assert [path for path, _ in s.errors] == [bad]
    bad.write_text("- just\n- a list\n", encoding="utf-8")
    with pytest.raises(KeyError):
        s.get_project("bad")


def test_save_project_round_trip(store_root):
    s = Store(store_root)
    p = Project(slug="cafe", path="/x/café", name="Café", goal="中文 goal",
                tags=["a", "b"], private=True, pickup="/x/STATUS.md")
    s.save_project(p)
    assert s.get_project("cafe") == p
    raw = (store_root / "projects/cafe/project.yml").read_bytes()
    assert "中文".encode() in raw and b"\r\n" not in raw
    assert yaml.safe_load(raw)["tags"] == ["a", "b"]


def test_bootstrap_matches_by_path_and_never_shifts_slugs(tmp_path, store_root):
    s = Store(store_root)
    _mk(tmp_path, "m/App")
    assert [p.slug for p in bootstrap(s, [tmp_path])] == ["app"]
    p = s.get_project("app"); p.goal = "owner goal"; s.save_project(p)
    _mk(tmp_path, "a/app")  # sorts first, so discovery alone would now call it "app"
    created = bootstrap(s, [tmp_path])
    assert [(c.slug, c.path.endswith("/a/app")) for c in created] == [("app-2", True)]
    old = s.get_project("app")
    assert old.path.endswith("/m/App") and old.goal == "owner goal"
    assert bootstrap(s, [tmp_path]) == []
    # another spelling of the same root is the same path
    assert bootstrap(s, [tmp_path / "m" / ".."]) == []
    assert len(s.list_projects()) == 2


def test_unknown_placement_value_warns_once_per_load(tmp_path, caplog):
    store = Store(tmp_path / "store")
    store.save_project(Project(slug="odd", path="C:/r/odd", name="Odd", placement="sometimes"))
    store.save_project(Project(slug="fine", path="C:/r/fine", name="Fine", placement="auto"))
    with caplog.at_level("WARNING", logger="dragonos.store"):
        assert store.get_project("odd").placement == "sometimes"
        store.get_project("fine")
    lines = [r.getMessage() for r in caplog.records]
    assert lines == ["project odd: placement 'sometimes' is not auto or fixed; treated as fixed"]


def test_usage_ceiling_day_sidecar_round_trip(tmp_path):
    """v0.12.0 D6: a project's usage_ceiling_day is None (the host default applies) unless set; a set
    value (0 = off) round-trips; None writes no key, so an old sidecar stays as it was."""
    store = Store(tmp_path / "store")
    assert Project(slug="a", path="/r/a", name="A").usage_ceiling_day is None
    store.save_project(Project(slug="a", path="/r/a", name="A"))
    text = (store.projects_dir / "a" / "project.yml").read_text(encoding="utf-8")
    assert "usage_ceiling_day" not in text
    assert store.get_project("a").usage_ceiling_day is None
    for value in (0.05, 0.0):
        p = store.get_project("a")
        p.usage_ceiling_day = value
        store.save_project(p)
        assert store.get_project("a").usage_ceiling_day == value
    data = yaml.safe_load((store.projects_dir / "a" / "project.yml").read_text(encoding="utf-8"))
    assert data["usage_ceiling_day"] == 0.0


def test_paused_sidecar_round_trip(tmp_path, caplog):
    """v0.18.0 planner (hubs spec §11): ``paused`` is False unless set; False writes no key, so an existing
    project.yml round-trips byte for byte; True round-trips; a hand edit that is not a bool loads as False."""
    store = Store(tmp_path / "store")
    assert Project(slug="a", path="/r/a", name="A").paused is False
    store.save_project(Project(slug="a", path="/r/a", name="A", goal="g"))
    path = store.projects_dir / "a" / "project.yml"
    before = path.read_bytes()
    assert b"paused" not in before
    store.save_project(store.get_project("a"))
    assert path.read_bytes() == before
    p = store.get_project("a")
    p.paused = True
    store.save_project(p)
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["paused"] is True
    assert store.get_project("a").paused is True
    p.paused = False
    store.save_project(p)
    assert path.read_bytes() == before
    path.write_text(before.decode("utf-8") + "paused: sometimes\n", encoding="utf-8")
    with caplog.at_level("WARNING", logger="dragonos.store"):
        assert store.get_project("a").paused is False
    assert any("paused 'sometimes'" in r.getMessage() for r in caplog.records)
