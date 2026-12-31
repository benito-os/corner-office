"""The generic deploy sample (deploy/): a systemd unit, a config, a README and a laptop Task Scheduler script."""
from pathlib import Path

from dragonos import config

DEPLOY = Path(__file__).resolve().parent.parent / "deploy"
FILES = ("README.md", "dragonos.service", "config.sample.yml", "lane-host-tasks.ps1")


def test_sample_files_exist():
    for name in FILES:
        assert (DEPLOY / name).is_file(), name


def test_sample_unit_has_no_secret_and_no_api_key():
    # case-sensitive on purpose: the env file is named, never written out as KEY=value
    for path in sorted(p for p in DEPLOY.rglob("*") if p.is_file()):
        text = path.read_text(encoding="utf-8")
        assert "ANTHROPIC_" not in text, path.name
        assert "token=" not in text, path.name


def test_sample_unit_fields():
    unit = (DEPLOY / "dragonos.service").read_text(encoding="utf-8")
    for line in ("ExecStart=/opt/dragonos/venv/bin/dragonos serve",
                 "Environment=DRAGONOS_CONFIG=/home/dragonos/.dragonos/config.yml",
                 "EnvironmentFile=-/home/dragonos/.cred/claude.env",
                 "Restart=always", "KillSignal=SIGTERM", "TimeoutStopSec=30",
                 "After=network-online.target tailscaled.service"):
        assert line in unit, line
    assert "nft" not in unit
    assert "MemoryMax" not in "\n".join(l for l in unit.splitlines() if not l.lstrip().startswith("#"))


def test_sample_config_loads(tmp_path):
    text = (DEPLOY / "config.sample.yml").read_text(encoding="utf-8")
    assert "100.x.y.z" in text
    p = tmp_path / "config.yml"
    p.write_text(text.replace("100.x.y.z", "100.64.0.7"), encoding="utf-8")
    cfg = config.load(p)
    assert cfg.host == "100.64.0.7" and cfg.port == 8780
    assert cfg.host_role == "vps" and cfg.lane_hosts == ["vps"]
    assert cfg.remote_lane_hosts == ["laptop"]
    assert cfg.import_minutes == 30 and cfg.git_commit is True and cfg.orchestrator is True
    assert cfg.repos_dir == Path("/home/dragonos/repos")
    assert config.lanes_root(cfg) == Path("/home/dragonos/repos/_lanes")
    assert cfg.roots == [] and cfg.adapters == []
    assert cfg.voice.tts is True and cfg.voice.whisper_model == "small"
    # Plan 5b keys: shown commented, so the sample loads with their defaults
    assert cfg.timezone == "" and cfg.quiet_hours == ""
    assert cfg.public_url == "" and cfg.push_subject == "mailto:dragonos@localhost"
    for key in ("# timezone:", "# quiet_hours:", "# public_url:", "# push_subject:"):
        assert key in text, key
    assert cfg.allowed_hosts and all(isinstance(h, str) for h in cfg.allowed_hosts)


def test_sample_documents_the_surface_keys(tmp_path):
    """v0.12.0 D10: the sample stays generic (it loads with the default surface) and shows the six keys."""
    text = (DEPLOY / "config.sample.yml").read_text(encoding="utf-8")
    for key in ("capability_words", "needs_rules", "card_classes", "queue_places", "pickup_names", "skip_names"):
        assert f"# {key}:" in text, key
    p = tmp_path / "config.yml"
    p.write_text(text.replace("100.x.y.z", "100.64.0.7"), encoding="utf-8")
    assert config.load(p).surface.is_default


def test_ps1_registers_two_tasks():
    text = (DEPLOY / "lane-host-tasks.ps1").read_text(encoding="utf-8")
    assert len([l for l in text.splitlines() if "Register-ScheduledTask" in l and not l.lstrip().startswith("#")]) == 2
    assert "DragonOS lane-host" in text and "DragonOS bridge daemon" in text
    assert "lane-host" in text and "bridge daemon" in text
    assert "AtLogOn" in text and "Limited" in text and "Hidden" in text
    assert "Unregister-ScheduledTask" in text and "-Confirm:$false" in text
    assert "DRAGONOS_DESK_URL" in text


def test_sample_has_no_test_project_names():
    for path in (p for p in DEPLOY.rglob("*") if p.is_file()):
        low = path.read_text(encoding="utf-8").lower()
        for word in ("juniper", "nova"):
            assert word not in low, (path.name, word)
