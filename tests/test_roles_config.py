"""Hubs build Phase 8: the ``roles:`` block is off by default and absent from a saved config until set."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from dragonos import config as cfgmod
from dragonos.config import Config, RolesConfig


def test_roles_off_by_default_and_round_trip(tmp_path):
    assert Config(store=tmp_path / "store").roles == RolesConfig()
    assert RolesConfig().enabled is False and RolesConfig().agents_sync is False
    assert RolesConfig().state_dir == Path("/var/lib/dragonos-hubs/roles")
    plain = tmp_path / "plain.yml"
    cfgmod.save(Config(store=tmp_path / "store"), plain)
    assert "\nroles:" not in plain.read_text(encoding="utf-8")
    again = tmp_path / "again.yml"
    cfgmod.save(cfgmod.load(plain), again)
    assert again.read_bytes() == plain.read_bytes()
    base = f"store: {(tmp_path / 'store').as_posix()}\n"
    path = tmp_path / "config.yml"
    path.write_text(base + "roles: false\n", encoding="utf-8")
    assert cfgmod.load(path).roles == RolesConfig()
    hubs, monday = (tmp_path / "hubs").as_posix(), (tmp_path / "monday").as_posix()
    path.write_text(base + f"roles:\n  enabled: true\n  agents_sync: true\n  hubs_dir: {hubs}\n"
                    f"  monday_dir: {monday}\n  businesses: {{}}\n", encoding="utf-8")
    cfg = cfgmod.load(path)
    assert cfg.roles == RolesConfig(enabled=True, agents_sync=True, hubs_dir=Path(hubs), monday_dir=Path(monday),
                                    businesses={})
    out = tmp_path / "out.yml"
    cfgmod.save(cfg, out)
    assert yaml.safe_load(out.read_text(encoding="utf-8"))["roles"] == {
        "enabled": True, "agents_sync": True, "hubs_dir": hubs, "monday_dir": monday, "businesses": {}}
    assert cfgmod.load(out) == cfg
    again = tmp_path / "out2.yml"
    cfgmod.save(cfgmod.load(out), again)
    assert again.read_bytes() == out.read_bytes()


@pytest.mark.parametrize("block", [
    "roles:\n  enabled: true\n  businesses: {}\n",       # enabled needs hubs_dir or monday_dir
    "roles:\n  enabled: true\n  hubs_dir: /x\n",          # enabled needs businesses (fail closed)
    "roles:\n  enabled: yes please\n  hubs_dir: /x\n  businesses: {}\n",
    "roles:\n  agents_sync: 1\n",
    "roles:\n  bogus: 1\n",
    "roles: 3\n",
    "roles:\n  hubs_dir: ''\n",
    "roles:\n  businesses: [a]\n",
    "roles:\n  businesses:\n    Not A Slug: {hubs: [x1]}\n",
    "roles:\n  businesses:\n    biz: {hubs: [Bad Hub]}\n",
    "roles:\n  businesses:\n    biz: {words: hello}\n",
    "roles:\n  businesses:\n    biz: {patterns: ['(']}\n",
    "roles:\n  businesses:\n    biz: {colours: [red]}\n",
])
def test_bad_roles_values_raise(tmp_path, block):
    path = tmp_path / "config.yml"
    path.write_text(f"store: {(tmp_path / 'store').as_posix()}\n" + block, encoding="utf-8")
    with pytest.raises(ValueError):
        cfgmod.load(path)


def test_roles_businesses_round_trip(tmp_path):
    rules = {"acme": {"hubs": ["acme-hub"], "words": ["widget"], "patterns": [r"\bAcme 9\b"]}}
    path = tmp_path / "config.yml"
    path.write_text(yaml.safe_dump({"store": (tmp_path / "store").as_posix(), "roles": {"businesses": rules}}),
                    encoding="utf-8")
    cfg = cfgmod.load(path)
    assert cfg.roles.businesses == rules
    out = tmp_path / "out.yml"
    cfgmod.save(cfg, out)
    assert cfgmod.load(out) == cfg and yaml.safe_load(out.read_text(encoding="utf-8"))["roles"] == {"businesses": rules}
    again = tmp_path / "again.yml"
    cfgmod.save(cfgmod.load(out), again)
    assert again.read_bytes() == out.read_bytes()
