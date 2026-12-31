"""``file(store, draft, ...)``: write a release card the builder drafted (design section 1 and 2). Run by
``dragonos release card`` as dragonos on the box; Phase 9's card-filing tool is to call the same function.

Under the store's write path: a release of the app in progress refuses; an older card of the app still waiting is
dropped (``superseded by <id>``; a card is never edited in place, the digest binds its text); ``max_open`` counts the
rest. Images are attached in the evidence file's order: the first pair with roles ``before`` and ``after``, a second
pair with no role and captions that start "Before:" and "After:"."""
from __future__ import annotations

from dragonos import images as _images
from dragonos.release import model as _model
from dragonos.release.build import CardDraft, to_item


class FileRefused(Exception):
    pass


def release_items(store) -> list:
    """Release cards that wait or are in progress."""
    return [i for state in ("needs-owner", "in-progress") for i in store.list_items(state=state)
            if _model.is_release(i)]


def free_id(store, base: str) -> str:
    """``base``, or ``<base>-a<n>`` (n from 2) when a card of that id already exists in any state: a tag asked for
    again after Hold, Ask for changes or a failure gets a new card, never the closed row back."""
    candidate, n = base, 1
    while True:
        try:
            store.get(candidate)
        except KeyError:
            return candidate
        n += 1
        candidate = f"{base}-a{n}"


def file(store, draft: CardDraft, image_data: dict[str, bytes] | None = None, *, max_open: int = 5) -> str:
    """File the draft; its item id. Raises ``FileRefused`` (the draft's refusals, or what the store says now)."""
    if draft.refusals:
        raise FileRefused("; ".join(draft.refusals))
    live = release_items(store)
    repo = draft.block["repo"].lower()
    mine = [i for i in live if str(i.extra["release"].get("repo", "")).lower() == repo]   # per repo, not per app
    if any(i.state == "in-progress" for i in mine):
        raise FileRefused(f"a release of {draft.block['repo']} is in progress")
    if any(i.id == draft.id for i in live):
        raise FileRefused(f"{draft.id} is already waiting")
    draft.id = free_id(store, draft.id)
    if len(live) - len(mine) >= max_open:
        raise FileRefused(f"max_open reached: {len(live) - len(mine)} release cards wait or are in progress")
    for old in mine:
        store.transition(old.id, "dropped", by="dragonos", note=f"superseded by {draft.id}",
                         expect_state="needs-owner")
    store.save(to_item(draft))
    data = image_data or {}
    for n, spec in enumerate(draft.images):
        role, caption = "", spec.get("caption") or ""
        if n < 2:
            role = spec.get("role") if spec.get("role") in ("before", "after") else ("before", "after")[n]
        else:
            word = "Before:" if n == 2 else "After:"
            caption = caption if caption.startswith(word) else f"{word} {caption}".strip()
        _images.attach(store, draft.id, data[spec["file"]], alt=spec.get("alt") or "", caption=caption, role=role,
                       by="dragonos")
    store.ledger(draft.id, by="dragonos", note=f"release: card filed, content {draft.block['content_sha'][:12]}")
    return draft.id
