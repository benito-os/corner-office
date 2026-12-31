"""Filing a release card: a waiting card of the same app is superseded (never edited), a release in progress or
``max_open`` refuses, images attach in the evidence file's order with the stated roles."""
import dataclasses

import pytest

from dragonos import images
from dragonos.release import build as rbuild
from dragonos.release import filing
from dragonos.store.store import Store
from tests.release import helpers as h


def _png(shade: int) -> bytes:
    return images.encode_png(2, 2, [bytes([shade, shade, shade] * 2) for _ in range(2)])


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "store")
    yield s
    s.close()


def _draft(sha=h.TO_SHA, **kw):
    return rbuild.build(h.facts(to_sha=sha, **kw), h.app(), enabled=True, now=h.NOW, owner="acme-labs")


def test_file_supersedes_a_waiting_card_and_refuses_while_one_is_in_progress(store):
    first = filing.file(store, _draft())
    second = filing.file(store, _draft("d" * 40))
    assert store.get(first).state == "dropped" and store.get(second).state == "needs-owner"
    assert f"superseded by {second}" in "\n".join(store.ledger_for(first, 10))
    store.transition(second, "in-progress", by="owner", note="desk: publish")
    with pytest.raises(filing.FileRefused, match="in progress"):
        filing.file(store, _draft("e" * 40))


def test_file_refuses_a_draft_with_refusals_and_at_max_open(store):
    with pytest.raises(filing.FileRefused, match="ref not on main"):
        filing.file(store, _draft(on_main=False))
    others = [dataclasses.replace(h.app(), name=f"a{n}", repo=f"acme-labs/a{n}") for n in range(2)]
    for n, a in enumerate(others):
        filing.file(store, rbuild.build(h.facts(to_sha=f"{n + 1}" * 40, repo=a.repo), a, enabled=True, now=h.NOW,
                                        owner="acme-labs"))
    with pytest.raises(filing.FileRefused, match="max_open reached"):
        filing.file(store, _draft(), max_open=2)


def test_images_attach_with_their_roles_and_the_hash_holds(store):
    data = [_png(n * 40) for n in range(4)]
    specs = []
    for n, d in enumerate(data):
        body, ext, _w, _hh = images.prepare(d)
        import hashlib
        specs.append({"file": f"docs/releases/v0.18.0/{n}.png", "role": ("before", "after", "", "")[n],
                      "caption": f"shot {n}", "alt": "", "id": f"{hashlib.sha256(body).hexdigest()}.{ext}",
                      "error": None})
    draft = _draft(images=specs)
    iid = filing.file(store, draft, {s["file"]: d for s, d in zip(specs, data)})
    entries = images.entries(store.get(iid))
    assert [e["role"] for e in entries] == ["before", "after", "", ""]
    assert [e["caption"] for e in entries][2:] == ["Before: shot 2", "After: shot 3"]
    from dragonos.release import model
    item = store.get(iid)
    assert model.content_sha(item.extra["release"], [e["id"] for e in entries]) == item.extra["release"]["content_sha"]


@pytest.mark.parametrize("close", ["hold", "changes", "failed"])
def test_the_same_tag_asked_again_after_a_close_gets_a_new_card(store, close):
    first = filing.file(store, _draft())
    if close == "failed":
        store.transition(first, "in-progress", by="owner", note="desk: publish")
        store.transition(first, "dropped", by="dragonos", note="release failed: x")
    else:
        store.transition(first, "done", by="owner", note=f"desk: {close}", answer={"option_id": close, "text": "x"})
    again = filing.file(store, _draft())
    assert again == f"{first}-a2" and store.get(again).state == "needs-owner"
    assert store.get(first).state in ("done", "dropped")
    store.transition(again, "dropped", by="dragonos", note="test")
    assert filing.file(store, _draft()) == f"{first}-a3"


def test_two_apps_on_one_repo_share_the_in_progress_check(store):
    first = filing.file(store, _draft())
    store.transition(first, "in-progress", by="owner", note="desk: publish")
    twin = dataclasses.replace(h.app(), name="dragonos-docs")
    with pytest.raises(filing.FileRefused, match="in progress"):
        filing.file(store, rbuild.build(h.facts(to_sha="d" * 40), twin, enabled=True, now=h.NOW, owner="acme-labs"))
