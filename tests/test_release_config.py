"""Hubs Phase 6 config: the releases block is off and absent by default, round-trips, and refuses bad values with
the fix; a hub named owner is refused."""
from pathlib import Path

import pytest

from dragonos import config

BASE = "store: /tmp/store\n"
SAMPLE = BASE + """releases:
  enabled: true
  owner: example-owner
  confirm_hours: 4
  apps:
    dragonos:
      repo: example-owner/dragonos
      platform: box
      customer_facing: false
      version: {kind: self, src_dir: /opt/dragonos/src}
      version_file: {path: dragonos/__init__.py, pattern: '__version__ = "(.+)"'}
      publish: {commands: [git-tag-push, box-tagged-deploy]}
      customer_paths: [dragonos/desk/web/, tv/]
    web:
      repo: example-owner/web
      platform: hosted
      version: {kind: http, url: "https://example.com/api/healthz", field: version}
      timeout_minutes: 1440
      flags: {deps: [.hostfile]}
"""


def _load(tmp_path: Path, text: str):
    p = tmp_path / "config.yml"
    p.write_text(text, encoding="utf-8")
    return config.load(p)


def test_absent_block_is_off_and_round_trips_byte_for_byte(tmp_path):
    cfg = _load(tmp_path, BASE)
    assert cfg.releases == config.ReleasesConfig() and cfg.releases.enabled is False
    config.save(cfg, tmp_path / "a.yml")
    text = (tmp_path / "a.yml").read_text(encoding="utf-8")
    assert "releases" not in text
    config.save(config.load(tmp_path / "a.yml"), tmp_path / "b.yml")
    assert (tmp_path / "b.yml").read_bytes() == (tmp_path / "a.yml").read_bytes()


def test_sample_block_loads_and_round_trips(tmp_path):
    cfg = _load(tmp_path, SAMPLE)
    r = cfg.releases
    assert r.enabled and r.owner == "example-owner" and set(r.apps) == {"dragonos", "web"}
    assert r.apps["dragonos"].publish_commands == ("git-tag-push", "box-tagged-deploy")
    assert r.apps["web"].version_spec()["kind"] == "http" and r.apps["web"].flag_paths("deps") == (".hostfile",)
    config.save(cfg, tmp_path / "a.yml")
    assert config.load(tmp_path / "a.yml").releases == r
    golden = Path(__file__).parent / "fixtures" / "release-config-saved.yml"   # checked in, never regenerated here
    assert (tmp_path / "a.yml").read_bytes() == golden.read_bytes()


@pytest.mark.parametrize("change, error", [
    (("confirm_hours: 4", "confirm_hours: 25"), "releases.confirm_hours must be a whole number from 1 to 24"),
    (("platform: hosted", "platform: cloud"), "platform must be one of"),
    (('"https://example.com/api/healthz"', '"http://example.com/x"'), "url must be https://"),
    (("repo: example-owner/web", "repo: someone/web"), "must belong to releases.owner"),
    (("  owner: example-owner\n", ""), "releases.owner is required"),
])
def test_bad_values_name_the_fix(tmp_path, change, error):
    with pytest.raises(ValueError, match=error.replace("(", r"\(")):
        _load(tmp_path, SAMPLE.replace(*change))


def test_a_hub_named_owner_is_refused(tmp_path):
    with pytest.raises(ValueError, match="owner is reserved"):
        _load(tmp_path, BASE + "hubs:\n  map:\n    owner: {projects: [alpha]}\n")
