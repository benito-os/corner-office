"""Plan 5c: the desk/phone design tokens and the card styles are readable in light and dark.

tokens.css holds hex-only colours: light in the plain :root, dark in :root[data-theme="dark"] and again in the
prefers-color-scheme media block (the two must agree). card.css text colours resolve through var() to tokens.
Thresholds are WCAG: 4.5:1 for text, 3:1 for the accent used as a non-text mark. Fix the colour, not the number.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from .test_tv_contrast import _strip_comments, luminance

WEB = Path(__file__).parents[2] / "dragonos" / "desk" / "web"
TOKENS_CSS = (WEB / "tokens.css").read_text(encoding="utf-8")
CARD_CSS = (WEB / "card.css").read_text(encoding="utf-8")
HEX = re.compile(r"#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})")


def _decls(body: str) -> dict[str, str]:
    return {k.strip(): v.strip() for k, v in re.findall(r"(--[\w-]+)\s*:\s*([^;]+);", body)}


def _block(css: str, header: str) -> str:
    """Body of the first top-level-or-nested block whose selector text is exactly `header`."""
    m = re.search(re.escape(header) + r"\s*\{([^{}]*)\}", css)
    assert m, f"no {header} block"
    return m.group(1)


def _blocks() -> dict[str, dict[str, str]]:
    css = _strip_comments(TOKENS_CSS)
    return {
        "light": _decls(_block(css, ":root")),
        "light-forced": _decls(_block(css, ':root[data-theme="light"]')) if ':root[data-theme="light"] {' in css
        and "--" in _block(css, ':root[data-theme="light"]') else {},
        "dark-attr": _decls(_block(css, ':root[data-theme="dark"]')),
        "dark-media": _decls(_block(css, ':root:not([data-theme="light"])')),
    }


def theme_tokens(css: str, theme: str) -> dict[str, str]:
    assert css is not None
    b = _blocks()
    if theme == "light":
        return {**b["light"], **b["light-forced"]}
    assert b["dark-attr"] == b["dark-media"], "dark blocks differ"
    return {**b["light"], **b["dark-attr"]}


def resolve(value: str, tokens: dict[str, str]) -> str:
    seen = 0
    value = value.strip()
    while True:
        m = re.fullmatch(r"var\((--[\w-]+)\)", value)
        if not m:
            break
        seen += 1
        assert seen < 10, "var() loop"
        value = tokens[m.group(1)].strip()
    assert HEX.fullmatch(value), f"not a hex colour: {value}"
    return value


def ratio(a: str, b: str) -> float:
    hi, lo = sorted((luminance(a), luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def test_helpers_resolve_chains():
    t = {"--a": "var(--b)", "--b": "#fff"}
    assert resolve("var(--a)", t) == "#fff"
    assert ratio("#000", "#fff") == pytest.approx(21.0)


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_token_text_contrast(theme):
    t = theme_tokens(TOKENS_CSS, theme)
    c = {k: resolve(v, t) for k, v in t.items() if HEX.fullmatch(v.strip())}
    for ink in ("--ink", "--ink-2", "--ink-3"):
        for ground in ("--bg", "--surface"):
            assert ratio(c[ink], c[ground]) >= 4.5, f"{theme} {ink} on {ground}: {ratio(c[ink], c[ground]):.2f}"
    assert ratio(c["--accent-ink"], c["--accent"]) >= 4.5, f"{theme} accent-ink on accent"
    assert ratio(c["--accent"], c["--surface"]) >= 3.0, f"{theme} accent on surface"
    assert ratio(c["--accent-fill-ink"], c["--accent-fill"]) >= 4.5, f"{theme} accent-fill-ink on accent-fill"


def test_dark_blocks_agree():
    b = _blocks()
    assert b["dark-attr"] and b["dark-attr"] == b["dark-media"]


def _color_of(selector: str, tokens: dict[str, str]) -> str:
    css = _strip_comments(CARD_CSS)
    found = None
    for sel, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css):
        if selector in [s.strip() for s in sel.split(",")]:
            vals = re.findall(r"(?<![-\w])color\s*:\s*([^;]+)", body)
            if vals:
                found = vals[-1]
    assert found, f"{selector} sets no color"
    return resolve(found, tokens)


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("selector", [".opt .num", ".tag-rec", ".row .meta", ".why"])
def test_card_css_text_uses_tokens(theme, selector):
    t = theme_tokens(TOKENS_CSS, theme)
    surface = resolve("var(--surface)", t)
    r = ratio(_color_of(selector, t), surface)
    assert r >= 4.5, f"{theme} {selector} on surface: {r:.2f}:1"


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("selector", [".opt.recommended .tag-rec", ".opt.recommended .num", ".opt .desc"])
def test_recommended_option_text_on_accent_soft(theme, selector):
    t = theme_tokens(TOKENS_CSS, theme)
    r = ratio(_color_of(selector, t), resolve("var(--accent-soft)", t))
    assert r >= 4.5, f"{theme} {selector} on accent-soft: {r:.2f}:1"


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("selector", [".opt.recommended .tag-rec", ".opt.recommended .num", ".opt .desc"])
def test_recommended_option_text_on_the_phone_fill(theme, selector):
    """2026-11-14: the phone's recommended / pressed fill (--rec-fill, light honey in day) keeps the card's inks."""
    t = theme_tokens(TOKENS_CSS, theme)
    r = ratio(_color_of(selector, t), resolve("var(--rec-fill)", t))
    assert r >= 4.5, f"{theme} {selector} on rec-fill: {r:.2f}:1"


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_phone_selection_edges(theme):
    """2026-11-14 day selection (WCAG 1.4.11, 3:1 for a control's edge): the quiet edge of a plain option or chip
    (--opt-line) is >= 3:1 on --surface and --bg; the hematite / honey edge that marks recommended or pressed is
    >= 3:1 on the fill it sits on; at night --opt-line stays the old control edge (--line-strong)."""
    t = theme_tokens(TOKENS_CSS, theme)
    line = resolve("var(--opt-line)", t)
    for ground in ("--surface", "--bg"):
        assert ratio(line, resolve(f"var({ground})", t)) >= 3.0, f"{theme} opt-line on {ground}"
    assert ratio(resolve("var(--accent)", t), resolve("var(--rec-fill)", t)) >= 3.0
    if theme == "dark":
        assert line == resolve("var(--line-strong)", t)
        assert resolve("var(--rec-fill)", t) == resolve("var(--accent-soft)", t)


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_placement_text_contrast(theme):
    """Plan 5e: the unpushed chip's red on its own fill and on the surface; the reason line and its no-fit
    colour on the surface."""
    t = theme_tokens(TOKENS_CSS, theme)
    red = _color_of(".place .chip.unpushed", t)
    for ground in ("--danger-soft", "--surface"):
        assert ratio(red, resolve(f"var({ground})", t)) >= 4.5, f"{theme} unpushed on {ground}"
    for sel in (".place-reason", ".place-line.nofit .place-reason", ".place .chip"):
        assert ratio(_color_of(sel, t), resolve("var(--surface)", t)) >= 4.5, f"{theme} {sel}"


def _desk_prop(selector: str, prop: str) -> str:
    """The last value of ``prop`` in desk.css rules whose selector list names ``selector`` exactly."""
    css = _strip_comments((WEB / "desk.css").read_text(encoding="utf-8"))
    found = None
    for sel, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css):
        if selector in [s.strip() for s in sel.split(",")]:
            vals = re.findall(rf"(?<![-\w]){prop}\s*:\s*([^;]+)", body)
            if vals:
                found = vals[-1]
    assert found, f"{selector} sets no {prop}"
    return found


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("selector", ["[data-mode=phone] .dock .talk", "[data-mode=phone] .dock .talk[aria-pressed=true]"])
def test_dock_talk_text_on_its_fill(theme, selector):
    """Hearth T3 fix: the phone dock's honey Talk stays readable at rest and while listening (pressed)."""
    t = theme_tokens(TOKENS_CSS, theme)
    ink = resolve(_desk_prop(selector, "color"), t)
    fill = resolve(_desk_prop(selector, "background"), t)
    assert ratio(ink, fill) >= 4.5, f"{theme} {selector}: {ratio(ink, fill):.2f}:1"


DOCK_EDGE = ("[data-mode=phone] .dock .talk", "#answer-btn", ".confirm-actions .primary", "[data-mode=phone] .primary")
EDGE = "inset 0 0 0 var(--fill-edge) var(--accent)"
# the last compound of a selector that styles one of the phone's honey actions
EDGE_SUBJECTS = (".talk", "#answer-btn", ".primary", ".bulk-answer", ".new-session", ".hold-undo", ".swipe-act")


def _cascade() -> list[tuple[str, str, str]]:
    """(sheet, one selector, body) for every rule in load order (boot.js SHEETS: tokens, card, desk); @media
    wrappers are flattened (none of them gates a box-shadow on these buttons by width)."""
    out = []
    for name in ("tokens.css", "card.css", "desk.css"):
        css = _strip_comments((WEB / name).read_text(encoding="utf-8"))
        for sel, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css):
            out.extend((name, one.strip(), body) for one in sel.split(",") if one.strip())
    return out


def test_dock_edge_on_honey():
    """v0.12.2 T8 (R15a): day only, the phone's honey actions carry a 2 px hematite inset edge, because honey alone
    is 1.5:1 against the plaster. The edge is a mark: accent on the fill >= 3.0:1. Night keeps flat honey.
    2026-11-14: the edge is a width token (--fill-edge: 2px day, 0px in both night blocks) used in desk.css. The old
    rules were `:root:not(...) [data-mode=phone] ...`: data-mode sits on <html>, the :root itself, so that
    descendant form never matched and the edge was never drawn. The check is now on the selector's shape (it must
    start at the phone's own attribute, never under :root) and on the cascade (no other phone rule sets a
    box-shadow on these buttons without the edge, so nothing later or stronger takes it away)."""
    t = theme_tokens(TOKENS_CSS, "light")
    assert ratio(resolve("var(--accent)", t), resolve("var(--accent-fill)", t)) >= 3.0
    b = _blocks()
    assert b["light"]["--fill-edge"] == "2px"
    assert b["dark-attr"]["--fill-edge"] == "0px" and b["dark-media"]["--fill-edge"] == "0px"
    rules = _cascade()
    edge = [(sheet, sel) for sheet, sel, body in rules if EDGE in body]
    for name in DOCK_EDGE:
        assert any(name in sel for _, sel in edge), name
    for sheet, sel in edge:
        assert sheet == "desk.css", f"{sheet}: {sel}"
        assert sel.startswith("[data-mode=phone] "), f"{sel}: must match <html data-mode=phone> itself"
        assert not re.search(r":root\S*\s.*\[data-mode", sel), f"{sel}: a [data-mode] under :root never matches"
    for sheet, sel, body in rules:
        if "box-shadow" not in body or EDGE in body:
            continue
        if not any(k in sel.split()[-1] for k in EDGE_SUBJECTS):
            continue
        assert sel.startswith("[data-mode=desk]") or "[data-embed" in sel, (
            f"{sheet}: {sel} sets a box-shadow on a phone honey action without the day edge")


def test_unpushed_chip_has_its_word():
    """v0.12.2 T8 (R15a): --danger (#6e1f22) sits near the hematite accent in hue, so 'unpushed' is told by its
    word, never by colour alone: the chip's text label starts with the word."""
    card = (WEB / "card.js").read_text(encoding="utf-8")
    assert "`unpushed: ${p.unpushed}`" in card
