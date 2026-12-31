import http.cookiejar
import json
import shutil
import subprocess
import urllib.request
from pathlib import Path

import pytest

_DEFAULT_MODE = {"tv": "tv", "phone": "phone"}


@pytest.fixture(autouse=True)
def _popped_runners_isolated():
    """``gitshim.POPPED_RUNNERS`` is process-global (V-11 saves popped runner values there): a test that calls the
    real ``strip_git_runner_env`` must not leak them into later tests."""
    from dragonos.gate import gitshim
    gitshim.POPPED_RUNNERS.clear()
    yield
    gitshim.POPPED_RUNNERS.clear()


# Variables a CI runner or cloud container may set that change what the code under test does: git config pairs and
# GIT_ASKPASS (the gate shim lists a git call made under either, so `git status` becomes a card) and GitHub tokens
# (a session's env would carry them). The suite describes a clean host; a test that needs one sets it itself.
_RUNNER_ENV_PREFIXES = ("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")
_RUNNER_ENV = ("GIT_ASKPASS", "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG",
               "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")


@pytest.fixture(autouse=True)
def _runner_env_cleared(monkeypatch):
    """Clear the runner's git config pairs and GitHub tokens for each test (restored after it)."""
    import os
    for name in list(os.environ):
        if name in _RUNNER_ENV or name.startswith(_RUNNER_ENV_PREFIXES):
            monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _lanes_home(tmp_path: Path, monkeypatch):
    """No test may write lane worktrees under the real ``~/.dragonos/lanes``: the default lanes
    home is a folder under the test's own tmp_path."""
    from dragonos import config
    monkeypatch.setattr(config, "default_lanes_home", lambda: tmp_path / "_lanes_home")


class Login:
    """``login(server, kind="desk", mode=None, name=None)``: the ``Cookie`` header value of a fresh
    session on a running desk ``server``.

    The first call for ``name`` (default: the kind) adds that device to ``server.devices``; later
    calls hello again with the same token. ``mode`` defaults to the kind (desk for others). With
    ``install`` the jar's opener becomes urllib's global one, so plain ``urlopen`` calls carry the
    latest cookie (the ``login`` fixture uninstalls it at teardown)."""

    def __init__(self, install: bool = True):
        self.install = install
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))
        self._tokens: dict[tuple[int, str], str] = {}

    def __call__(self, server, kind: str = "desk", mode: str | None = None,
                 name: str | None = None) -> str:
        name = name or kind
        mode = mode or _DEFAULT_MODE.get(kind, "desk")
        key = (id(server.devices), name)
        if key not in self._tokens:
            self._tokens[key] = server.devices.add(name, kind)
        host, port = server.server_address[:2]
        host = f"[{host}]" if ":" in host else host
        body = json.dumps({"token": self._tokens[key], "device": name, "mode": mode})
        req = urllib.request.Request(f"http://{host}:{port}/api/hello", data=body.encode("utf-8"),
                                     method="POST", headers={"Content-Type": "application/json"})
        if self.install:
            urllib.request.install_opener(self.opener)
        with self.opener.open(req, timeout=5) as r:
            return r.headers["Set-Cookie"].split(";", 1)[0]


@pytest.fixture
def login():
    """See ``Login``: hello on a test server as a registered device; the cookie value."""
    yield Login()
    urllib.request.install_opener(None)


@pytest.fixture
def store_root(tmp_path: Path) -> Path:
    """An empty directory to use as a store root."""
    root = tmp_path / "store"
    root.mkdir()
    return root


def _touch(path: Path, text: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    root = tmp_path / "tree"
    _touch(root / "work/Ops/garden-ops/decision-queue.md")
    (root / "work/Ops/garden-ops/.git").mkdir()
    _touch(root / "work/Juniper/Juniper/docs/status.md")
    _touch(root / "home/diary/CLAUDE.md",
           "this diary is never published")
    (root / "home/diary/.git").mkdir()
    _touch(root / "Archive/OldProject/app/v2/STATUS.md")
    _touch(root / "work/Ops/_wt/garden-ops-main/decision-queue.md")
    # Real markers at shallow depth that only the skip rules keep out.
    (root / "Archive/x/.git").mkdir(parents=True)
    (root / "_wt/y/.git").mkdir(parents=True)
    (root / ".hidden/z/.git").mkdir(parents=True)
    (root / "node_modules/w/.git").mkdir(parents=True)
    _touch(root / "work/Archive/old/STATUS.md")
    return root


@pytest.fixture
def real_git(tmp_path: Path, monkeypatch):
    """``git(*args, cwd=)``: real git (skipped when it is not installed), isolated from the owner's
    config: a temp global config with a test identity, no system config, gpgsign off, branch main."""
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    cfg = tmp_path / "gitconfig"
    cfg.write_text("[user]\n\tname = DragonOS Test\n\temail = test@example.invalid\n"
                   "[commit]\n\tgpgsign = false\n[init]\n\tdefaultBranch = main\n"
                   "[core]\n\tautocrlf = false\n"
                   # not the owner's ~/.config/git/ignore (git reads it even with GIT_CONFIG_GLOBAL set)
                   f"\texcludesFile = {(tmp_path / 'no-excludes').as_posix()}\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(var, raising=False)

    def git(*args: str, cwd: Path) -> str:
        return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
                              encoding="utf-8").stdout
    return git


@pytest.fixture
def bare_clone(tmp_path: Path, real_git):
    """``bare_clone(dest)``: a bare remote (``<dest>.remote.git`` beside it) seeded with one commit on
    main, cloned to ``tmp_path / dest`` (upstream set); returns the clone."""
    def make(dest: str, seed_files: dict[str, str] | None = None) -> Path:
        work = tmp_path / dest
        work.parent.mkdir(parents=True, exist_ok=True)
        remote = tmp_path / f"{dest.replace('/', '_')}.remote.git"
        real_git("init", "-q", "--bare", "-b", "main", str(remote), cwd=tmp_path)
        seed = tmp_path / f"{dest.replace('/', '_')}.seed"
        real_git("clone", "-q", str(remote), str(seed), cwd=tmp_path)
        for name, text in (seed_files or {"README.md": "seed\n"}).items():
            (seed / name).parent.mkdir(parents=True, exist_ok=True)
            (seed / name).write_bytes(text.encode("utf-8"))
        real_git("add", "-A", cwd=seed)
        real_git("commit", "-q", "-m", "seed", cwd=seed)
        real_git("push", "-q", "origin", "main", cwd=seed)
        real_git("clone", "-q", str(remote), str(work), cwd=tmp_path)
        return work
    return make
