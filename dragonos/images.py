"""Images on cards (v0.16.0): content-addressed files in the store, attached to an item's ``extra.images``.

A file lives at ``<store>/images/<sha256>.<ext>`` (ext png, jpg, webp or svg), named by the SHA-256 of the bytes
written: an SVG is sanitized first and the sanitized bytes are what is hashed, stored and served. Raster files are
stored as given (never decoded on the attach path; only sniffed for type and size). Caps: ``RASTER_MAX`` bytes for a
raster, ``SVG_MAX`` for an SVG, ``MAX_SIDE`` px a side, ``MAX_PER_ITEM`` images an item.

``extra.images`` is a list of ``{id, role, alt, caption, type, width, height}``: ``id`` the file name, ``role`` one
of ``draft``, ``source``, ``before``, ``after``, ``option-<A..>`` or "" (one image per non-empty role: attaching
another replaces it), ``alt`` the accessible text. ``attach`` is the one writer (one ledger line per change,
idempotent by hash and role); ``view`` is the card's read (validated, ordered, labelled, with its ``/api/images/``
url). The desk serves a file only by a name ``path_for`` accepts (no path from a request ever reaches the disk).

SVG sanitizing is an allowlist: SVG-namespace drawing elements only (no script, style, foreignObject, image, a,
animation, or any HTML), no event handler or unknown-namespace attribute, ``href`` only as a same-document ``#ref``,
no ``url(...)`` but ``url(#ref)``, no DOCTYPE or entity. The desk adds a CSP with ``sandbox`` when it serves one.

``crop_png`` cuts a box out of a JPEG/PNG picture (an adapter's source crops): Pillow when installed, else PyAV +
numpy (the box's voice extra); ImageError when neither is there.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import io
import math
import os
import re
import struct
import tempfile
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path
from typing import Iterable

IMAGES_DIR = "images"
MAX_PER_ITEM = 4
RASTER_MAX = 2 * 1024 * 1024
SVG_MAX = 512 * 1024
MAX_SIDE = 16384
SVG_SIDE = 512          # an SVG with only a viewBox gets this many px on its larger side
SVG_MAX_ELEMENTS = 20000
ALT_MAX = 200
CAPTION_MAX = 120
TYPES = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp", "svg": "image/svg+xml"}
NAME_RE = re.compile(r"([0-9a-f]{64})\.(png|jpg|webp|svg)")
ROLE_RE = re.compile(r"(draft|source|before|after|option-[A-Za-z0-9]{1,8})")
ROLE_ORDER = ("draft", "source", "before", "after")
URL_PREFIX = "/api/images/"

SVG_NS = "http://www.w3.org/2000/svg"
XLINK_NS = "http://www.w3.org/1999/xlink"
XML_NS = "http://www.w3.org/XML/1998/namespace"
SVG_TAGS = frozenset({
    "svg", "g", "path", "circle", "ellipse", "line", "polyline", "polygon", "rect", "defs", "title", "desc",
    "linearGradient", "radialGradient", "stop", "clipPath", "mask", "symbol", "use", "pattern", "marker",
    "text", "tspan",
})
_URL = re.compile(r"url\s*\(", re.I)
_LOCAL_URL = re.compile(r"url\s*\(\s*['\"]?\s*#[A-Za-z0-9_.:-]*\s*['\"]?\s*\)", re.I)
# review fix: a CSS escape (u\72 l) or image-set() could hide a load from the url() check: any backslash is refused
_BAD_VALUE = re.compile(r"javascript:|vbscript:|data:|expression\s*\(|@import|behavior\s*:|-moz-binding|\\|image-set\s*\(",
                        re.I)
MAX_PIXELS = 40_000_000   # review fix: a raster that claims more would cost a phone, the TV or the crop ~GBs to decode
SVG_MAX_DEPTH = 64
_NUM = re.compile(r"\s*([0-9]*\.?[0-9]+(?:[eE][+-]?[0-9]+)?)\s*(px)?\s*")


class ImageError(ValueError):
    """An image refused: the text says why (shown to the caller, never contains the bytes)."""


# -- sniffing ---------------------------------------------------------------------------------------------------------
def _check_side(ext: str, w: int, h: int) -> tuple[str, int, int]:
    if not (0 < w <= MAX_SIDE and 0 < h <= MAX_SIDE):
        raise ImageError(f"{ext}: {w}x{h} px is outside 1..{MAX_SIDE} a side")
    if ext != "svg" and w * h > MAX_PIXELS:
        raise ImageError(f"{ext}: {w}x{h} px is more than {MAX_PIXELS} pixels")
    return ext, w, h


def _jpeg_size(data: bytes) -> tuple[int, int]:
    i = 2
    while i + 4 <= len(data):
        if data[i] != 0xFF:
            raise ImageError("jpeg: bad marker")
        marker = data[i + 1]
        if marker == 0xFF:   # fill byte
            i += 1
            continue
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        (length,) = struct.unpack(">H", data[i + 2:i + 4])
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            if i + 9 > len(data):
                break
            h, w = struct.unpack(">HH", data[i + 5:i + 9])
            return w, h
        if marker == 0xD9 or length < 2:
            break
        i += 2 + length
    raise ImageError("jpeg: no frame header")


def _webp_size(data: bytes) -> tuple[int, int]:
    kind = data[12:16]
    if kind == b"VP8X" and len(data) >= 30:
        return int.from_bytes(data[24:27], "little") + 1, int.from_bytes(data[27:30], "little") + 1
    if kind == b"VP8 " and len(data) >= 30 and data[23:26] == b"\x9d\x01\x2a":
        w, h = struct.unpack("<HH", data[26:30])
        return w & 0x3FFF, h & 0x3FFF
    if kind == b"VP8L" and len(data) >= 25 and data[20] == 0x2F:
        b = data[21:25]
        w = 1 + (((b[1] & 0x3F) << 8) | b[0])
        h = 1 + (((b[3] & 0x0F) << 10) | (b[2] << 2) | ((b[1] & 0xC0) >> 6))
        return w, h
    raise ImageError("webp: unknown chunk")


def _length(v: str | None) -> float | None:
    if not isinstance(v, str):
        return None
    m = _NUM.fullmatch(v)
    if not m:
        return None
    n = float(m.group(1))
    return n if math.isfinite(n) and n > 0 else None   # review fix: 1e999 (inf) never reaches round()


def _svg_size(root: ET.Element) -> tuple[int, int]:
    w, h = _length(root.get("width")), _length(root.get("height"))
    if w and h:
        return round(w), round(h)
    box = (root.get("viewBox") or "").replace(",", " ").split()
    try:
        vw, vh = float(box[2]), float(box[3])
    except (IndexError, ValueError):
        return SVG_SIDE, SVG_SIDE
    if not (math.isfinite(vw) and math.isfinite(vh)) or vw <= 0 or vh <= 0:
        return SVG_SIDE, SVG_SIDE
    scale = SVG_SIDE / max(vw, vh)
    return max(1, round(vw * scale)), max(1, round(vh * scale))


def _looks_svg(data: bytes) -> bool:
    head = data[:2048].lstrip(b"\xef\xbb\xbf").lstrip()
    return head.startswith(b"<svg") or (head.startswith(b"<?xml") or head.startswith(b"<!--")) and b"<svg" in head


def sniff(data: bytes) -> tuple[str, int, int]:
    """``(ext, width, height)`` of PNG, JPEG, WebP or SVG bytes; ImageError for anything else."""
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise ImageError("empty file")
    data = bytes(data)
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        if len(data) < 24 or data[12:16] != b"IHDR":
            raise ImageError("png: no IHDR")
        w, h = struct.unpack(">II", data[16:24])
        return _check_side("png", w, h)
    if data.startswith(b"\xff\xd8\xff"):
        return _check_side("jpg", *_jpeg_size(data))
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return _check_side("webp", *_webp_size(data))
    if _looks_svg(data):
        return _check_side("svg", *_svg_size(_parse_svg(data)))
    raise ImageError("not a PNG, JPEG, WebP or SVG file")


# -- SVG ----------------------------------------------------------------------------------------------------------------
def _parse_svg(data: bytes) -> ET.Element:
    low = data.lower()
    if b"<!doctype" in low or b"<!entity" in low:
        raise ImageError("svg: a DOCTYPE or ENTITY is not allowed")
    try:
        root = ET.fromstring(data)
    except ET.ParseError as e:
        raise ImageError(f"svg: not well-formed XML ({e})") from None
    if root.tag != f"{{{SVG_NS}}}svg":
        raise ImageError("svg: the root is not an <svg> in the SVG namespace")
    return root


def _local(name: str) -> tuple[str, str]:
    """(namespace, local name) of an ElementTree tag or attribute name."""
    if name.startswith("{"):
        ns, _, local = name[1:].partition("}")
        return ns, local
    return "", name


def _safe_value(name: str, value: str) -> bool:
    if _BAD_VALUE.search(value):
        return False
    for m in _URL.finditer(value):   # every url( must be a same-document #ref
        if not _LOCAL_URL.match(value, m.start()):
            return False
    if name == "href":
        return value.strip().startswith("#")
    return True


def _clean(root: ET.Element) -> None:
    """Iterative (review fix: a 3000-deep nest blew the recursion limit); deeper than SVG_MAX_DEPTH is refused, so
    ET.tostring's own recursion stays shallow too."""
    count = 0
    stack = [(root, 0)]
    while stack:
        el, depth = stack.pop()
        if depth > SVG_MAX_DEPTH:
            raise ImageError(f"svg: nested deeper than {SVG_MAX_DEPTH}")
        for name in list(el.attrib):
            ns, local = _local(name)
            keep = ((ns == "" or (ns == XLINK_NS and local == "href")
                     or (ns == XML_NS and local in ("space", "lang")))
                    and not local.lower().startswith("on") and _safe_value(local, el.attrib[name]))
            if not keep:
                del el.attrib[name]
        for child in list(el):
            if not isinstance(child.tag, str):   # a comment or processing instruction node
                el.remove(child)
                continue
            ns, local = _local(child.tag)
            if ns != SVG_NS or local not in SVG_TAGS:
                el.remove(child)
                continue
            count += 1
            if count > SVG_MAX_ELEMENTS:
                raise ImageError(f"svg: more than {SVG_MAX_ELEMENTS} elements")
            stack.append((child, depth + 1))


def sanitize_svg(data: bytes) -> bytes:
    """The SVG with only drawing left (see the module doc), with ``width``/``height`` set (from the viewBox when it
    had none). ImageError for a DOCTYPE/ENTITY, broken XML or a root that is not an SVG-namespace ``<svg>``."""
    root = _parse_svg(bytes(data))
    _clean(root)
    if not (_length(root.get("width")) and _length(root.get("height"))):
        w, h = _svg_size(root)
        root.set("width", str(w))
        root.set("height", str(h))
    ET.register_namespace("", SVG_NS)
    ET.register_namespace("xlink", XLINK_NS)
    return ET.tostring(root, encoding="utf-8", xml_declaration=False)


# -- files ---------------------------------------------------------------------------------------------------------------
def images_dir(root: Path | str) -> Path:
    return Path(root) / IMAGES_DIR


def prepare(data: bytes) -> tuple[bytes, str, int, int]:
    """``(bytes to store, ext, width, height)``: the caps checked, an SVG sanitized (its sanitized size checked too)."""
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise ImageError("empty file")
    data = bytes(data)
    kind, limit = ("svg", SVG_MAX) if _looks_svg(data) else ("image", RASTER_MAX)
    if len(data) > limit:   # before any parse
        raise ImageError(f"{kind}: {len(data)} bytes is too large (at most {limit})")
    try:
        ext, w, h = sniff(data)
        if ext == "svg":
            data = sanitize_svg(data)
            if len(data) > SVG_MAX:
                raise ImageError(f"svg: {len(data)} bytes is too large after sanitizing (at most {SVG_MAX})")
            ext, w, h = sniff(data)
    except ImageError:
        raise
    except (ValueError, OverflowError, RecursionError, struct.error) as e:   # review fix: never a 500 or a traceback
        raise ImageError(f"not a usable image ({type(e).__name__})") from None
    return data, ext, w, h


def put(root: Path | str, data: bytes) -> dict:
    """Store ``data`` (``prepare``d) under ``<root>/images/`` by its hash; a file already there is kept as it is.
    Returns ``{id, type, width, height, bytes}``."""
    body, ext, w, h = prepare(data)
    name = f"{hashlib.sha256(body).hexdigest()}.{ext}"
    directory = images_dir(root)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / name
    if not target.is_file():
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".img-", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(body)
            os.replace(tmp, target)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
    return {"id": name, "type": TYPES[ext], "width": w, "height": h, "bytes": len(body)}


def path_for(root: Path | str, name: object) -> Path | None:
    """The stored file named ``name`` (exactly ``<64 hex>.<ext>``), or None: a name that is not one, or no such file.
    Nothing else of a request ever becomes a path."""
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        return None
    path = images_dir(root) / name
    return path if path.is_file() else None


def content_type(name: str) -> str:
    m = NAME_RE.fullmatch(name)
    return TYPES[m.group(2)] if m else "application/octet-stream"


def decode_b64(text: object) -> bytes:
    if not isinstance(text, str) or not text:
        raise ImageError("data must be base64 text")
    try:
        return base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        raise ImageError("data is not valid base64") from None


# -- attach ---------------------------------------------------------------------------------------------------------------
def _text(v: object, n: int) -> str:
    s = " ".join(v.split()) if isinstance(v, str) else ""
    return s[:n]


def check_role(role: object) -> str:
    if role in (None, ""):
        return ""
    if not isinstance(role, str) or not ROLE_RE.fullmatch(role):
        raise ImageError(f"role must be draft, source, before, after or option-<letter>, not {str(role)[:40]!r}")
    return role


def attach(store, item_id: str, data: bytes, *, alt: str = "", caption: str = "", role: str = "",
           by: str) -> tuple[dict, bool]:
    """Store ``data`` and put it on the item's ``extra.images``: ``(entry, changed)``. One image per non-empty
    role (a new one replaces it); the same file and role with the same words is no change (no ledger line).
    One ledger line per change (``image attached|replaced: <role> <sha12> <type> <w>x<h>``). KeyError for an
    unknown item, ImageError for a refused image, role, or a fifth image."""
    role = check_role(role)
    item = store.get(item_id)   # KeyError before any file is written
    current = entries(item)
    if len(current) >= MAX_PER_ITEM and not any(role and e.get("role") == role for e in current):
        # review fix: a refused fifth image writes no file (merge checks again under the write lock)
        raise ImageError(f"an item carries at most {MAX_PER_ITEM} images")
    return attach_stored(store, item_id, put(store.root, data), alt=alt, caption=caption, role=role, by=by)


def attach_stored(store, item_id: str, meta: dict, *, alt: str = "", caption: str = "", role: str = "",
                  by: str) -> tuple[dict, bool]:
    """``attach`` for a file ``put`` already stored (``meta`` is put's reply): the desk sanitizes and writes the
    file before it takes the desk lock and runs only this under it (review fix)."""
    role = check_role(role)
    alt, caption = _text(alt, ALT_MAX), _text(caption, CAPTION_MAX)
    entry = {"id": meta["id"], "role": role, "alt": alt, "caption": caption, "type": meta["type"],
             "width": meta["width"], "height": meta["height"]}
    outcome: dict = {}

    def merge(extra: dict) -> tuple[dict, str] | None:
        current = [e for e in (extra.get("images") or []) if isinstance(e, dict)] \
            if isinstance(extra.get("images"), list) else []
        same = next((e for e in current if (role and e.get("role") == role)
                     or (not role and not e.get("role") and e.get("id") == entry["id"])), None)
        if same is not None and all(same.get(k) == entry[k] for k in entry):
            outcome["changed"] = False
            return None
        verb = "attached" if same is None else ("replaced" if same.get("id") != entry["id"] else "updated")
        kept = [e for e in current if e is not same]
        if len(kept) >= MAX_PER_ITEM:
            raise ImageError(f"an item carries at most {MAX_PER_ITEM} images")
        index = current.index(same) if same is not None else len(current)
        kept.insert(min(index, len(kept)), entry)
        outcome["changed"] = True
        note = (f"image {verb}: {role or 'image'} {entry['id'][:12]} {entry['type']} "
                f"{entry['width']}x{entry['height']}")
        return {"images": kept}, note

    store.set_extra(item_id, {}, by=by, merge=merge)
    return entry, bool(outcome.get("changed"))


# -- the card's view -------------------------------------------------------------------------------------------------------
def entries(item) -> list[dict]:
    """The item's well-formed ``extra.images`` entries (malformed ones dropped), at most MAX_PER_ITEM."""
    extra = item.extra if isinstance(getattr(item, "extra", None), dict) else {}
    raw = extra.get("images")
    if not isinstance(raw, list):
        return []
    out = []
    for e in raw:
        if not isinstance(e, dict) or not isinstance(e.get("id"), str) or not NAME_RE.fullmatch(e["id"]):
            continue
        role = e.get("role") if isinstance(e.get("role"), str) else ""
        if role and not ROLE_RE.fullmatch(role):
            continue
        out.append(e)
    return out[:MAX_PER_ITEM]


def label(role: str) -> str:
    if role.startswith("option-"):
        return role[len("option-"):]
    return role.capitalize() if role else ""


def _rank(role: str) -> tuple[int, str]:
    if role in ROLE_ORDER:
        return ROLE_ORDER.index(role), ""
    if role.startswith("option-"):
        return len(ROLE_ORDER), role
    return len(ROLE_ORDER) + 1, ""


def _int(v: object) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) and 0 < v <= MAX_SIDE else 0


def view(item) -> list[dict]:
    """What a card shows: ``{id, url, role, label, alt, caption, type, width, height}`` per image, drafts first,
    then sources, before/after, options by letter, then unlabelled ones. ``alt`` falls back to the caption, then the
    label, then "Image"."""
    shown = []
    for e in sorted(entries(item), key=lambda e: _rank(e.get("role") or "")):
        role = e.get("role") or ""
        name = label(role)
        caption = _text(e.get("caption"), CAPTION_MAX)
        alt = _text(e.get("alt"), ALT_MAX) or caption or name or "Image"
        shown.append({"id": e["id"], "url": URL_PREFIX + e["id"], "role": role, "label": name, "alt": alt,
                      "caption": caption, "type": content_type(e["id"]),
                      "width": _int(e.get("width")), "height": _int(e.get("height"))})
    return shown


# -- crops (an adapter's source crops) ----------------------------------------------------------------------------------
def encode_png(width: int, height: int, rows: Iterable[bytes]) -> bytes:
    """An 8-bit RGB PNG from ``height`` rows of ``width * 3`` bytes (stdlib only)."""
    raw = b"".join(b"\x00" + bytes(r) for r in rows)
    if len(raw) != height * (1 + width * 3):
        raise ImageError("png: row data does not match the size")

    def chunk(kind: bytes, body: bytes) -> bytes:
        return (struct.pack(">I", len(body)) + kind + body
                + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def _box(crop: dict, w: int, h: int) -> tuple[int, int, int, int]:
    try:
        left, top, cw, ch = (int(crop[k]) for k in ("left", "top", "width", "height"))
    except (KeyError, TypeError, ValueError):
        raise ImageError("crop needs left, top, width, height") from None
    if cw <= 0 or ch <= 0 or left < 0 or top < 0 or left + cw > w or top + ch > h:
        raise ImageError(f"crop {left}/{top}/{cw}x{ch} is outside the {w}x{h} image")
    return left, top, cw, ch


def crop_png(data: bytes, crop: dict, *, rotate_cw: int = 0) -> bytes:
    """A PNG of ``crop`` ({left, top, width, height} px) out of ``data`` (JPEG or PNG), after rotating the whole
    image ``rotate_cw`` degrees clockwise (0, 90, 180, 270). ImageError when it cannot (no decoder, a bad box)."""
    if rotate_cw % 90:
        raise ImageError("rotate_cw must be a multiple of 90")
    ext, _, _ = sniff(data)   # review fix: the header's size is checked (MAX_PIXELS) before anything decodes
    if ext not in ("jpg", "png"):
        raise ImageError(f"crop needs a JPEG or PNG, not {ext}")
    turns = (rotate_cw // 90) % 4
    try:
        from PIL import Image   # noqa: PLC0415 - optional
    except ImportError:
        return _crop_av(data, crop, turns)
    try:
        im = Image.open(io.BytesIO(data))
        im.load()
    except Exception as e:  # noqa: BLE001 - Pillow raises many kinds
        raise ImageError(f"cannot decode the image ({type(e).__name__})") from None
    im = im.convert("RGB")
    for _ in range(turns):
        im = im.transpose(Image.Transpose.ROTATE_270)   # ROTATE_270 = 90 degrees clockwise
    left, top, cw, ch = _box(crop, *im.size)
    out = im.crop((left, top, left + cw, top + ch))
    buf = io.BytesIO()
    out.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def _crop_av(data: bytes, crop: dict, turns: int) -> bytes:
    try:
        import av   # noqa: PLC0415 - optional (the box's voice extra)
        import numpy as np   # noqa: PLC0415
    except ImportError:
        raise ImageError("no image decoder (install Pillow, or PyAV with numpy)") from None
    try:
        with av.open(io.BytesIO(data)) as container:
            frame = next(container.decode(video=0))
            arr = frame.to_ndarray(format="rgb24")
    except Exception as e:  # noqa: BLE001 - PyAV raises many kinds
        raise ImageError(f"cannot decode the image ({type(e).__name__})") from None
    arr = np.rot90(arr, k=-turns) if turns else arr
    h, w = arr.shape[:2]
    left, top, cw, ch = _box(crop, w, h)
    part = np.ascontiguousarray(arr[top:top + ch, left:left + cw, :3])
    return encode_png(cw, ch, (part[r].tobytes() for r in range(ch)))
