"""v0.16.0 images on cards: sniffing, SVG sanitizing, the content-addressed files, attach and the card view."""
from __future__ import annotations

import base64
import hashlib
import struct
import zlib
from pathlib import Path

import pytest

from dragonos import images
from dragonos.cards import card_for, card_to_json
from dragonos.store.items import Item, Option
from dragonos.store.store import Store

FIXTURES = Path(__file__).parent / "fixtures" / "images"


def png_bytes(w: int = 3, h: int = 2, rgb=(200, 10, 10)) -> bytes:
    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def jpeg_header(w: int, h: int) -> bytes:
    # SOI, an APP0, then SOF0 with the size: what sniff reads (no image data needed for the size)
    app0 = b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    sof = b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, h, w, 1) + b"\x01\x11\x00"
    return b"\xff\xd8" + app0 + sof + b"\xff\xd9"


def webp_vp8x(w: int, h: int) -> bytes:
    body = b"VP8X" + struct.pack("<I", 10) + b"\x00\x00\x00\x00" + (w - 1).to_bytes(3, "little") \
        + (h - 1).to_bytes(3, "little")
    return b"RIFF" + struct.pack("<I", 4 + len(body)) + b"WEBP" + body


SVG = (b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 6 3" color="#111">'
       b'<path d="M0 0 L6 3" stroke="currentColor"/></svg>')


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "store")
    s.save(Item(id="NOVA-x", kind="approval", state="needs-owner", title="NOVA · kite (icon) · draft",
                body="Draft kite icon.", source="nova", options=[Option("approve", "Approve")]))
    yield s
    s.close()


# -- sniff ----------------------------------------------------------------------------------------------------------
def test_sniff_png_jpeg_webp_svg():
    assert images.sniff(png_bytes(3, 2)) == ("png", 3, 2)
    assert images.sniff(jpeg_header(640, 480)) == ("jpg", 640, 480)
    assert images.sniff(webp_vp8x(50, 40)) == ("webp", 50, 40)
    ext, w, h = images.sniff(SVG)
    assert ext == "svg" and w == 512 and h == 256   # viewBox aspect, the larger side 512


@pytest.mark.parametrize("data", [b"", b"GIF89a....", b"%PDF-1.7", b"<html><svg/></html>", b"\x89PNG\r\n\x1a\nxx"])
def test_sniff_refuses_other_types(data):
    with pytest.raises(images.ImageError):
        images.sniff(data)


def test_sniff_refuses_absurd_dimensions():
    with pytest.raises(images.ImageError):
        images.sniff(png_bytes(1, 1)[:16] + struct.pack(">II", 100000, 2) + b"\x08\x02\x00\x00\x00")


# -- SVG sanitizing -------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("evil", [
    b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script><rect width="1" height="1"/></svg>',
    b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"><rect width="1" height="1"/></svg>',
    b'<svg xmlns="http://www.w3.org/2000/svg"><rect width="1" height="1" onclick="x()"/></svg>',
    b'<svg xmlns="http://www.w3.org/2000/svg"><foreignObject><div xmlns="http://www.w3.org/1999/xhtml">x</div>'
    b'</foreignObject><rect width="1" height="1"/></svg>',
    b'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink">'
    b'<image xlink:href="https://evil.example/x.png"/><rect width="1" height="1"/></svg>',
    b'<svg xmlns="http://www.w3.org/2000/svg"><use href="https://evil.example/s.svg#a"/>'
    b'<rect width="1" height="1"/></svg>',
    b'<svg xmlns="http://www.w3.org/2000/svg"><a href="javascript:alert(1)"><circle r="1"/></a>'
    b'<rect width="1" height="1"/></svg>',
    b'<svg xmlns="http://www.w3.org/2000/svg"><rect width="1" height="1" style="fill:url(https://e.example/a)"/></svg>',
    b'<svg xmlns="http://www.w3.org/2000/svg"><style>@import url(https://e.example/a.css);</style>'
    b'<rect width="1" height="1"/></svg>',
    b'<svg xmlns="http://www.w3.org/2000/svg"><rect width="1" height="1" fill="url(http://e.example/#g)"/></svg>',
    b'<svg xmlns="http://www.w3.org/2000/svg"><animate attributeName="href" to="javascript:alert(1)"/>'
    b'<rect width="1" height="1"/></svg>',
    b'<svg xmlns="http://www.w3.org/2000/svg"><set attributeName="onclick" to="alert(1)"/>'
    b'<rect width="1" height="1"/></svg>',
    b'<svg xmlns="http://www.w3.org/2000/svg"><iframe xmlns="http://www.w3.org/1999/xhtml" src="x"/>'
    b'<rect width="1" height="1"/></svg>',
])
def test_sanitize_strips_active_content(evil):
    out = images.sanitize_svg(evil)
    low = out.lower()
    for bad in (b"script", b"onload", b"onclick", b"foreignobject", b"<image", b"evil.example", b"javascript:",
                b"e.example", b"@import", b"<style", b"<animate", b"<set", b"iframe", b"<a "):
        assert bad not in low, (bad, out)
    assert b"<rect" in out   # the drawing stays


def test_sanitize_keeps_drawing_and_internal_refs():
    src = (b'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" viewBox="0 0 10 10">'
           b'<defs><linearGradient id="g"><stop offset="0" stop-color="#000"/></linearGradient>'
           b'<path id="p" d="M0 0L1 1"/></defs><use xlink:href="#p"/><rect width="1" height="1" fill="url(#g)"/>'
           b'</svg>')
    out = images.sanitize_svg(src)
    assert b'href="#p"' in out and b"url(#g)" in out and b"linearGradient" in out
    assert b'width="512"' in out and b'height="512"' in out   # an intrinsic size from the viewBox


@pytest.mark.parametrize("bad", [
    b'<?xml version="1.0"?><!DOCTYPE svg [<!ENTITY a "aaaa">]><svg xmlns="http://www.w3.org/2000/svg">&a;</svg>',
    b'<svg xmlns="http://www.w3.org/2000/svg"><rect',
    b'<html xmlns="http://www.w3.org/1999/xhtml"/>',
    b'<svg><rect width="1" height="1"/></svg>',   # no SVG namespace: not an SVG document
])
def test_sanitize_refuses_doctype_broken_or_foreign(bad):
    with pytest.raises(images.ImageError):
        images.sanitize_svg(bad)


@pytest.mark.parametrize("bad", [
    b'<svg xmlns="http://www.w3.org/2000/svg" width="1e999" height="10"/>',
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1e999 1"/>',
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 nan 1"/>',
    b'<svg xmlns="http://www.w3.org/2000/svg">' + b"<g>" * 3000 + b"</g>" * 3000 + b"</svg>",
])
def test_review_fix_odd_svgs_are_image_errors_never_crashes(bad, tmp_path):
    """Review (Important 1): inf/nan sizes and a deep nest were OverflowError/ValueError/RecursionError (a 500)."""
    try:
        images.put(tmp_path, bad)
    except images.ImageError:
        pass   # refused cleanly, or (inf/nan) stored with the default size: both fine


@pytest.mark.parametrize("value", [r"fill:u\72 l(http://e.example/x)", "background:image-set('http://e/x' 1x)"])
def test_review_fix_css_escapes_and_image_set_are_dropped(value):
    out = images.sanitize_svg(f'<svg xmlns="http://www.w3.org/2000/svg"><rect width="1" height="1" '
                              f'style="{value}"/></svg>'.encode())
    assert b"style" not in out


def test_review_fix_raster_pixel_cap():
    """Review (Minor 6): a 16384 x 16384 PNG header is a ~1 GiB decode on the TV: refused."""
    with pytest.raises(images.ImageError, match="pixels"):
        images.sniff(png_bytes(1, 1)[:16] + struct.pack(">II", 16384, 16384) + b"\x08\x02\x00\x00\x00")


def test_review_fix_fifth_image_writes_no_file(store):
    for n in range(4):
        images.attach(store, "NOVA-x", png_bytes(rgb=(n, 0, 0)), by="owner")
    before = set((store.root / "images").iterdir())
    with pytest.raises(images.ImageError):
        images.attach(store, "NOVA-x", png_bytes(rgb=(9, 0, 0)), by="owner")
    assert set((store.root / "images").iterdir()) == before


def test_draft_fixture_survives_sanitizing():
    raw = (FIXTURES / "kite.svg").read_bytes()
    out = images.sanitize_svg(raw)
    assert out.count(b"<path") == raw.count(b"<path") and out.count(b"<path") > 0
    assert b'viewBox="0 0 6 6"' in out


# -- files ------------------------------------------------------------------------------------------------------------
def test_put_is_content_addressed_and_idempotent(tmp_path):
    data = png_bytes()
    meta = images.put(tmp_path, data)
    sha = hashlib.sha256(data).hexdigest()
    assert meta["id"] == f"{sha}.png" and meta["type"] == "image/png" and (meta["width"], meta["height"]) == (3, 2)
    path = tmp_path / "images" / f"{sha}.png"
    assert path.read_bytes() == data
    mtime = path.stat().st_mtime_ns
    assert images.put(tmp_path, data) == meta and path.stat().st_mtime_ns == mtime


def test_put_stores_the_sanitized_svg(tmp_path):
    meta = images.put(tmp_path, b'<svg xmlns="http://www.w3.org/2000/svg" onload="x()"><rect width="1" '
                                b'height="1"/></svg>')
    body = (tmp_path / "images" / meta["id"]).read_bytes()
    assert b"onload" not in body and meta["id"] == hashlib.sha256(body).hexdigest() + ".svg"


def test_size_caps(tmp_path, monkeypatch):
    monkeypatch.setattr(images, "RASTER_MAX", 100)
    monkeypatch.setattr(images, "SVG_MAX", 50)
    with pytest.raises(images.ImageError, match="too large"):
        images.put(tmp_path, png_bytes(40, 40, (1, 2, 3)) + b"\x00" * 200)
    with pytest.raises(images.ImageError, match="too large"):
        images.put(tmp_path, SVG)


@pytest.mark.parametrize("name", ["../x.png", "..%2fx", "a" * 64 + ".png/../x", "A" * 64 + ".png", "a" * 63 + ".png",
                                  "a" * 64 + ".gif", "a" * 64, "", "a" * 64 + ".svg\x00"])
def test_path_for_refuses_anything_but_a_stored_name(tmp_path, name):
    assert images.path_for(tmp_path, name) is None


def test_path_for_finds_a_stored_file(tmp_path):
    meta = images.put(tmp_path, png_bytes())
    assert images.path_for(tmp_path, meta["id"]) == tmp_path / "images" / meta["id"]
    assert images.path_for(tmp_path, "b" * 64 + ".png") is None   # well-formed, absent


# -- attach -----------------------------------------------------------------------------------------------------------
def test_attach_adds_an_entry_with_one_ledger_line(store):
    entry, changed = images.attach(store, "NOVA-x", png_bytes(), alt="the sample crop", caption="Sample 1",
                                   role="source", by="owner")
    assert changed
    item = store.get("NOVA-x")
    assert item.extra["images"] == [entry]
    assert entry["role"] == "source" and entry["alt"] == "the sample crop" and entry["caption"] == "Sample 1"
    lines = store.ledger_for("NOVA-x")
    assert any("image attached: source " + entry["id"][:12] in line for line in lines)
    assert not any("extra: images" in line for line in lines)


def test_attach_is_idempotent_by_hash_and_role(store):
    images.attach(store, "NOVA-x", png_bytes(), role="source", by="owner")
    before = store.ledger_for("NOVA-x")
    _, changed = images.attach(store, "NOVA-x", png_bytes(), role="source", by="owner")
    assert not changed and store.ledger_for("NOVA-x") == before


def test_attach_one_image_per_role_replaces(store):
    images.attach(store, "NOVA-x", png_bytes(rgb=(1, 1, 1)), role="draft", by="owner")
    entry, changed = images.attach(store, "NOVA-x", png_bytes(rgb=(2, 2, 2)), role="draft", by="owner")
    assert changed
    assert [e["id"] for e in store.get("NOVA-x").extra["images"]] == [entry["id"]]
    assert any("image replaced: draft" in line for line in store.ledger_for("NOVA-x"))


def test_attach_caps_at_four(store):
    for n in range(4):
        images.attach(store, "NOVA-x", png_bytes(rgb=(n, 0, 0)), by="owner")
    with pytest.raises(images.ImageError, match="at most 4"):
        images.attach(store, "NOVA-x", png_bytes(rgb=(9, 0, 0)), by="owner")


@pytest.mark.parametrize("role", ["Draft", "option-", "option-ABCDEFGHI", "../x", "x" * 40, "draft source"])
def test_attach_refuses_a_bad_role(store, role):
    with pytest.raises(images.ImageError, match="role"):
        images.attach(store, "NOVA-x", png_bytes(), role=role, by="owner")


def test_attach_unknown_item(store):
    with pytest.raises(KeyError):
        images.attach(store, "NOPE-1", png_bytes(), by="owner")


def test_attach_keeps_other_extra_keys(store):
    store.set_extra("NOVA-x", {"tv_label": "NOVA"}, by="owner")
    images.attach(store, "NOVA-x", png_bytes(), role="draft", by="owner")
    assert store.get("NOVA-x").extra["tv_label"] == "NOVA"


# -- the card ---------------------------------------------------------------------------------------------------------
def test_card_carries_the_images_view(store):
    images.attach(store, "NOVA-x", SVG, role="draft", alt="Draft kite", caption="std draft", by="owner")
    images.attach(store, "NOVA-x", png_bytes(), role="source", by="owner")
    item = store.get("NOVA-x")
    card = card_to_json(card_for(item, project_name=None, now=__import__("datetime").datetime.now()))
    shown = card["images"]
    assert [i["role"] for i in shown] == ["draft", "source"]
    assert [i["label"] for i in shown] == ["Draft", "Source"]
    assert shown[0]["url"] == "/api/images/" + shown[0]["id"]
    assert shown[0]["alt"] == "Draft kite" and shown[0]["caption"] == "std draft"
    assert shown[1]["alt"] == "Source"   # no alt given: the label stands in


def test_view_orders_source_after_draft_and_labels_options():
    item = Item(id="X-1", kind="approval", state="needs-owner", title="t", extra={"images": [
        {"id": "b" * 64 + ".png", "role": "option-B", "alt": "", "caption": "", "width": 1, "height": 1},
        {"id": "a" * 64 + ".png", "role": "option-A", "alt": "", "caption": "", "width": 1, "height": 1},
        {"id": "c" * 64 + ".png", "role": "source", "alt": "", "caption": "", "width": 1, "height": 1},
        {"id": "d" * 64 + ".png", "role": "draft", "alt": "", "caption": "", "width": 1, "height": 1},
    ]})
    assert [(v["role"], v["label"]) for v in images.view(item)] == [
        ("draft", "Draft"), ("source", "Source"), ("option-A", "A"), ("option-B", "B")]


@pytest.mark.parametrize("bad", [None, "x", [None], [{"id": "../../etc/passwd"}], [{"id": "a" * 64 + ".exe"}],
                                 [{"id": "a" * 64 + ".png", "role": "<b>"}]])
def test_view_drops_malformed_entries(bad):
    item = Item(id="X-1", kind="approval", state="needs-owner", title="t", extra={"images": bad})
    out = images.view(item)
    assert all(v["role"] in ("", "draft", "source") for v in out)
    assert all(images.NAME_RE.fullmatch(v["id"]) for v in out)


def test_card_without_images_has_an_empty_list(store):
    card = card_to_json(card_for(store.get("NOVA-x"), project_name=None,
                                 now=__import__("datetime").datetime.now()))
    assert card["images"] == []


def test_tv_question_meta_carries_the_images():
    from dragonos.voice.queue import card_meta
    a = "a" * 64
    meta = card_meta({"meta": {"project": "nova"}, "images": [
        {"url": f"/api/images/{a}.svg", "label": "Draft", "alt": "Draft kite", "caption": "c", "width": 512,
         "height": 512, "role": "draft", "id": f"{a}.svg"},
        {"url": "https://evil.example/x.png", "label": "Bad"}, "junk"]})
    assert meta["images"] == [{"url": f"/api/images/{a}.svg", "label": "Draft", "alt": "Draft kite", "caption": "c",
                               "width": 512, "height": 512}]
    assert "images" not in card_meta({"meta": {}, "images": []})


# -- the crop (Pillow or PyAV; one of them is needed) ------------------------------------------------------------------
def _decoder_available() -> bool:
    try:
        import PIL  # noqa: F401
        return True
    except ImportError:
        pass
    try:
        import av  # noqa: F401
        import numpy  # noqa: F401
        return True
    except ImportError:
        return False


@pytest.mark.skipif(not _decoder_available(), reason="neither Pillow nor PyAV+numpy installed")
def test_crop_png_from_the_jpeg_fixture():
    src = (FIXTURES / "gradient.jpg").read_bytes()
    out = images.crop_png(src, {"left": 2, "top": 3, "width": 20, "height": 10})
    assert images.sniff(out) == ("png", 20, 10)


@pytest.mark.skipif(not _decoder_available(), reason="neither Pillow nor PyAV+numpy installed")
def test_crop_png_rotated_clockwise():
    src = (FIXTURES / "gradient.jpg").read_bytes()
    _, w, h = images.sniff(src)
    out = images.crop_png(src, {"left": 0, "top": 0, "width": h, "height": w}, rotate_cw=90)
    assert images.sniff(out) == ("png", h, w)


def test_crop_png_refuses_a_box_outside(monkeypatch):
    if not _decoder_available():
        pytest.skip("no decoder")
    src = (FIXTURES / "gradient.jpg").read_bytes()
    with pytest.raises(images.ImageError):
        images.crop_png(src, {"left": 0, "top": 0, "width": 100000, "height": 5})


def test_encode_png_round_trip():
    rows = [bytes([10, 20, 30] * 4) for _ in range(3)]
    data = images.encode_png(4, 3, rows)
    assert images.sniff(data) == ("png", 4, 3)


def test_b64_helper_rejects_garbage():
    with pytest.raises(images.ImageError):
        images.decode_b64("@@not base64@@")
    assert images.decode_b64(base64.b64encode(b"abc").decode()) == b"abc"
