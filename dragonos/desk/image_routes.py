"""Images on cards (v0.16.0), composed into ``DeskHandler`` as a mixin.

``GET /api/images/<sha256>.<ext>`` (tv, phone, desk): a stored image (``dragonos.images.path_for``: the name is the
whole lookup, never a path), served with its own type, ``nosniff``, a CSP that runs nothing (``default-src 'none';
style-src 'unsafe-inline'; sandbox``: an SVG opened on its own cannot script or load anything), an ETag (the hash)
and a year's private cache (content-addressed files never change). A file whose bytes no longer match its name is
not served (404, one warning).

``POST /api/items/<id>/images`` (desk, laptop and host tokens; never tv or phone): ``{data (base64), alt, caption,
role}`` attaches one image (``dragonos.images.attach``): 200 ``{image, changed}``, 400 a refused image, 404 an unknown
item, 413 a body over ``ATTACH_BODY_MAX``. The body is read before the desk lock is taken.
"""
from __future__ import annotations

import hashlib
import logging
from urllib.parse import unquote, urlsplit

from dragonos import images
from dragonos.desk.plumbing import _etag_matches, _Reply

log = logging.getLogger("dragonos.desk")

ATTACH_BODY_MAX = 3 * 1024 * 1024   # base64 of a 2 MiB raster plus the words
IMAGE_CSP = "default-src 'none'; style-src 'unsafe-inline'; sandbox"
IMAGE_CACHE = "private, max-age=31536000, immutable"


class ImageRoutesMixin:
    def _image_get(self) -> None:
        name = unquote(urlsplit(self.path).path[len("/api/images/"):])
        path = images.path_for(self.store.root, name)
        if path is None:
            raise _Reply(404, {"error": "not found"})
        sha = name.split(".", 1)[0]
        tag = f'"{sha}"'
        headers = {"ETag": tag, "Cache-Control": IMAGE_CACHE, "Content-Security-Policy": IMAGE_CSP,
                   "Cross-Origin-Resource-Policy": "same-origin", "Content-Disposition": f'inline; filename="{name}"'}
        if _etag_matches(self.headers.get("If-None-Match"), tag):
            self.send_response(304)
            for k, v in headers.items():
                self.send_header(k, v)
            try:
                self.end_headers()
            except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
                pass
            return
        body = path.read_bytes()
        if hashlib.sha256(body).hexdigest() != sha:
            log.warning("desk: image %s does not match its hash; not served", name[:16])
            raise _Reply(404, {"error": "not found"})
        self._send(200, body, images.content_type(name), no_store=False, headers=headers)

    def _image_attach(self) -> None:
        parts = urlsplit(self.path).path.split("/")
        item_id = unquote(parts[3])
        body = self._read_json(limit=ATTACH_BODY_MAX)
        self._hide_mail_id(item_id)   # Hubs build Phase 7b: a mail item is the owner's phone and desk's alone   # outside the desk lock: a big body on a slow link
        try:
            data = images.decode_b64(body.get("data"))
            for key in ("alt", "caption", "role"):
                if body.get(key) is not None and not isinstance(body.get(key), str):
                    raise images.ImageError(f"{key} must be a string")
        except images.ImageError as e:
            raise _Reply(400, {"error": str(e)}) from None
        who = self.principal
        by = "owner" if who is not None and who.kind == "desk" else "dragonos"
        try:
            role = images.check_role(body.get("role") or "")
            current = images.entries(self.store.get(item_id))
            if len(current) >= images.MAX_PER_ITEM and not any(role and e.get("role") == role for e in current):
                raise images.ImageError(f"an item carries at most {images.MAX_PER_ITEM} images")
            meta = images.put(self.store.root, data)   # sanitize + write outside the desk lock (review fix)
        except KeyError:
            raise _Reply(404, {"error": "unknown item"}) from None
        except images.ImageError as e:
            raise _Reply(400, {"error": str(e)}) from None
        with self.lock:
            try:
                entry, changed = images.attach_stored(self.store, item_id, meta, alt=body.get("alt") or "",
                                                      caption=body.get("caption") or "", role=role, by=by)
            except KeyError:
                raise _Reply(404, {"error": "unknown item"}) from None
            except images.ImageError as e:
                raise _Reply(400, {"error": str(e)}) from None
        if changed and who is not None:
            log.info("desk: image %s on %s by %s", entry["id"][:12], item_id, who.name)
        self._json(200, {"image": entry, "changed": changed})
