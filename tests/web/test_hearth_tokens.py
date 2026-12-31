"""Hearth v0.11.0 (spec G1): the token values, the tv.css night mirror (ledger R2), the self-hosted type (R5)
and the drawn dragon's rules (R6).

tokens.css is the one token source: day in the plain :root, night in the two dark blocks. tv.css loads alone on
the TV, so it keeps a :root of hex values that must equal the night tokens by name. The three Atkinson
Hyperlegible woff2 files live flat under dragonos/desk/web/ (P8: the page makes no third-party request).
dragon.svg is strokes only, at most 12 paths, and its paths are the hidden sprite #dragon in index.html.
"""
from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path

from .test_token_contrast import _block, _blocks, _decls
from .test_tv_contrast import _strip_comments
from .test_tv_contrast import tokens as tv_tokens

WEB = Path(__file__).parents[2] / "dragonos" / "desk" / "web"
TOKENS = WEB / "tokens.css"
TV = WEB / "tv.css"
INDEX = WEB / "index.html"

LIGHT = {  # v0.12.2 T8 (ledger R15a): D-amber, accent in hematite, honey kept as the fill
    "--bg": "#f3eee3", "--surface": "#eae3d4", "--surface-2": "#e0d8c6",
    "--ink": "#1e1a17", "--ink-2": "#3e3733", "--ink-3": "#524a43",
    "--line": "#cfc5b2", "--line-strong": "#8e2a2e",
    "--accent": "#8e2a2e", "--accent-ink": "#f3eee3", "--accent-soft": "#efe2c6",
    "--rec-fill": "#f8dea4", "--opt-line": "#857a6c",   # 2026-11-14 phone day selection
    "--accent-fill": "#f3bb55", "--accent-fill-ink": "#1e1a17",
    "--ok": "#335a2d", "--warn": "#245a74", "--warn-soft": "#dce7ec",
    "--danger": "#6e1f22", "--danger-soft": "#f0d9d5", "--focus": "#1e1a17",
}
DARK = {
    "--bg": "#1b1512", "--surface": "#261e19", "--surface-2": "#33291f",
    "--ink": "#f6ead9", "--ink-2": "#d6c5ae", "--ink-3": "#b8a48d",
    "--line": "#3d3129", "--line-strong": "#7a6656",
    "--accent": "#f3bb55", "--accent-ink": "#2a1a05", "--accent-soft": "#3a2a12",
    "--rec-fill": "#3a2a12", "--opt-line": "#7a6656",   # 2026-11-14: night values unchanged (existing night hexes)
    "--accent-fill": "#f3bb55", "--accent-fill-ink": "#2a1a05",
    "--ok": "#a9cf9f", "--warn": "#a8c8e8", "--danger": "#f4a6a0", "--focus": "#f6ead9",
}
RAW = {
    "--night": "#140f0c", "--peat": "#1b1512", "--hearthstone": "#261e19", "--raised": "#33291f",
    "--candle": "#f6ead9", "--ash": "#d6c5ae", "--smoke": "#b8a48d",
    "--honey": "#f3bb55", "--honey-ink": "#2a1a05", "--honey-glow": "#3a2a12",
    "--moss": "#a9cf9f", "--frost": "#a8c8e8", "--rose": "#f4a6a0",
    "--edge": "#7a6656", "--hairline": "#3d3129", "--line-art": "#a8875f", "--mark": "#5d4b3c",
    "--linen": "#f3eee3", "--tile": "#eae3d4", "--tile-2": "#e0d8c6", "--amber": "#8e2a2e", "--rec": "#efe2c6",
    "--rule": "#8e2a2e",
}
RADII = {"--r-panel": "20px", "--r-row": "14px", "--r-field": "14px", "--r-stone": "22px"}
FONT_SANS = '"Atkinson Hyperlegible", system-ui, -apple-system, "Segoe UI", Roboto, "Helvetica Neue", sans-serif'
TV_ROOT = {"--bg": "#140f0c", "--ink": "#f6ead9", "--ink-bright": "#f6ead9", "--ink-dim": "#d6c5ae",
           "--ink-faint": "#b8a48d", "--chip-rule": "#7a6656", "--rule": "#3d3129", "--honey": "#f3bb55",
           "--honey-glow": "#3a2a12", "--line-art": "#a8875f", "--mark": "#5d4b3c", "--fade": "1.5s"}
FONTS = {  # file -> (style, weight)
    "atkinson-hyperlegible-400.woff2": ("normal", "400"),
    "atkinson-hyperlegible-400-italic.woff2": ("italic", "400"),
    "atkinson-hyperlegible-700.woff2": ("normal", "700"),
}
# v0.12.2 T8 (ledger R17): the desk and phone faces; tv.css keeps the three Atkinson above
SITE_FONTS = {  # file -> (family, weight, licence file, its first line)
    "brygada-1918-latin-wght-normal.woff2": (
        '"Brygada 1918"', "400 700", "OFL-brygada-1918.txt",
        "Copyright 2020 The Brygada 1918 Project Authors (https://github.com/kosmynkab/Brygada-1918)"),
    "ibm-plex-mono-latin-400-normal.woff2": (
        '"IBM Plex Mono"', "400", "OFL-ibm-plex-mono.txt", 'Copyright \u00a9 2017 IBM Corp. with Reserved Font Name "Plex"'),
}


def _subset(expected: dict[str, str], got: dict[str, str], where: str) -> None:
    missing = {k: v for k, v in expected.items() if got.get(k) != v}
    assert not missing, f"{where}: wrong or missing {missing}; got {{k: got.get(k) for k in missing}}"


def test_light_and_dark_hex_values():
    b = _blocks()
    _subset(LIGHT, b["light"], "light :root")
    _subset(RAW, b["light"], "raw palette names in :root")
    _subset(RADII, b["light"], "radii")
    assert b["light"]["--font-sans"] == FONT_SANS
    _subset(DARK, b["dark-attr"], ':root[data-theme="dark"]')
    _subset(DARK, b["dark-media"], "dark media block")


def test_tv_css_mirrors_night_tokens():
    """R2: tv.css loads alone on the TV; its :root mirrors tokens.css's raw night names value by value."""
    tv = tv_tokens()
    raw = _blocks()["light"]
    _subset(TV_ROOT, tv, "tv.css :root")
    for tv_name, raw_name in (("--bg", "--night"), ("--ink", "--candle"), ("--ink-dim", "--ash"),
                              ("--ink-faint", "--smoke"), ("--chip-rule", "--edge"), ("--rule", "--hairline"),
                              ("--honey", "--honey"), ("--honey-glow", "--honey-glow"),
                              ("--line-art", "--line-art"), ("--mark", "--mark"),
                              # Task 2: the stone number token, the strip and typebox ground, the diff add
                              ("--raised", "--raised"), ("--hearthstone", "--hearthstone"), ("--moss", "--moss")):
        assert tv[tv_name] == raw[raw_name], f"tv.css {tv_name} != tokens.css {raw_name}"


def _font_faces(css: str) -> list[dict[str, str]]:
    out = []
    for body in re.findall(r"@font-face\s*\{([^{}]*)\}", _strip_comments(css)):
        out.append({k.strip(): v.strip() for k, v in re.findall(r"([\w-]+)\s*:\s*([^;]+);", body)})
    return out


def test_fonts_self_hosted():
    """R5 + R17: the Atkinson trio and the two site faces are Latin-subset woff2 files, flat under web/, each under
    40 KB, each with its OFL file; tokens.css declares five @font-face blocks, tv.css exactly the three Atkinson;
    no Google Fonts anywhere (P8)."""
    for name in (*FONTS, *SITE_FONTS):
        data = (WEB / name).read_bytes()
        assert data[:4] == b"wOF2", name
        assert len(data) < 40_000, (name, len(data))
    for sheet, count in ((TOKENS, 5), (TV, 3)):
        faces = _font_faces(sheet.read_text(encoding="utf-8"))
        assert len(faces) == count, f"{sheet.name}: {len(faces)} @font-face blocks"
        for name, (style, weight) in FONTS.items():
            face = [f for f in faces if f.get("src") == f'url("/static/{name}") format("woff2")']
            assert len(face) == 1, f"{sheet.name}: no @font-face for {name}"
            f = face[0]
            assert f["font-family"] == '"Atkinson Hyperlegible"', (sheet.name, name)
            assert f["font-display"] == "swap", (sheet.name, name)
            assert f.get("font-style", "normal") == style and f["font-weight"] == weight, (sheet.name, name)
    faces = _font_faces(TOKENS.read_text(encoding="utf-8"))
    for name, (family, weight, ofl, first) in SITE_FONTS.items():
        face = [f for f in faces if f.get("src") == f'url("/static/{name}") format("woff2")']
        assert len(face) == 1, f"tokens.css: no @font-face for {name}"
        assert face[0]["font-family"] == family and face[0]["font-weight"] == weight, name
        assert face[0]["font-display"] == "swap" and face[0].get("font-style", "normal") == "normal", name
        text = (WEB / ofl).read_text(encoding="utf-8")
        assert text.splitlines()[0] == first, ofl
        assert "SIL OPEN FONT LICENSE Version 1.1" in text, ofl
    for path in (TOKENS, TV, INDEX):
        text = path.read_text(encoding="utf-8")
        assert "fonts.googleapis" not in text and "gstatic" not in text, path.name
    assert (WEB / "OFL-atkinson-hyperlegible.txt").read_text(encoding="utf-8").startswith("Copyright 2020 Braille Institute")


DISPLAY_OK = {  # the only rules that may name --font-display (ledger R17): never the base rules the TV page shares
    "[data-mode=desk]:not([data-embed]) .panel .card-q", "[data-mode=phone] .card-q",
    "[data-mode=phone] .brief-screen > h2", "[data-mode=phone] .needs-band h2", "[data-mode=phone] .group h2",
    "[data-mode=desk]:not([data-embed]) .list-col h2",
    "[data-mode=phone] .brief-screen .brief-body h3",   # 2026-11-14: the phone brief's section headings
}


def test_display_face_scoped():
    """R17: --font-display and the Plex --font-mono reach the desk and phone only. desk.css/card.css name the
    display face on the listed selectors and nowhere else, tv.css never names either new face, and the embedded
    desk resets both tokens to today's faces."""
    tokens = _blocks()["light"]
    assert tokens["--font-display"] == '"Brygada 1918", Georgia, "Noto Serif", serif'
    assert tokens["--font-mono"] == '"IBM Plex Mono", ui-monospace, "Cascadia Mono", Consolas, monospace'
    seen: set[str] = set()
    for name in ("desk.css", "card.css"):
        css = _strip_comments((WEB / name).read_text(encoding="utf-8"))
        for sel, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css):
            if "--font-display" in body:
                for one in (s.strip() for s in sel.split(",")):
                    assert one in DISPLAY_OK, f"{name}: --font-display on {one}"
                    seen.add(one)
    assert seen == DISPLAY_OK, DISPLAY_OK - seen
    tv = _strip_comments(TV.read_text(encoding="utf-8"))
    for bad in ("--font-display", "Brygada", "IBM Plex"):
        assert bad not in tv, f"tv.css names {bad}"
    css = _strip_comments(TOKENS.read_text(encoding="utf-8"))
    reset = _decls(_block(css, "[data-embed=tv]"))
    assert reset["--font-display"] == "var(--font-sans)"
    assert reset["--font-mono"] == 'ui-monospace, "Cascadia Mono", Consolas, "Roboto Mono", monospace'


def _sprite_ds(html: str) -> list[str]:
    body_at = html.index("<body>")
    m = re.search(r'<svg[^>]*aria-hidden="true"[^>]*>\s*<symbol id="dragon" viewBox="0 0 400 400">(.*?)</symbol>\s*</svg>',
                  html, re.S)
    assert m, "no hidden sprite <symbol id=\"dragon\"> in index.html"
    assert body_at < m.start() < html.index('<template id="desk-view">'), "the sprite sits right after <body>"
    return re.findall(r'<path[^>]*\sd="([^"]+)"', m.group(1))


def test_dragon_drawing_rules():
    """G1: strokes only, one weight, at most 12 paths, under 4 KB; the sprite's paths are dragon.svg's."""
    svg_path = WEB / "dragon.svg"
    raw = svg_path.read_bytes()
    assert len(raw) < 4096, len(raw)
    root = ET.fromstring(raw)
    assert root.get("viewBox") == "0 0 400 400"
    ns = "{http://www.w3.org/2000/svg}"
    groups = root.findall(f".//{ns}g")
    assert groups and all(g.get("fill") == "none" for g in groups), "every group is fill=none"
    paths = root.findall(f".//{ns}path")
    assert 1 <= len(paths) <= 12, len(paths)
    assert not root.findall(f".//{ns}circle"), "the eye and the ember are the page's circles, not the drawing's"
    for p in paths:
        assert p.get("fill") in (None, "none"), p.get("d")
        assert "fill" not in (p.get("style") or ""), p.get("d")
    widths = {e.get("stroke-width") for e in [*groups, *paths] if e.get("stroke-width")}
    assert len(widths) == 1, widths
    assert all(g.get("stroke-linecap") == "round" and g.get("stroke-linejoin") == "round" for g in groups)
    assert {g.get("stroke") for g in groups} == {"#a8875f"}, "the dragon is drawn in --line-art"
    assert "non-scaling-stroke" in raw.decode("utf-8")
    assert re.search(r"eye.*cx=\d+ cy=\d+ r=\d+", raw.decode("utf-8")), "the eye's centre and radius are a comment"
    ds = [p.get("d") for p in paths]
    assert _sprite_ds(INDEX.read_text(encoding="utf-8")) == ds, "index.html sprite paths differ from dragon.svg"


def test_assets_json_head_is_drawn():
    assert json.loads((WEB / "assets.json").read_text(encoding="utf-8"))["head"] is None
