"""v0.16.0: ``dragonos attach`` (box: the store; laptop: the desk API) and the export tar carrying the images."""
from __future__ import annotations

import tarfile
from pathlib import Path

import pytest

from dragonos import config as cfgmod
from dragonos.cli import main
from dragonos.store.items import Item, Option
from dragonos.store.store import Store
from dragonos.store.transfer import export_store

from test_images import SVG, png_bytes   # tests/ is on sys.path


@pytest.fixture
def box(tree, tmp_path, monkeypatch):
    cfg = tmp_path / "cfg" / "config.yml"
    monkeypatch.setenv("DRAGONOS_CONFIG", str(cfg))
    store_dir = tmp_path / "store"
    assert main(["init", "--root", str(tree), "--store", str(store_dir)]) == 0
    s = Store(store_dir)
    s.save(Item(id="NOVA-x", kind="approval", state="needs-owner", title="NOVA · kite", body="b", source="nova",
                options=[Option("approve", "Approve")]))
    s.close()
    return store_dir, tmp_path


def test_attach_on_the_box_writes_the_store(box, capsys):
    store_dir, tmp = box
    f = tmp / "draft.svg"
    f.write_bytes(SVG)
    assert main(["attach", "NOVA-x", str(f), "--role", "draft", "--alt", "Draft kite", "--caption", "std"]) == 0
    out = capsys.readouterr().out
    assert "image attached: NOVA-x draft" in out and "image/svg+xml" in out
    s = Store(store_dir)
    try:
        entry = s.get("NOVA-x").extra["images"][0]
        assert entry["alt"] == "Draft kite" and (store_dir / "images" / entry["id"]).is_file()
    finally:
        s.close()
    assert main(["attach", "NOVA-x", str(f), "--role", "draft", "--alt", "Draft kite", "--caption", "std"]) == 0
    assert "already there" in capsys.readouterr().out


@pytest.mark.parametrize("args,code,words", [
    (["attach", "NOPE-1"], 1, "unknown item"),
    (["attach", "NOVA-x", "--role", "Bad"], 2, "role must be"),
])
def test_attach_refusals(box, capsys, args, code, words):
    store_dir, tmp = box
    f = tmp / "a.png"
    f.write_bytes(png_bytes())
    argv = args[:2] + [str(f)] + args[2:]
    assert main(argv) == code
    assert words in capsys.readouterr().err


def test_attach_refuses_a_non_image(box, capsys):
    store_dir, tmp = box
    f = tmp / "a.gif"
    f.write_bytes(b"GIF89a...")
    assert main(["attach", "NOVA-x", str(f)]) == 2
    assert "not a PNG, JPEG, WebP or SVG" in capsys.readouterr().err


def test_attach_missing_file(box, capsys):
    assert main(["attach", "NOVA-x", str(box[1] / "nope.png")]) == 2
    assert "cannot read" in capsys.readouterr().err


def test_attach_on_the_laptop_calls_the_desk(box, capsys, monkeypatch):
    store_dir, tmp = box
    calls = []

    class FakeClient:
        def attach_image(self, item_id, data, *, alt, caption, role):
            calls.append((item_id, len(data), alt, caption, role))
            return {"image": {"id": "a" * 64 + ".png", "role": role, "type": "image/png", "width": 3,
                              "height": 2}, "changed": True}

    monkeypatch.setattr("dragonos.cli._desk_client", lambda cfg, what: (FakeClient(), 0))
    f = tmp / "a.png"
    f.write_bytes(png_bytes())
    assert main(["attach", "NOVA-x", str(f), "--role", "source"]) == 0
    assert calls == [("NOVA-x", len(png_bytes()), "", "", "source")]
    assert "image attached: NOVA-x source" in capsys.readouterr().out


def test_export_carries_the_images(box, monkeypatch):
    store_dir, tmp = box
    f = tmp / "a.png"
    f.write_bytes(png_bytes())
    assert main(["attach", "NOVA-x", str(f)]) == 0
    cfg = cfgmod.load(cfgmod.default_config_path())
    out = tmp / "export.tar"
    export_store(cfg, out, config_dir=tmp / "cfg")
    with tarfile.open(out) as tar:
        names = tar.getnames()
    assert any(n.startswith("store/images/") and n.endswith(".png") for n in names)
