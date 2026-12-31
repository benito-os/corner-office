"""The answers on a release card (Hubs Phase 6, design section 1, Answers). ``answer_item`` calls ``handle`` after its
card-only confirm step, as it calls ``alert_answers.handle``; the confirm digest has already been checked.

- **Publish** (``publish``): ``releases.enabled``, a well-formed block whose repo owner is ``releases.owner``, an
  unchanged content hash and payload, no other release of the app in progress, and (when a file will be written)
  trusted confirmation folders. Then (1) ``needs-owner`` to ``in-progress`` by the owner at the version the digest
  bound, (2) ``extra.release.confirm`` saved, (3) the confirmation file written when the app has a scripted path. When
  (3) fails the card goes back to ``needs-owner`` by dragonos and the answer is 409 ``confirmation not written``: a file
  never exists without a committed owner answer. The card closes later (``dragonos.release.watch``).
- **Hold** and **Ask for changes** (``hold``, ``changes``): the ordinary close (``done``); nothing is written.
  Ask for changes needs text (400 ``text is required``).

Only items of source ``release`` are handled; a queue line of class ``release`` stays an ordinary card-only card."""
from __future__ import annotations

import datetime as _dt
import logging

from dragonos import images as _images
from dragonos.release import confirm as _confirm
from dragonos.release import model as _model
from dragonos.store.items import Item
from dragonos.store.store import Conflict, Store

log = logging.getLogger("dragonos.desk")
SOURCE = _model.SOURCE


class ReleaseRefused(Exception):
    def __init__(self, status: int, body: dict):
        super().__init__(body)
        self.status = status
        self.body = body


def _refuse(status: int, error: str, fix: str = "", **more) -> ReleaseRefused:
    body = {"error": error, **more}
    if fix:
        body["fix"] = fix
    return ReleaseRefused(status, body)


def check_block(item: Item, releases) -> tuple[dict, object]:
    """(block, app) of a release card that may be published; raises ``ReleaseRefused`` (409) naming the fix."""
    block = item.extra.get("release")
    problem = _model.block_problem(block)
    if problem:
        raise _refuse(409, "release card not well formed", "file the card again with dragonos release card",
                      detail=problem)
    if not releases.owner or block["repo"].split("/")[0].lower() != releases.owner.lower():
        raise _refuse(409, "release card not well formed", "the repo must belong to releases.owner",
                      detail=f"repo {block['repo']} is not {releases.owner or '(no owner set)'}'s")
    app = releases.apps.get(block["app"])
    if app is None or app.repo.lower() != block["repo"].lower():
        raise _refuse(409, "release app not configured", f"add {block['app']} under releases.apps")
    ids = [e["id"] for e in _images.entries(item)]
    if _model.content_sha(block, ids) != block["content_sha"]:
        raise _refuse(409, "release card changed", "file the card again with dragonos release card",
                      detail="content hash differs")
    if _model.face_of(item.title, item.body, item.options or []) != block["face"]:
        raise _refuse(409, "release card changed", "file the card again with dragonos release card",
                      detail="the card's title, text or options differ from what was built")
    if list(app.publish_commands) != block["allow"]:
        raise _refuse(409, "release app settings changed", "file the card again with dragonos release card",
                      detail="publish.commands differ from the card's allow list")
    payloads = item.extra.get("payloads") if isinstance(item.extra.get("payloads"), dict) else {}
    if payloads.get(_model.PUBLISH) != _model.publish_payload(block):
        raise _refuse(409, "release card changed", "file the card again with dragonos release card",
                      detail="publish payload differs")
    return block, app


def in_progress(store: Store, repo: str, *, but: str | None = None) -> list[Item]:
    """Release cards in progress for ``repo`` (per repo, not per app: the confirmation path is keyed by repo)."""
    return [i for i in store.list_items(state="in-progress")
            if _model.is_release(i) and str(i.extra["release"].get("repo", "")).lower() == repo.lower()
            and i.id != but]


def handle(store: Store, item: Item, option_id: str, text: str, via: str, *, releases, digest: str | None,
           expect_updated: str | None, now: _dt.datetime, version: str) -> Item | None:
    """The in-progress item after a Publish; None for Hold and Ask for changes (``answer_item`` closes them as any
    answer); raises ``ReleaseRefused``. ``item`` must be of source ``release``."""
    if not isinstance(item.extra.get("release"), dict):
        return None   # a failure or "is it live?" card (extra.release_followup): an ordinary card
    if releases is None or not releases.enabled:
        raise _refuse(409, "releases are off", "set releases.enabled: true in the config")
    if item.kind != _model.KIND or item.klass != _model.CLASS or digest is None:
        raise _refuse(409, "release card not well formed", "file the card again with dragonos release card",
                      detail="kind or class changed")
    if option_id not in {o.id for o in item.options or []}:
        raise _refuse(400, "unknown option")
    if option_id in _model.TEXT_OPTIONS and not text.strip():
        raise _refuse(400, "text is required")
    if option_id != _model.PUBLISH:
        return None
    block, app = check_block(item, releases)
    if in_progress(store, block["repo"], but=item.id):
        raise _refuse(409, "release in progress", f"wait until the release of {block['repo']} in progress closes")
    repo_name = block["repo"].split("/")[-1]
    writes = bool(app.publish_commands)
    if writes:
        problem = _confirm.folder_problem(releases.confirm_dir, repo_name)
        if problem:
            raise _refuse(409, "confirmation folder not usable", problem)
    data = _confirm.confirmation(block, card_id=item.id, digest=digest, confirmed_at=now, owner=releases.owner,
                                 version=version)
    target = str(_confirm.path_for(releases.confirm_dir, repo_name, block["tag"])) if writes else ""
    try:
        store.transition(item.id, "in-progress", by="owner", note=f"{via}: publish · confirm: {digest[:12]}",
                         answer={"option_id": option_id, "text": text}, expect_state="needs-owner",
                         expect_updated=expect_updated)
    except Conflict as c:
        if c.field == "updated":
            raise ReleaseRefused(409, {"error": "stale", "updated": c.actual}) from None
        raise ReleaseRefused(409, {"error": "not answerable", "state": c.actual}) from None
    record = {"digest": digest, "at": data["confirmed_at"], "expires": data["expires_at"], "via": via,
              "file": target}
    _set_confirm(store, item.id, record, "release: confirmed")
    if writes:
        try:
            _confirm.write(releases.confirm_dir, repo_name, block["tag"], data)
        except (OSError, _confirm.ConfirmRefused) as e:
            reason = getattr(e, "strerror", None) or str(e)
            _set_confirm(store, item.id, None, f"release: confirmation not written: {reason}")
            store.transition(item.id, "needs-owner", by="dragonos",
                             note=f"release: confirmation not written ({reason}); back to the owner")
            raise _refuse(409, "confirmation not written",
                          "check the release folder on the box (release-setup.sh), then answer again",
                          detail=reason) from None
        store.ledger(item.id, by="dragonos", note=f"release: confirmation written {target}")
    return store.get(item.id)


def _set_confirm(store: Store, item_id: str, record: dict | None, note: str) -> None:
    def merge(extra: dict):
        block = dict(extra.get("release") or {})
        if record is None:
            block.pop("confirm", None)
        else:
            block["confirm"] = record
        return {"release": block}, note
    store.set_extra(item_id, {}, by="dragonos", merge=merge)
