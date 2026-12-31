"""Planner routes of the desk server (v0.18.0, hubs spec §11), composed into ``DeskHandler`` as a mixin.

``GET /api/planner`` (phone, desk): ``{"enabled", "active_days", "projects"}``, one derived row per project
(``dragonos.planner``). Off (``cfg.planner.enabled`` false) it answers ``{"enabled": false, "projects": []}``, as
``GET /api/live-sessions`` does.

``POST /api/projects/<slug>/pause`` ``{"paused": true|false}`` (phone, desk; ``access``): the owner's pause, the only
status set by hand. It edits only the ``paused:`` line of ``project.yml`` (``Store.set_project_paused``: comments
and other keys stay) and writes one ledger line by owner naming the surface (key: the slug, note
``planner: paused on phone`` ... ``planner: resumed on desk``); nothing when the flag already has that value. 404
while the planner is off, for an unknown project or for ``.`` and ``..``; 400 a body without a boolean ``paused``;
409 with a fix line for a project.yml that does not load, would not load once edited, or names another slug.
"""
from __future__ import annotations

import datetime as _dt
import logging
from urllib.parse import unquote

import yaml

from dragonos import planner
from dragonos.desk.plumbing import _Reply

log = logging.getLogger("dragonos.desk")


class PlannerRoutesMixin:
    """The planner read and the pause toggle."""

    def _planner_cfg(self):
        return getattr(self.cfg, "planner", None)

    def _planner_on(self) -> bool:
        pc = self._planner_cfg()
        return bool(pc is not None and pc.enabled)

    def _planner_get(self) -> None:
        if not self._planner_on():
            self._json(200, {"enabled": False, "projects": []})
            return
        days = self._planner_cfg().active_days
        sessions = self.live.view() if getattr(self, "live", None) is not None else []
        now = _dt.datetime.now(_dt.timezone.utc)
        rows = planner.from_store(self.store, sessions, now, active_days=days)
        self._json(200, {"enabled": True, "active_days": days, "projects": rows})

    def _project_pause(self, raw_slug: str) -> None:
        if not self._planner_on():
            self._drain()
            raise _Reply(404, {"error": "not found"})
        body = self._read_json()
        paused = body.get("paused")
        if not isinstance(paused, bool):
            raise _Reply(400, {"error": "paused must be true or false"})
        slug = unquote(raw_slug)
        if slug in (".", "..") or "/" in slug or "\\" in slug:
            raise _Reply(404, {"error": "not found"})
        surface = self.principal.kind if self.principal is not None else ""
        if surface not in planner.SURFACES:   # access lets only phone and desk here; this names the line's surface
            raise _Reply(403, {"error": f"not allowed for {surface or 'nobody'}"})
        fix = f"fix projects/{slug}/project.yml by hand (dragonos status names the error), then try again"
        try:
            project = self.store.get_project(slug)
        except (KeyError, ValueError):
            if (self.store.projects_dir / slug / "project.yml").is_file():   # there, but it does not load
                raise _Reply(409, {"error": f"project.yml does not load: {fix}"}) from None
            raise _Reply(404, {"error": "not found"}) from None
        if project.slug != slug:
            raise _Reply(409, {"error": f"project.yml in {slug} names {project.slug}; fix its slug line"})
        changed = project.paused != paused
        if changed:
            try:
                self.store.set_project_paused(slug, paused)
            except (KeyError, ValueError, TypeError, OSError, UnicodeError, yaml.YAMLError) as e:
                log.warning("planner: %s: pause not saved: %s", slug, e)
                raise _Reply(409, {"error": f"project.yml not changed ({type(e).__name__}): {fix}"}) from None
            self.store.ledger_free(slug, by="owner", note=planner.paused_note(paused, surface))
        self._json(200, {"slug": slug, "paused": paused, "changed": changed})
