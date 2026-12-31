import pytest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_version():
    import dragonos
    assert dragonos.__version__ == "0.18.1"
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'version = "0.18.1"' in pyproject


def test_push_extra_declared():
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'push = ["pywebpush>=2"]' in pyproject


def test_readme_documents_lanes():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "dragonos lanes" in readme
    assert "lane_hosts" in readme


def test_readme_documents_orchestrator():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "dragonos tick" in readme
    assert "dragonos brief" in readme
    assert "tick_minutes" in readme
    assert "tick_ceiling" in readme


def test_tv_source_without_binaries():
    import subprocess

    tv = ROOT / "tv"
    assert (tv / "app" / "src" / "main" / "AndroidManifest.xml").is_file()
    assert (tv / "README.md").is_file()
    assert not (tv / "dist").exists()
    assert not (tv / "local.properties").exists()
    tracked = subprocess.run(["git", "ls-files", "tv"], cwd=ROOT, capture_output=True, text=True,
                             check=True).stdout.splitlines()
    assert not [p for p in tracked if p.endswith(".apk")]
    assert not [p for p in tracked if p.startswith(("tv/dist/", "tv/build/", "tv/app/build/", "tv/.gradle/"))
                or p == "tv/local.properties"]


def test_readme_documents_surfaces():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for needle in ("?mode=tv", "dragonos device add", "devices.yml", "undo"):
        assert needle in readme, needle


def test_status_doc_is_short():
    if not (ROOT / "docs" / "status.md").is_file():
        pytest.skip("docs/status.md is private ops notes, not in this tree")
    lines = (ROOT / "docs" / "status.md").read_text(encoding="utf-8").splitlines()
    assert len(lines) <= 40


def test_bridge_files_are_package_data():
    import json
    from importlib.resources import files
    base = files("dragonos.bridge")
    settings = json.loads(base.joinpath("settings.example.json").read_text(encoding="utf-8"))
    assert "<HOOK>" in json.dumps(settings) and "<PY>" in json.dumps(settings)
    assert base.joinpath("hooks", "dragonos_hook.py").is_file()
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert "bridge/settings.example.json" in pyproject and "bridge/hooks/*.py" in pyproject


def test_contract_doc_names_the_desk_port():
    doc = (ROOT / "docs" / "bridge-contract.md").read_text(encoding="utf-8")
    assert "8780" in doc and "--kind bridge" in doc
    assert "8770" not in doc


def test_readme_documents_the_bridge():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for needle in ("Laptop bridge", "dragonos bridge daemon", "dragonos bridge settings", "--kind bridge"):
        assert needle in readme, needle


def test_docs_have_no_loopback_promises():
    docs = {name: (ROOT / name).read_text(encoding="utf-8")
            for name in ("README.md", "docs/bridge-contract.md", "tv/README.md")}
    for name, text in docs.items():
        assert "until plan 5" not in text.lower(), name
        for line in text.splitlines():
            if "adb reverse" in line or "adb -s <dev> reverse" in line:
                assert name == "tv/README.md" and "retired" in line, (name, line)
    assert "--kind laptop" in docs["README.md"]
    assert "--save-token" in docs["README.md"]
    assert "http://100.64.0.1:8780/?mode=tv&token=" in docs["tv/README.md"]
    assert "DRAGONOS_DESK_URL" in docs["docs/bridge-contract.md"]


def test_tv_readme_has_no_nested_parentheses():
    import re
    for n, line in enumerate((ROOT / "tv" / "README.md").read_text(encoding="utf-8").splitlines(), 1):
        prose = re.sub(r"`[^`]*`", "``", line)   # a code span such as `onKey(name)` is not prose
        assert not re.search(r"\([^()]*\(", prose), f"tv/README.md:{n}"


def test_wheel_contains_skill():
    """Cheapest reliable check: package-data lists the file, and it exists as package data."""
    from importlib.resources import files
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert '"orchestrator/SKILL.md"' in pyproject
    assert files("dragonos.orchestrator").joinpath("SKILL.md").is_file()
