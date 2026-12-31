"""Plan 5c polish: single CSS declarations the shells depend on (line breaks, command wrapping)."""
from __future__ import annotations

import re
from pathlib import Path

from .test_tv_contrast import _strip_comments

WEB = Path(__file__).parents[2] / "dragonos" / "desk" / "web"


def _rule(css_name: str, selector: str) -> dict[str, str]:
    """Declarations of the first rule whose selector is exactly `selector` (comments stripped)."""
    css = _strip_comments((WEB / css_name).read_text(encoding="utf-8"))
    for sel, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css):
        if sel.strip() == selector:
            return {k.strip(): v.strip() for k, v in re.findall(r"([\w-]+)\s*:\s*([^;]+);?", body)}
    raise AssertionError(f"no {selector} rule in {css_name}")


def test_tv_face_body_keeps_line_breaks():
    # The face body is "<why>\nApprove: <proposed>"; normal white-space collapses it into one line.
    assert _rule("tv.css", "#body").get("white-space") == "pre-line"


def test_exact_command_never_wraps_at_hyphens():
    # A laptop permission's exact command split at "--" so flags broke across lines on the phone.
    d = _rule("card.css", "pre.exact")
    assert (d.get("overflow-wrap"), d.get("word-break"), d.get("hyphens")) == ("anywhere", "break-all", "none")


def test_tv_details_body_still_pre_wrap():
    assert _rule("tv.css", "#body.details").get("white-space") == "pre-wrap"


# 0.13.0.post1: the desk list rows and header (v0.12.2's shared row renderer shipped an unsized lock SVG to the desk,
# 300 x 150, whose auto column starved the question to one letter a line; the header status ran under Tick now).
def test_row_lock_sized_on_every_surface():
    d = _rule("card.css", ".row .lock")   # unscoped: the desk, the phone and the TV page's embed all get it
    assert (d.get("width"), d.get("height")) == ("16px", "16px")
    assert d.get("grid-column") == "3" and d.get("align-self") == "center"


def test_desk_row_question_column_can_shrink_and_grow():
    d = _rule("desk.css", "[data-mode=desk]:not([data-embed]) .row")
    assert d.get("grid-template-columns") == "13px minmax(0, 1fr) auto"


def test_phone_lock_rules_unchanged():
    assert _rule("desk.css", "[data-mode=phone] .row:not(.needs) .lock").get("display") == "none"
    d = _rule("desk.css", "[data-mode=phone] .row.needs .lock")
    assert (d.get("grid-column"), d.get("width"), d.get("height")) == ("2", "16px", "16px")


def test_header_status_shrinks_inside_its_box():
    d = _rule("desk.css", ".status")
    assert (d.get("min-width"), d.get("overflow"), d.get("white-space")) == ("0", "hidden", "nowrap")
    part = _rule("desk.css", ".status > *")
    assert (part.get("min-width"), part.get("overflow"), part.get("text-overflow")) == ("0", "hidden", "ellipsis")
    assert _rule("desk.css", ".status > .need-count").get("flex") == "none"


def test_desk_filter_keeps_room_beside_the_status():
    d = _rule("desk.css", "[data-mode=desk]:not([data-embed]) .filter")
    assert d.get("min-width") == "160px"


def test_phone_header_fits_the_viewport():
    top = _rule("desk.css", "[data-mode=phone] .top")
    assert (top.get("max-width"), top.get("overflow-x")) == ("100%", "clip")
    bar = _rule("desk.css", "[data-mode=phone] .top-bar")
    assert (bar.get("min-width"), bar.get("max-width")) == ("0", "100%")
    status = _rule("desk.css", "[data-mode=phone] .phone-status")
    assert (status.get("min-width"), status.get("overflow"), status.get("text-overflow")) == ("0", "hidden", "ellipsis")
    nav = _rule("desk.css", "[data-mode=phone] .filter")
    assert (nav.get("overflow-x"), nav.get("box-sizing"), nav.get("min-width"), nav.get("max-width")) == (
        "auto", "border-box", "0", "100%")
