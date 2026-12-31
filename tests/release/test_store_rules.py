"""Hubs Phase 6 store rules: a release card is row-only (never projected to items/, never imported from a file), and a
new file in items/ cannot claim a source only DragonOS files."""
import pytest

from dragonos.release import build as rbuild
from dragonos.release import model
from dragonos.store.items import Item, Option, dumps
from dragonos.store.store import Store
from tests.release import helpers as h


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "store")
    yield s
    s.close()


def _items_dir(store):
    return store.root / "items"


def test_a_release_card_is_never_projected(store):
    draft = rbuild.build(h.facts(), h.app(), enabled=True, now=h.NOW, owner="acme-labs")
    store.save(rbuild.to_item(draft))
    store.sweep()
    assert not (_items_dir(store) / f"{draft.id}.md").exists()
    assert store.get(draft.id).source == model.SOURCE


def test_a_dropped_release_file_never_becomes_a_card(store):
    draft = rbuild.build(h.facts(to_sha="d" * 40), h.app(), enabled=True, now=h.NOW, owner="acme-labs")
    item = rbuild.to_item(draft)
    _items_dir(store).mkdir(parents=True, exist_ok=True)
    (_items_dir(store) / f"{item.id}.md").write_text(dumps(item), encoding="utf-8")
    store.sweep()
    with pytest.raises(KeyError):
        store.get(item.id)


@pytest.mark.parametrize("source", ["decision-queue", "tv", "orchestrator", "lane"])
def test_a_new_file_cannot_claim_a_source_dragonos_files(store, source):
    item = Item(id="X-77", kind="approval", state="needs-owner", title="Ship?", source=source,
                options=[Option("yes", "Yes", True)])
    _items_dir(store).mkdir(parents=True, exist_ok=True)
    (_items_dir(store) / "X-77.md").write_text(dumps(item), encoding="utf-8", newline="\n")
    store.sweep()
    with pytest.raises(KeyError):
        store.get("X-77")
    assert any("filed by DragonOS only" in str(e) for e in store.errors)
