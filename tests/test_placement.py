"""Placement (Plan 5e): capability words, the needs parser and place()."""
from __future__ import annotations

import pytest

from dragonos.placement import (CAPABILITIES, ROLE_ORDER, Placement, effective_needs, parse_needs,
                                place, role_word)
from dragonos.store.items import Item
from dragonos.store.projects import Project
from surfaces import OWNER

ALL = list(OWNER.capability_words)
ROLES = ["laptop", "vps"]


def _item(title: str = "do a thing", body: str = "", **extra) -> Item:
    return Item(id="X-1", kind="task", state="open", title=title, body=body, project="p", extra=extra)


def _project(placement: str = "auto", host: str = "laptop", paths: dict | None = None) -> Project:
    if paths is None:
        paths = {"laptop": "C:/p", "vps": "/home/dragonos/repos/p"}
    return Project(slug="p", path="C:/p", name="P", host=host, paths=paths, placement=placement)


def test_constants():
    assert OWNER.capability_words == ("browser", "owner-browser", "plotter", "desktop", "webhost")
    assert CAPABILITIES == ("browser", "desktop")   # the generic default, kept importable for one release
    assert ROLE_ORDER == ("vps", "laptop")


@pytest.mark.parametrize("text, needs", [
    ("Open the page in the editor", ["browser"]),
    ("check editor.example.com", ["browser"]),
    ("edit in the photo editor", ["browser"]),
    ("run plotter drawing export", ["plotter"]),
    ("drawing import to test", ["plotter"]),
    ("sign in to the portal", ["owner-browser"]),
    ("Sign-in again", ["owner-browser"]),
    ("log in to the console", ["owner-browser"]),
    ("open the hosting console", ["owner-browser"]),
    ("screenshot the app", ["desktop"]),
    ("record a GIF", ["desktop"]),
    ("add a line to notes", []),
    ("impact analysis", []),
    ("", []),
])
def test_parse_needs(text, needs):
    assert parse_needs(text, surface=OWNER) == needs


def test_parse_needs_union_is_sorted_and_unique():
    text = "Record a GIF of the editor, then PLOTTER drawing export; editor again; log in"
    assert parse_needs(text, surface=OWNER) == ["browser", "desktop", "owner-browser", "plotter"]


def test_effective_needs_explicit_list_wins():
    assert effective_needs(_item(needs=["plotter", "bogus"]), surface=OWNER) == ["plotter"]
    assert effective_needs(_item("Open the editor", needs=[]), surface=OWNER) == []
    assert effective_needs(_item(needs=["plotter", "browser", "plotter"]), surface=OWNER) == ["browser", "plotter"]


def test_effective_needs_parses_title_and_body():
    assert effective_needs(_item("Open the editor", "then run plotter drawing import"), surface=OWNER) == ["browser", "plotter"]
    assert effective_needs(_item("plain"), surface=OWNER) == []


def test_generic_defaults_parse_nothing():
    """v0.12.0 D10: the generic default surface has no needs rules; a stored word it does not know is dropped."""
    assert parse_needs("Open it in the editor") == []
    assert parse_needs("record a GIF, then sign in") == []
    assert effective_needs(_item(needs=["plotter", "browser"])) == ["browser"]
    assert effective_needs(_item(needs=["plotter", "browser"]), surface=OWNER) == ["browser", "plotter"]
    assert effective_needs(_item("Open the editor")) == []
    pl = place(_project(), _item("Open the editor"), {"vps": [], "laptop": ALL}, ROLES)
    assert (pl.role, pl.needs) == ("vps", [])


def test_role_word():
    assert role_word("vps") == "box"
    assert role_word("laptop") == "laptop"
    assert role_word("other") == "other"


def test_fixed_uses_project_host():
    caps = {"vps": [], "laptop": ALL}
    pl = place(_project("fixed", host="laptop"), _item("Open the editor"), caps, ROLES, surface=OWNER)
    assert pl == Placement(role="laptop", reason="laptop · fixed", needs=["browser"], pinned=False,
                           fits=True)


def test_auto_no_needs_prefers_the_box():
    pl = place(_project(), _item(), {"vps": [], "laptop": ALL}, ROLES, surface=OWNER)
    assert (pl.role, pl.reason, pl.fits, pl.pinned, pl.needs) == ("vps", "box · needs nothing", True,
                                                                  False, [])


def test_auto_needs_browser_goes_to_laptop():
    pl = place(_project(), _item("Open the editor"), {"vps": [], "laptop": ALL}, ROLES, surface=OWNER)
    assert (pl.role, pl.reason, pl.fits) == ("laptop", "laptop · needs browser", True)


def test_auto_box_with_capability_wins():
    pl = place(_project(), _item("Open the editor"), {"vps": ["browser"], "laptop": ALL}, ROLES, surface=OWNER)
    assert (pl.role, pl.reason) == ("vps", "box · needs browser")


def test_auto_no_host_fits_falls_back_to_default_host():
    project = _project(host="laptop", paths={"vps": "/home/dragonos/repos/p"})
    pl = place(project, _item("Open the editor"), {"vps": [], "laptop": ALL}, ROLES, surface=OWNER)
    assert (pl.role, pl.fits, pl.reason) == ("laptop", False, "laptop · needs browser; no host has it")
    project = _project(host="vps", paths={"vps": "/home/dragonos/repos/p"})
    pl = place(project, _item("Open the editor", "run plotter drawing export"), {"vps": [], "laptop": ALL},
               ROLES, surface=OWNER)
    assert (pl.role, pl.fits, pl.reason) == ("vps", False, "box · needs browser, plotter; no host has it")


def test_auto_role_without_path_is_skipped():
    project = _project(paths={"laptop": "C:/p"})
    pl = place(project, _item(), {"vps": [], "laptop": ALL}, ROLES, surface=OWNER)
    assert pl.role == "laptop" and pl.fits


@pytest.mark.parametrize("placement", ["auto", "fixed"])
def test_pin_beats_auto_and_fixed(placement):
    project = _project(placement, host="vps")
    pl = place(project, _item(host_pin="laptop"), {"vps": [], "laptop": ALL}, ROLES, surface=OWNER)
    assert (pl.role, pl.pinned, pl.reason, pl.fits) == ("laptop", True, "laptop · pinned", True)
    pl = place(_project(placement, host="laptop"), _item(host_pin="vps"), {"vps": [], "laptop": ALL},
               ROLES, surface=OWNER)
    assert (pl.role, pl.pinned, pl.reason) == ("vps", True, "box · pinned")


def test_pin_to_unknown_role_or_role_without_path_is_ignored():
    caps = {"vps": [], "laptop": ALL}
    pl = place(_project("fixed", host="vps"), _item(host_pin="mars"), caps, ROLES, surface=OWNER)
    assert (pl.role, pl.pinned, pl.reason) == ("vps", False, "box · fixed")
    project = _project("auto", host="vps", paths={"vps": "/home/dragonos/repos/p"})
    pl = place(project, _item(host_pin="laptop"), caps, ROLES, surface=OWNER)
    assert (pl.role, pl.pinned) == ("vps", False)


def test_unknown_caps():
    pl = place(_project(), _item(), {"vps": None, "laptop": ALL}, ROLES, surface=OWNER)
    assert pl.role == "vps" and pl.fits          # empty needs fit unknown capabilities
    pl = place(_project(), _item("run plotter drawing export"), {"vps": [], "laptop": None}, ROLES, surface=OWNER)
    assert pl.fits is False and pl.reason == "laptop · needs plotter; no host has it"
    pl = place(_project(), _item("run plotter"), {"vps": []}, ROLES, surface=OWNER)   # a role missing from caps: unknown
    assert pl.fits is False


def test_role_order_puts_unknown_roles_last_in_given_order():
    project = _project(paths={"zeta": "/z", "alpha": "/a", "laptop": "C:/p"})
    caps = {"zeta": ["plotter"], "alpha": ["plotter"], "laptop": []}
    pl = place(project, _item("run plotter"), caps, ["zeta", "alpha", "laptop"], surface=OWNER)
    assert pl.role == "zeta"
    pl = place(project, _item(), caps, ["zeta", "alpha", "laptop"], surface=OWNER)
    assert pl.role == "laptop"


def test_ordered_is_public_and_the_old_name_still_works():
    from dragonos.placement import _ordered, ordered
    assert ordered(["laptop", "vps"]) == ["vps", "laptop"]
    assert _ordered is ordered


def test_capability_phrase_owner_equals_today():
    from dragonos.placement import capability_phrase
    assert capability_phrase(OWNER) == (
        "set_needs(id, needs, note) adds capability words (browser, owner-browser, plotter, desktop, webhost) "
        "to an item's needs; it is add-only (a union, nothing is ever removed).")


def test_capability_phrase_defaults():
    from dragonos.placement import capability_phrase
    assert capability_phrase() == (
        "set_needs(id, needs, note) adds capability words (browser, desktop) "
        "to an item's needs; it is add-only (a union, nothing is ever removed).")
