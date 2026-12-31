"""UX-7 (proposal): the text that tells the owner what to say is readable from the couch.

From Dragon tests/test_ux7_contrast.py (an earlier version); the stylesheet is now dragonos/desk/web/tv.css.

Parses dragon/web/app.css (now tv.css) (the :root tokens and the rules below), resolves each instruction element's text
colour, and checks WCAG contrast against the --bg background (Hearth night, #140f0c; was #000): at least 4.5:1
on it, and at least 3:1 with the owner's LCD black glowing (its luminance + 0.01). Hearth v0.11.0 converted the
UNCHANGED pins from the e-ink grey to the night tokens (ledger R3).
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

CSS = (Path(__file__).parents[2] / "dragonos" / "desk" / "web" / "tv.css").read_text(encoding="utf-8")
LCD_BLACK = 0.01

# Selector -> what it is. These are the strip, hint, chip numbers, banner and the other "what to do" lines.
INSTRUCTION_TEXT = {
    "#queue": "queue strip lines",
    "#queue .n": "queue strip numbers",
    "#queue .src": "queue strip source tags",
    "#queue li.more": "queue strip 'and N more'",
    ".hint": "hint under the chips",
    ".chip .n": "chip numbers",
    ".chip .sep": "chip number separator",   # Plan 5c: the chips lost their quote marks ("1 · Approve ★")
    ".chip .star": "recommended star",
    ".chip.details": "details chip",
    "#banner": "arrival banner",
    "#allclear": "'Nothing waiting' line",
    "#caption.mic": "'listening…' cue",
    ".label": "card label",
    # Hearth v0.11.0 Task 2: the stones, the key legend, the held strip, the read note
    ".chip.locked": "locked stone (7.9:1)",
    "#keys": "key legend under the stones",
    "#held-text": "held strip 'Done: <label>. Say undo'",
    "#readnote": "'Read to the end. Options are open.'",
    "#caption": "the dragon's line (and the card-only line)",
    "#label .where": "where-line 'Needs you, 1 of 4'",
    "#label .pill": "class pill",
    "#label .pill.card-only": "class pill on a card-only card",
    "#label .meta": "the quiet header after the pill",
}
UNCHANGED = {"--bg": "#140f0c", "--ink": "#f6ead9", "--ink-bright": "#f6ead9", "--fade": "1.5s"}


def _strip_comments(css: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css, flags=re.S)


def tokens() -> dict[str, str]:
    root = re.search(r":root\s*\{(.*?)\}", _strip_comments(CSS), re.S)
    assert root, "no :root block"
    return {k.strip(): v.strip() for k, v in re.findall(r"(--[\w-]+)\s*:\s*([^;]+);", root.group(1))}


def rules() -> dict[str, str]:
    """selector -> declarations (last rule wins per selector, as in the cascade for equal specificity)."""
    out: dict[str, str] = {}
    for sel, body in re.findall(r"([^{}]+)\{([^{}]*)\}", _strip_comments(CSS)):
        for s in sel.split(","):
            out[s.strip()] = out.get(s.strip(), "") + ";" + body
    return out


def colour_of(selector: str) -> str:
    decls = rules()[selector]
    vals = re.findall(r"(?<![-\w])color\s*:\s*([^;]+)", decls)
    assert vals, f"{selector} sets no color"
    v = vals[-1].strip()
    m = re.fullmatch(r"var\((--[\w-]+)\)", v)
    return tokens()[m.group(1)] if m else v


def luminance(hex_colour: str) -> float:
    h = hex_colour.lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    assert re.fullmatch(r"[0-9a-fA-F]{6}", h), hex_colour

    def lin(c: int) -> float:
        s = c / 255
        return s / 12.92 if s <= 0.04045 else ((s + 0.055) / 1.055) ** 2.4
    r, g, b = (int(h[i:i + 2], 16) for i in (0, 2, 4))
    return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b)


def bg_luminance() -> float:
    return luminance(tokens()["--bg"])


def contrast(fg: str, black_l: float | None = None) -> float:
    """fg against the TV background (--bg), or against a ground of the given luminance."""
    ground = bg_luminance() if black_l is None else black_l
    return (luminance(fg) + 0.05) / (ground + 0.05)


def test_luminance_math():
    assert contrast("#fff", 0.0) == pytest.approx(21.0)
    assert contrast("#767676", 0.0) == pytest.approx(4.62, abs=0.01)  # 4.54:1 against white


@pytest.mark.parametrize("selector", sorted(INSTRUCTION_TEXT))
def test_instruction_text_is_at_least_4_5_to_1(selector):
    fg = colour_of(selector)
    assert contrast(fg) >= 4.5, f"{INSTRUCTION_TEXT[selector]} ({selector}) {fg}: {contrast(fg):.2f}:1"
    glow = bg_luminance() + LCD_BLACK
    assert contrast(fg, glow) >= 3.0, f"{selector} on a glowing LCD black: {contrast(fg, glow):.2f}:1"


def test_chip_border_meets_non_text_contrast():
    assert contrast(tokens()["--chip-rule"]) >= 3.0


def test_body_title_and_fades_unchanged():
    t = tokens()
    for k, v in UNCHANGED.items():
        assert t[k] == v, k
    assert colour_of("#body") == t["--ink"] and colour_of("h1") == t["--ink-bright"]
    r = rules()
    assert "opacity: 0.85" in r["body.state-pending #dragon-col"] and "opacity: 1" in r["body.state-talking #dragon-col"]


def test_strip_text_is_at_least_32px():
    """Hearth G2 (T2 conversion): was #queue 24px and #queue .src 18px; every TV text is now 32 px or more."""
    assert re.search(r"font-size:\s*32px", rules()["#queue"])
    assert re.search(r"font-size:\s*32px", rules()["#queue .src"])
    sizes = re.findall(r"font-size:\s*([\d.]+)(px|em|rem|%)", _strip_comments(CSS))
    assert sizes and all(unit == "px" and float(n) >= 32 for n, unit in sizes), sizes
