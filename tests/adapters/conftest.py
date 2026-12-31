from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def fixture_garden_ops() -> Path:
    return FIXTURES / "garden-ops-decision-queue.md"


@pytest.fixture
def fixture_lib() -> Path:
    return FIXTURES / "library-decision-queue.md"


@pytest.fixture(autouse=True)
def _config_dir(tmp_path: Path, monkeypatch) -> Path:
    """No adapter test writes beside the owner's real config (the github token state lives in the config
    directory): ``DRAGONOS_CONFIG`` points into the test's tmp_path."""
    cfg = tmp_path / "_config" / "config.yml"
    monkeypatch.setenv("DRAGONOS_CONFIG", str(cfg))
    return cfg.parent
