"""Config: the voice block (VoiceConfig), quiet hours."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from dragonos import config as cfgmod
from dragonos.config import DEFAULT_SURFACE, AdapterSpec, BriefPublish, Config, VoiceConfig, in_quiet_hours

# The unpatched function, captured at import (conftest's autouse ``_lanes_home`` patches the
# module attribute for every test).
_real_default_lanes_home = getattr(cfgmod, "default_lanes_home", None)


def _write(path: Path, voice: str = "") -> Path:
    path.write_text(f"store: {(path.parent / 'store').as_posix()}\n{voice}", encoding="utf-8")
    return path


def test_voice_defaults():
    v = VoiceConfig()
    assert (v.phrase, v.idle_s, v.idle_reading_s, v.open_recap) == ("ship it", 60.0, 180.0, True)
    assert v.quiet_hours == ""
    assert (v.tts, v.piper_binary, v.piper_voice, v.piper_speaker) == (True, "", "", None)
    assert (v.voice_pitch, v.voice_tempo, v.whisper_model) == (1.0, 1.0, "")
    assert Config(store=Path("s")).voice == VoiceConfig()


def test_no_voice_block_loads_defaults(tmp_path):
    assert cfgmod.load(_write(tmp_path / "config.yml")).voice == VoiceConfig()


def test_voice_block_round_trip(tmp_path):
    path = tmp_path / "config.yml"
    v = VoiceConfig(phrase="make it so", idle_s=45, idle_reading_s=200.5, open_recap=False,
                    quiet_hours="22:30-07:00", tts=False, piper_binary="C:/piper/piper.exe",
                    piper_voice="C:/piper/v.onnx", piper_speaker=3, voice_pitch=0.84, voice_tempo=0.9,
                    whisper_model="small")
    cfgmod.save(Config(store=tmp_path / "store", voice=v), path)
    assert "\nvoice:" in path.read_text(encoding="utf-8")
    got = cfgmod.load(path).voice
    assert got == v
    assert isinstance(got.idle_s, float)


def test_save_writes_no_voice_block_for_defaults(tmp_path):
    path = tmp_path / "config.yml"
    cfgmod.save(Config(store=tmp_path / "store"), path)
    assert "\nvoice:" not in path.read_text(encoding="utf-8")
    assert cfgmod.load(path).voice == VoiceConfig()


def test_partial_voice_block_keeps_other_defaults(tmp_path):
    got = cfgmod.load(_write(tmp_path / "config.yml", "voice:\n  phrase: make so\n")).voice
    assert got == VoiceConfig(phrase="make so")


@pytest.mark.parametrize("block, key", [
    ("  quiet_hours: '25:00-07:00'\n", "voice.quiet_hours"),
    ("  quiet_hours: late\n", "voice.quiet_hours"),
    ("  quiet_hours: 7\n", "voice.quiet_hours"),
    ("  idle_s: 0\n", "voice.idle_s"),
    ("  idle_reading_s: -1\n", "voice.idle_reading_s"),
    ("  idle_s: soon\n", "voice.idle_s"),
    ("  voice_pitch: 0\n", "voice.voice_pitch"),
    ("  voice_tempo: -2\n", "voice.voice_tempo"),
    ("  voice_tempo: true\n", "voice.voice_tempo"),
])
def test_bad_voice_values_name_the_key(tmp_path, block, key):
    with pytest.raises(ValueError, match=key.replace(".", r"\.")):
        cfgmod.load(_write(tmp_path / "config.yml", "voice:\n" + block))


def test_bad_quiet_hours_message(tmp_path):
    with pytest.raises(ValueError, match=r"^voice\.quiet_hours "):
        cfgmod.load(_write(tmp_path / "config.yml", "voice:\n  quiet_hours: '9-5'\n"))


def test_voice_block_must_be_a_mapping(tmp_path):
    with pytest.raises(ValueError, match="voice"):
        cfgmod.load(_write(tmp_path / "config.yml", "voice: loud\n"))


# --- from Dragon tests/test_ux12_deny_only.py ---------------------------------------------------------------


@pytest.mark.parametrize("spec, hm, quiet", [
    ("22:30-07:00", (23, 0), True), ("22:30-07:00", (2, 0), True), ("22:30-07:00", (7, 0), False),
    ("22:30-07:00", (22, 29), False), ("09:00-17:00", (12, 0), True), ("09:00-17:00", (18, 0), False),
    ("", (23, 0), False), ("10:00-10:00", (10, 0), False),
])
def test_in_quiet_hours_dragon_cases(spec, hm, quiet):
    assert in_quiet_hours(spec, *hm) is quiet


@pytest.mark.parametrize("bad", ["'22-07'", "'25:00-07:00'", "10pm-7am", "5"])
def test_quiet_hours_config_validated(tmp_path, bad):
    path = tmp_path / "config.yml"
    with pytest.raises(ValueError, match="quiet_hours"):
        cfgmod.load(_write(path, f"voice:\n  quiet_hours: {bad}\n"))
    assert cfgmod.load(_write(path, "voice:\n  quiet_hours: '22:30-07:00'\n")).voice.quiet_hours == "22:30-07:00"


def test_in_quiet_hours():
    assert in_quiet_hours("22:30-07:00", 23, 0) and in_quiet_hours("22:30-07:00", 6, 59)
    assert not in_quiet_hours("22:30-07:00", 7, 0) and not in_quiet_hours("22:30-07:00", 12, 0)
    assert in_quiet_hours("09:00-17:00", 9, 0) and not in_quiet_hours("09:00-17:00", 17, 0)
    assert not in_quiet_hours("", 3, 0) and not in_quiet_hours("08:00-08:00", 8, 0)
    assert cfgmod.QUIET_HOURS_RE.match("23:59-00:00") and not cfgmod.QUIET_HOURS_RE.match("24:00-01:00")


def test_voice_mcp_tools_and_deny_tools_round_trip(tmp_path):
    """From Dragon test_round2_voice_mcp_tools_config / test_round2_example_config_has_empty_voice_mcp_tools."""
    assert (VoiceConfig().mcp_tools, VoiceConfig().deny_tools) == ([], [])
    assert cfgmod.load(_write(tmp_path / "config.yml")).voice.mcp_tools == []
    path = tmp_path / "rt.yml"
    v = VoiceConfig(mcp_tools=["mcp__github__get_issue"], deny_tools=["Bash", "Write"])
    cfgmod.save(Config(store=tmp_path / "store", voice=v), path)
    got = cfgmod.load(path).voice
    assert (got.mcp_tools, got.deny_tools) == (["mcp__github__get_issue"], ["Bash", "Write"])
    got = cfgmod.load(_write(tmp_path / "c.yml", "voice:\n  mcp_tools: []\n  deny_tools: []\n")).voice
    assert (got.mcp_tools, got.deny_tools) == ([], [])


@pytest.mark.parametrize("key", ["mcp_tools", "deny_tools"])
@pytest.mark.parametrize("bad", ["mcp__github__get_issue", "[5]", "{a: b}", "[[x]]", "null", "[null]"])
def test_voice_mcp_tools_must_be_list_of_strings(tmp_path, key, bad):
    with pytest.raises(ValueError, match=rf"^voice\.{key} must be a list of strings$"):
        cfgmod.load(_write(tmp_path / "config.yml", f"voice:\n  {key}: {bad}\n"))


# --- Plan 4c Task 5: talk ---------------------------------------------------------------------------------


def test_voice_talk_keys_round_trip_and_validate(tmp_path):
    assert (VoiceConfig().talk, VoiceConfig().talk_model) == (True, "haiku")
    path = tmp_path / "config.yml"
    v = VoiceConfig(talk=False, talk_model="sonnet")
    cfgmod.save(Config(store=tmp_path / "store", voice=v), path)
    got = cfgmod.load(path).voice
    assert got == v and (got.talk, got.talk_model) == (False, "sonnet")
    for bad, match in (("talk: 'yes'", "voice.talk"), ("talk: 1", "voice.talk"),
                       ("talk_model: ''", "voice.talk_model"), ("talk_model: '  '", "voice.talk_model"),
                       ("talk_model: 3", "voice.talk_model"), ("talk_model: -p", "voice.talk_model")):
        with pytest.raises(ValueError, match=match):
            cfgmod.load(_write(path, f"voice:\n  {bad}\n"))


# --- adapters (Plan 4c Task 7) -----------------------------------------------------


def test_adapters_round_trip_and_survive_import_save(tmp_path, monkeypatch, capsys):
    path = _write(tmp_path / "config.yml",
                  "adapters:\n"
                  "  - plain_plug\n"
                  "  - module: pkg.other_plug\n"
                  "    path: /opt/plugs\n"
                  "    options: {pack: /data/pack, depth: 2}\n")
    cfg = cfgmod.load(path)
    assert cfg.adapters == [AdapterSpec("plain_plug"),
                            AdapterSpec("pkg.other_plug", "/opt/plugs", {"pack": "/data/pack", "depth": 2})]
    cfgmod.save(cfg, path)
    text = path.read_text(encoding="utf-8")
    assert "adapters:" in text
    assert "path" not in text.split("plain_plug")[1].split("pkg.other_plug")[0]   # only when set
    assert cfgmod.load(path).adapters == cfg.adapters
    cfgmod.save(Config(store=tmp_path / "s"), tmp_path / "bare.yml")
    assert "\nadapters:" not in (tmp_path / "bare.yml").read_text(encoding="utf-8")
    # dragonos import saves the config (queues); the adapters list survives that save
    from dragonos.cli import main
    monkeypatch.setenv("DRAGONOS_CONFIG", str(path))
    cfgmod.save(Config(store=tmp_path / "store", adapters=cfg.adapters), path)
    main(["import"])   # the adapters fail to load (no such modules); the list must stay
    assert cfgmod.load(path).adapters == cfg.adapters


@pytest.mark.parametrize("block, message", [
    ("adapters: plain_plug\n", "adapters must be a list"),
    ("adapters:\n  - 7\n", "adapters[0]"),
    ("adapters:\n  - ok_plug\n  - 'bad name'\n", "adapters[1]"),
    ("adapters:\n  - module: ''\n", "adapters[0]"),
    ("adapters:\n  - path: /x\n", "adapters[0]"),
    ("adapters:\n  - module: a..b\n", "adapters[0]"),
    ("adapters:\n  - module: ok\n    path: 3\n", "adapters[0]"),
    ("adapters:\n  - module: ok\n    options: [1]\n", "adapters[0]"),
    ("adapters:\n  - module: ok\n    extra: 1\n", "adapters[0]"),
])
def test_adapters_validation(tmp_path, block, message):
    path = _write(tmp_path / "config.yml", block)
    with pytest.raises(ValueError, match=re.escape(message)):
        cfgmod.load(path)


def test_no_adapters_block_is_empty_list(tmp_path):
    assert cfgmod.load(_write(tmp_path / "config.yml")).adapters == []


def test_plan5_keys_round_trip(tmp_path):
    path = _write(tmp_path / "config.yml",
                  "allowed_hosts: [deploy-repo, desk.tail]\n"
                  "remote_lane_hosts: [laptop]\n"
                  "repos_dir: /srv/dragonos/repos\n"
                  "git_commit: true\n"
                  "import_minutes: 10\n"
                  "desk_url: http://deploy-repo:8780\n"
                  "laptop_token_file: /etc/dragonos/laptop-token\n")
    cfg = cfgmod.load(path)
    assert cfg.allowed_hosts == ["deploy-repo", "desk.tail"]
    assert cfg.remote_lane_hosts == ["laptop"]
    assert isinstance(cfg.repos_dir, Path) and cfg.repos_dir.as_posix() == "/srv/dragonos/repos"
    assert cfg.git_commit is True and cfg.import_minutes == 10
    assert cfg.desk_url == "http://deploy-repo:8780"
    assert cfg.laptop_token_file.as_posix() == "/etc/dragonos/laptop-token"
    out = tmp_path / "again.yml"
    cfgmod.save(cfg, out)
    assert cfgmod.load(out) == cfg
    # a default Config writes none of the seven keys; an existing file round-trips byte for byte
    plain = tmp_path / "plain.yml"
    cfgmod.save(Config(store=tmp_path / "store"), plain)
    text = plain.read_text(encoding="utf-8")
    for key in ("allowed_hosts", "remote_lane_hosts", "repos_dir", "git_commit", "import_minutes",
                "desk_url", "laptop_token_file"):
        assert f"{key}:" not in text, key
    again = tmp_path / "plain2.yml"
    cfgmod.save(cfgmod.load(plain), again)
    assert again.read_bytes() == plain.read_bytes()
    d = Config(store=Path("s"))
    assert (d.allowed_hosts, d.remote_lane_hosts, d.repos_dir, d.git_commit, d.import_minutes,
            d.desk_url, d.laptop_token_file) == ([], [], None, False, 0, "", None)


def test_plan5_paths_expand_home(tmp_path, monkeypatch):
    """Final review F4: the README's ``~/.dragonos/laptop-token`` means the home directory,
    not a ``~`` folder under whatever directory the lane-host starts in."""
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    path = _write(tmp_path / "config.yml",
                  "laptop_token_file: ~/.dragonos/laptop-token\nrepos_dir: ~/repos\n")
    cfg = cfgmod.load(path)
    assert cfg.laptop_token_file == home / ".dragonos" / "laptop-token"
    assert cfg.repos_dir == home / "repos"
    # a config with plain paths still saves back byte for byte
    plain = _write(tmp_path / "plain.yml", "laptop_token_file: /etc/dragonos/laptop-token\n")
    first, second = tmp_path / "first.yml", tmp_path / "second.yml"
    cfgmod.save(cfgmod.load(plain), first)
    cfgmod.save(cfgmod.load(first), second)
    assert second.read_bytes() == first.read_bytes()
    assert "laptop_token_file: /etc/dragonos/laptop-token\n" in first.read_text(encoding="utf-8")


def test_lanes_dir_defaults_and_round_trip(tmp_path, monkeypatch):
    """v0.10.1: lane worktrees live under ``lanes_dir``; default ``<config_dir>/lanes`` (laptop),
    ``<repos_dir>/_lanes`` when the box sets ``repos_dir``."""
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("DRAGONOS_CONFIG", str(tmp_path / "cfgdir" / "config.yml"))
    assert _real_default_lanes_home() == tmp_path / "cfgdir" / "lanes"
    # conftest's isolation: every test's default lanes home is under its own tmp_path
    assert cfgmod.default_lanes_home() == tmp_path / "_lanes_home"
    plain = _write(tmp_path / "plain.yml")
    cfg = cfgmod.load(plain)
    assert cfg.lanes_dir is None and Config(store=Path("s")).lanes_dir is None
    assert cfgmod.lanes_root(cfg) == cfgmod.default_lanes_home()
    box = cfgmod.load(_write(tmp_path / "box.yml", "repos_dir: /r\n"))
    assert cfgmod.lanes_root(box) == Path("/r") / "_lanes"
    set_ = cfgmod.load(_write(tmp_path / "set.yml", "repos_dir: /r\nlanes_dir: ~/x\n"))
    assert set_.lanes_dir == home / "x" and cfgmod.lanes_root(set_) == home / "x"
    out = tmp_path / "out.yml"
    cfgmod.save(set_, out)
    assert f"lanes_dir: {(home / 'x').as_posix()}\n" in out.read_text(encoding="utf-8")
    assert cfgmod.load(out) == set_
    # a config without the key saves without it, byte for byte
    first, second = tmp_path / "first.yml", tmp_path / "second.yml"
    cfgmod.save(cfg, first)
    assert "lanes_dir:" not in first.read_text(encoding="utf-8")
    cfgmod.save(cfgmod.load(first), second)
    assert second.read_bytes() == first.read_bytes()
    with pytest.raises(ValueError, match="lanes_dir"):
        cfgmod.load(_write(tmp_path / "bad.yml", 'lanes_dir: ""\n'))


def test_import_minutes_must_be_non_negative_int(tmp_path):
    with pytest.raises(ValueError, match="import_minutes must be >= 0"):
        cfgmod.load(_write(tmp_path / "config.yml", "import_minutes: -1\n"))


@pytest.mark.parametrize("block, message", [
    ("allowed_hosts: deploy-repo\n", "allowed_hosts must be a list of strings"),
    ("allowed_hosts: [1]\n", "allowed_hosts must be a list of strings"),
    ("remote_lane_hosts: [{}]\n", "remote_lane_hosts must be a list of strings"),
    ("git_commit: yes please\n", "git_commit must be true or false"),
    ("import_minutes: ten\n", "import_minutes must be an integer"),
    ("desk_url: 3\n", "desk_url must be a string"),
    ("repos_dir: ''\n", "repos_dir must be a non-empty path"),
    ("laptop_token_file: [x]\n", "laptop_token_file must be a non-empty path"),
])
def test_plan5_keys_validation(tmp_path, block, message):
    with pytest.raises(ValueError, match=re.escape(message)):
        cfgmod.load(_write(tmp_path / "config.yml", block))


def test_rubric_retries_default_validation_and_save(tmp_path):
    """v0.12.0 D3: rubric_retries, default 1, >= 0 (0 = off), saved only when not 1."""
    path = _write(tmp_path / "config.yml")
    cfg = cfgmod.load(path)
    assert cfg.rubric_retries == 1
    cfgmod.save(cfg, path)
    assert "\nrubric_retries:" not in path.read_text(encoding="utf-8")   # the tmp path names the test
    cfg.rubric_retries = 0
    cfgmod.save(cfg, path)
    assert "rubric_retries: 0" in path.read_text(encoding="utf-8")
    assert cfgmod.load(path).rubric_retries == 0
    for bad, msg in (("rubric_retries: -1\n", "rubric_retries must be >= 0"),
                     ("rubric_retries: two\n", "rubric_retries must be an integer"),
                     ("rubric_retries: true\n", "rubric_retries must be an integer")):
        with pytest.raises(ValueError, match=msg):
            cfgmod.load(_write(tmp_path / "bad.yml", bad))


def test_usage_ceiling_day_default_validation_and_save(tmp_path):
    """v0.12.0 D6: usage_ceiling_day (API-equivalent USD per project per local day), default 0 = off,
    >= 0, saved only when set."""
    path = _write(tmp_path / "config.yml")
    cfg = cfgmod.load(path)
    assert cfg.usage_ceiling_day == 0.0
    cfgmod.save(cfg, path)
    assert "\nusage_ceiling_day:" not in path.read_text(encoding="utf-8")
    cfg.usage_ceiling_day = 0.05
    cfgmod.save(cfg, path)
    assert "usage_ceiling_day: 0.05" in path.read_text(encoding="utf-8")
    assert cfgmod.load(path).usage_ceiling_day == 0.05
    assert cfgmod.load(_write(tmp_path / "int.yml", "usage_ceiling_day: 2\n")).usage_ceiling_day == 2.0
    for bad, msg in (("usage_ceiling_day: -1\n", "usage_ceiling_day must be >= 0"),
                     ("usage_ceiling_day: lots\n", "usage_ceiling_day must be a number"),
                     ("usage_ceiling_day: true\n", "usage_ceiling_day must be a number"),
                     ("usage_ceiling_day: .nan\n", "usage_ceiling_day must be a number")):
        with pytest.raises(ValueError, match=msg):
            cfgmod.load(_write(tmp_path / "bad.yml", bad))


def test_browser_mcp_parses(tmp_path):
    cfg = cfgmod.load(_write(tmp_path / "config.yml", 'browser_mcp: ["/opt/dragonos/bin/browser-mcp"]\n'))
    assert cfg.browser_mcp == ["/opt/dragonos/bin/browser-mcp"]


def test_browser_mcp_absent_is_none_and_round_trips(tmp_path):
    plain = _write(tmp_path / "config.yml")
    cfg = cfgmod.load(plain)
    assert cfg.browser_mcp is None
    assert Config(store=Path("s")).browser_mcp is None
    first, second = tmp_path / "first.yml", tmp_path / "second.yml"
    cfgmod.save(cfg, first)
    assert "\nbrowser_mcp:" not in first.read_text(encoding="utf-8")
    cfgmod.save(cfgmod.load(first), second)
    assert second.read_bytes() == first.read_bytes()


def test_browser_mcp_saved_when_set(tmp_path):
    cfg = Config(store=tmp_path / "store", browser_mcp=["/opt/dragonos/bin/browser-mcp", "--x"])
    out = tmp_path / "out.yml"
    cfgmod.save(cfg, out)
    again = cfgmod.load(out)
    assert again.browser_mcp == ["/opt/dragonos/bin/browser-mcp", "--x"]
    assert again == cfg


@pytest.mark.parametrize("block", [
    'browser_mcp: "x"\n',
    "browser_mcp: []\n",
    'browser_mcp: [""]\n',
    "browser_mcp: [1]\n",
])
def test_browser_mcp_bad_values(tmp_path, block):
    with pytest.raises(ValueError, match="browser_mcp"):
        cfgmod.load(_write(tmp_path / "config.yml", block))


def test_capabilities_round_trip_and_always_written(tmp_path):
    assert Config(store=Path("s")).capabilities == []
    plain = cfgmod.load(_write(tmp_path / "config.yml"))
    assert plain.capabilities == []                       # a missing key loads as []
    out = tmp_path / "out.yml"
    cfgmod.save(plain, out)
    assert "\ncapabilities: []\n" in out.read_text(encoding="utf-8")   # always explicit
    cfg = cfgmod.load(_write(tmp_path / "laptop.yml", "capability_words: [browser, owner-browser, plotter]\n"
                                              "capabilities: [owner-browser, plotter, browser]\n"))
    assert cfg.capabilities == ["owner-browser", "plotter", "browser"]
    again = tmp_path / "again.yml"
    cfgmod.save(cfg, again)
    assert cfgmod.load(again) == cfg


@pytest.mark.parametrize("block, message", [
    ("capabilities: [studio]\n", "capabilities: unknown word 'studio'"),
    ("capabilities: browser\n", "capabilities must be a list of strings"),
    ("capabilities: [1]\n", "capabilities must be a list of strings"),
])
def test_capabilities_validation(tmp_path, block, message):
    with pytest.raises(ValueError, match=re.escape(message)):
        cfgmod.load(_write(tmp_path / "config.yml", block))


# --- Plan 5a: fetch_timeout and brief_publish ---

def test_fetch_timeout_defaults_to_60_and_loads(tmp_path):
    assert Config(store=Path("s")).fetch_timeout == 60
    assert cfgmod.load(_write(tmp_path / "config.yml")).fetch_timeout == 60
    assert cfgmod.load(_write(tmp_path / "c15.yml", "fetch_timeout: 15\n")).fetch_timeout == 15
    for bad in ("0", "-1", '"x"', "true", "1.5"):
        with pytest.raises(ValueError, match="fetch_timeout"):
            cfgmod.load(_write(tmp_path / "bad.yml", f"fetch_timeout: {bad}\n"))


def test_brief_publish_loads_all_three(tmp_path, monkeypatch):
    pub = (tmp_path / "pub").as_posix()
    cfg = cfgmod.load(_write(tmp_path / "config.yml",
                             f"brief_publish:\n  repo_path: {pub}\n  branch: briefs\n  path: ops/brief\n"))
    assert cfg.brief_publish == BriefPublish(Path(pub), "briefs", "ops/brief")
    # leading/trailing slashes on path are stripped
    cfg = cfgmod.load(_write(tmp_path / "slash.yml",
                             f"brief_publish:\n  repo_path: {pub}\n  branch: briefs\n  path: /ops/brief/\n"))
    assert cfg.brief_publish.path == "ops/brief"
    # ~ in repo_path means the home directory
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    cfg = cfgmod.load(_write(tmp_path / "home.yml",
                             "brief_publish:\n  repo_path: ~/pub\n  branch: briefs\n  path: ops/brief\n"))
    assert cfg.brief_publish.repo_path == home / "pub"


@pytest.mark.parametrize("block", [
    "brief_publish:\n  branch: briefs\n  path: ops/brief\n",                      # repo_path missing
    "brief_publish:\n  repo_path: /r\n  path: ops/brief\n",                       # branch missing
    "brief_publish:\n  repo_path: /r\n  branch: briefs\n",                        # path missing
    "brief_publish:\n  repo_path: ''\n  branch: briefs\n  path: ops/brief\n",     # empty repo_path
    "brief_publish:\n  repo_path: /r\n  branch: ''\n  path: ops/brief\n",         # empty branch
    "brief_publish:\n  repo_path: /r\n  branch: briefs\n  path: ''\n",            # empty path
    "brief_publish:\n  repo_path: /r\n  branch: briefs\n  path: /\n",             # path only slashes
    "brief_publish:\n  repo_path: /r\n  branch: briefs\n  path: ops\n  extra: 1\n",  # unknown key
    "brief_publish:\n  repo_path: /r\n  branch: briefs\n  path: C:/ops\n",        # absolute (drive)
    "brief_publish:\n  repo_path: /r\n  branch: briefs\n  path: ops/../x\n",      # contains ..
    "brief_publish:\n  repo_path: /r\n  branch: briefs\n  path: '..'\n",          # is ..
    "brief_publish:\n  repo_path: /r\n  branch: 1\n  path: ops\n",                # not a string
    "brief_publish: on\n",                                                        # not a mapping
])
def test_brief_publish_partial_or_unknown_is_error(tmp_path, block):
    with pytest.raises(ValueError, match="brief_publish"):
        cfgmod.load(_write(tmp_path / "config.yml", block))


def test_brief_publish_absent_is_off(tmp_path):
    assert Config(store=Path("s")).brief_publish is None
    assert cfgmod.load(_write(tmp_path / "config.yml")).brief_publish is None
    assert cfgmod.load(_write(tmp_path / "null.yml", "brief_publish:\n")).brief_publish is None


def test_save_round_trips_new_fields(tmp_path):
    plain = tmp_path / "plain.yml"
    cfgmod.save(Config(store=tmp_path / "store"), plain)
    text = plain.read_text(encoding="utf-8")
    assert "fetch_timeout" not in text and "brief_publish" not in text
    cfg = Config(store=tmp_path / "store", fetch_timeout=15,
                 brief_publish=BriefPublish(tmp_path / "pub", "briefs", "ops/brief"))
    path = tmp_path / "config.yml"
    cfgmod.save(cfg, path)
    text = path.read_text(encoding="utf-8")
    assert "fetch_timeout: 15\n" in text
    assert f"  repo_path: {(tmp_path / 'pub').as_posix()}\n" in text
    got = cfgmod.load(path)
    assert (got.fetch_timeout, got.brief_publish) == (15, cfg.brief_publish)
    again = tmp_path / "again.yml"
    cfgmod.save(got, again)
    assert again.read_bytes() == path.read_bytes()


# --- Plan 5b: timezone, quiet_hours, public_url, push_subject --------------------------------------------

def _has_zone() -> bool:
    import zoneinfo
    return "Europe/Berlin" in zoneinfo.available_timezones()


def test_plan5b_keys_default_and_load(tmp_path):
    d = cfgmod.load(_write(tmp_path / "config.yml"))
    assert (d.timezone, d.quiet_hours, d.public_url, d.push_subject) == (
        "", "", "", "mailto:dragonos@localhost")
    assert cfgmod.DEFAULT_PUSH_SUBJECT == "mailto:dragonos@localhost"
    cfg = cfgmod.load(_write(tmp_path / "set.yml",
                             "quiet_hours: '22:00-07:00'\n"
                             "public_url: https://box.example-tailnet.ts.net/\n"
                             "push_subject: mailto:owner@example.com\n"))
    assert cfg.quiet_hours == "22:00-07:00"
    assert cfg.public_url == "https://box.example-tailnet.ts.net"
    assert cfg.push_subject == "mailto:owner@example.com"
    port = cfgmod.load(_write(tmp_path / "port.yml",
                              "public_url: https://box.example-tailnet.ts.net:8443\n"
                              "push_subject: https://example.com/contact\n"))
    assert port.public_url == "https://box.example-tailnet.ts.net:8443"
    assert port.push_subject == "https://example.com/contact"


def test_plan5b_timezone_loads(tmp_path):
    if not _has_zone():
        pytest.skip("no tz database here (Windows without tzdata)")
    cfg = cfgmod.load(_write(tmp_path / "config.yml", "timezone: Europe/Berlin\n"))
    assert cfg.timezone == "Europe/Berlin"


@pytest.mark.parametrize("block, key", [
    ("quiet_hours: '22-07'\n", "quiet_hours"),
    ("quiet_hours: 5\n", "quiet_hours"),
    ("public_url: http://x\n", "public_url"),
    ("public_url: https://x/app\n", "public_url"),
    ("public_url: https://x?a=1\n", "public_url"),
    ("public_url: https://x#f\n", "public_url"),
    ("public_url: https://\n", "public_url"),
    ("public_url: https://x:port\n", "public_url"),
    ("push_subject: dragonos@x\n", "push_subject"),
    ("push_subject: ''\n", "push_subject"),
    ("timezone: Mars/Base\n", "timezone"),
    ("timezone: 3\n", "timezone"),
])
def test_plan5b_keys_rejected(tmp_path, block, key):
    with pytest.raises(ValueError, match=rf"^{key}"):
        cfgmod.load(_write(tmp_path / "config.yml", block))


def test_plan5b_keys_round_trip_and_defaults_not_written(tmp_path):
    plain = tmp_path / "plain.yml"
    cfgmod.save(Config(store=tmp_path / "store"), plain)
    text = plain.read_text(encoding="utf-8")
    for key in ("timezone", "quiet_hours", "public_url", "push_subject"):
        assert f"{key}:" not in text, key
    cfg = Config(store=tmp_path / "store", timezone="Europe/Berlin" if _has_zone() else "",
                 quiet_hours="22:00-07:00", public_url="https://box.example-tailnet.ts.net",
                 push_subject="mailto:owner@example.com")
    path = tmp_path / "config.yml"
    cfgmod.save(cfg, path)
    text = path.read_text(encoding="utf-8")
    assert "quiet_hours:" in text and "push_subject: mailto:owner@example.com\n" in text
    assert "public_url: https://box.example-tailnet.ts.net\n" in text
    assert cfgmod.load(path) == cfg


def test_duplicate_capability_words_collapse(tmp_path):
    cfg = cfgmod.load(_write(tmp_path / "laptop.yml", "capabilities: [browser, browser]\n"))
    assert cfg.capabilities == ["browser"]


# ---- v0.12.0 D10: the owner surface keys (spec G2) ----

OWNER_FIXTURE = Path(__file__).parent / "fixtures" / "example_surface.yml"
SURFACE_KEYS = ("capability_words", "needs_rules", "card_classes", "queue_places", "pickup_names", "skip_names")


def test_surface_defaults(tmp_path):
    cfg = cfgmod.load(_write(tmp_path / "c.yml"))
    s = cfg.surface
    assert s == DEFAULT_SURFACE and s.is_default is True
    assert s.capability_words == ("browser", "desktop") and s.needs_rules == ()
    assert [c for c, _ in s.card_classes] == ["listing", "pricing", "money", "customer", "legal", "identity", "config"]
    assert dict(s.card_classes)["money"] == ("refund", "payment", "pay ", "invoice")
    assert s.queue_places == ("decision-queue.md", "ops/decision-queue.md")
    assert s.pickup_names == ("docs/status.md", "STATUS.md", "docs/STATUS.md", "NEXT.md", "docs/NEXT.md")
    assert s.skip_names == frozenset({"Archive", "node_modules", ".git", "_wt"})
    assert Config(store=Path("s")).surface == DEFAULT_SURFACE


def test_example_surface_loads():
    s = cfgmod.load(OWNER_FIXTURE).surface
    assert s.is_default is False
    assert s.capability_words == ("browser", "owner-browser", "plotter", "desktop", "webhost")
    assert [w for w, _ in s.needs_rules] == ["browser", "plotter", "owner-browser", "desktop"]
    classes = dict(s.card_classes)
    assert len(s.card_classes) == 7
    assert "card reader" in classes["money"] and {"print shop", "storefront"} <= set(classes["listing"])
    assert "house rules" in classes["config"]
    compiled = dict(s.compiled_rules())
    assert compiled["browser"][0].search("open the EDITOR now") and s.compiled_rules() is s.compiled_rules()


@pytest.mark.parametrize("block, key", [
    ("capability_words: [Bad_Word]\n", "capability_words"),
    ("capabilities: [plotter]\n", "capabilities"),
    ("needs_rules: {zebra: ['x']}\n", "needs_rules"),
    ("needs_rules: {browser: ['(']}\n", "needs_rules"),
    ("needs_rules: {browser: []}\n", "needs_rules"),
    ("card_classes: [{class: x}]\n", "card_classes"),
    ("card_classes: [{class: x, words: [a]}, {class: x, words: [b]}]\n", "card_classes"),
    ("queue_places: ['../q.md']\n", "queue_places"),
    ("queue_places: ['/abs/q.md']\n", "queue_places"),
    ("skip_names: ['a/b']\n", "skip_names"),
])
def test_surface_refusals(tmp_path, block, key):
    with pytest.raises(ValueError, match=key):
        cfgmod.load(_write(tmp_path / "c.yml", block))


@pytest.mark.parametrize("cls", ["code", " Code ", "docs"])
def test_card_class_on_voice_ok_refused(tmp_path, cls):
    with pytest.raises(ValueError, match="card_classes"):
        cfgmod.load(_write(tmp_path / "c.yml", f"card_classes: [{{class: '{cls}', words: [x]}}]\n"))


def test_card_class_p_r_accepted(tmp_path):
    cfg = cfgmod.load(_write(tmp_path / "c.yml", "card_classes: [{class: 'P-R', words: [x]}]\n"))
    assert cfg.surface.card_classes == (("p-r", ("x",)),)


def test_surface_save_round_trip(tmp_path):
    plain = cfgmod.load(_write(tmp_path / "c.yml"))
    out = tmp_path / "out.yml"
    cfgmod.save(plain, out)
    saved = out.read_text(encoding="utf-8")
    assert not [k for k in SURFACE_KEYS if k + ":" in saved]
    cfg = cfgmod.load(OWNER_FIXTURE)
    again = tmp_path / "owner.yml"
    cfgmod.save(cfg, again)
    assert cfgmod.load(again).surface == cfg.surface
    # a pre-0.12 file: save(load(x)) is stable and carries no surface key
    sample = Path(__file__).parent.parent / "deploy" / "config.sample.yml"
    src = tmp_path / "sample.yml"
    src.write_text(sample.read_text(encoding="utf-8").replace("/home/dragonos/.dragonos/store",
                                                              (tmp_path / "s").as_posix(), 1),
                   encoding="utf-8", newline="\n")
    first = tmp_path / "first.yml"
    cfgmod.save(cfgmod.load(src), first)
    second = tmp_path / "second.yml"
    cfgmod.save(cfgmod.load(first), second)
    assert first.read_bytes() == second.read_bytes()
    assert not [k for k in SURFACE_KEYS if k + ":" in first.read_text(encoding="utf-8")]


# -- v0.13.0 sessions / claude_home blocks ------------------------------------------------------------
def test_sessions_defaults():
    s = cfgmod.SessionsConfig()
    assert (s.max_live, s.park_minutes, s.laptop_root, s.typed_window_minutes) == (3, 10, None, 60)
    assert (s.rotate_mb, s.rotate_keep, s.done_ring_s, s.watch_grace_s) == (8, 2, 60, 120)
    assert (s.recent_days, s.record_turn_s, s.delta_hz) == (14, 120, 4)
    ch = cfgmod.ClaudeHomeConfig()
    assert (ch.repo, ch.path, ch.skills, ch.skip_skills) == ("", None, None, ("synced",))
    assert (ch.timer_minutes, ch.pull_fresh_s, ch.git_timeout_s) == (10, 60, 30)
    c = Config(store=Path("s"))
    assert c.sessions == s and c.claude_home == ch


def test_sessions_roundtrip_writes_only_changes(tmp_path):
    import yaml
    path = tmp_path / "config.yml"
    cfgmod.save(Config(store=tmp_path / "store", sessions=cfgmod.SessionsConfig(max_live=2)), path)
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert data["sessions"] == {"max_live_sessions": 2}
    assert "claude_home" not in data
    assert cfgmod.load(path).sessions == cfgmod.SessionsConfig(max_live=2)
    cfgmod.save(Config(store=tmp_path / "store"), path)
    assert "\nsessions:" not in path.read_text(encoding="utf-8")


def test_sessions_and_claude_home_full_roundtrip(tmp_path):
    path = tmp_path / "config.yml"
    sc = cfgmod.SessionsConfig(max_live=5, laptop_root=tmp_path / "work", delta_hz=8)
    ch = cfgmod.ClaudeHomeConfig(repo="https://example.invalid/h.git", path=tmp_path / "h",
                                 skills=["a", "b"], skip_skills=("x", "y"), timer_minutes=30)
    cfgmod.save(Config(store=tmp_path / "store", sessions=sc, claude_home=ch), path)
    got = cfgmod.load(path)
    assert got.sessions == sc and got.claude_home == ch


def test_claude_home_path_default(monkeypatch, tmp_path):
    monkeypatch.setattr(cfgmod, "default_lanes_home", _real_default_lanes_home)
    monkeypatch.setenv("DRAGONOS_CONFIG", str(tmp_path / ".dragonos" / "config.yml"))
    assert cfgmod.claude_home_path(cfgmod.ClaudeHomeConfig()).as_posix().endswith(".dragonos/claude-home")
    assert cfgmod.claude_home_path(cfgmod.ClaudeHomeConfig(path=Path("/x/y"))) == Path("/x/y")


@pytest.mark.parametrize("block", [
    "sessions:\n  max_live_sessions: 0\n", "sessions:\n  max_live: 0\n", "sessions:\n  park_minutes: -1\n",
    "sessions:\n  rotate_mb: 0\n", "sessions:\n  delta_hz: true\n", "sessions: 3\n",
    "claude_home:\n  git_timeout_s: 0\n", "claude_home:\n  skills: abc\n",
])
def test_bad_sessions_values_raise(tmp_path, block):
    with pytest.raises(ValueError):
        cfgmod.load(_write(tmp_path / "config.yml", block))


# -- v0.13.2 gate block and sessions.laptop_pat_file ----------------------------------------------------
def test_gate_block_and_shorthand(tmp_path):
    import yaml
    assert Config(store=Path("s")).gate == cfgmod.GateConfig(True, 600, 540)
    base = f"store: {(tmp_path / 'store').as_posix()}\n"
    path = tmp_path / "config.yml"
    path.write_text(base + "gate: false\n", encoding="utf-8")
    assert cfgmod.load(path).gate.enabled is False
    path.write_text(base + "gate:\n  allow_s: 30\n  wait_s: 20\n", encoding="utf-8")
    g = cfgmod.load(path).gate
    assert (g.enabled, g.allow_s, g.wait_s) == (True, 30, 20)
    for bad in ("allow_s: 0", "wait_s: 0", "wait_s: -1", "allow_s: -5"):   # final review M2: bounded
        path.write_text(base + f"gate:\n  {bad}\n", encoding="utf-8")
        with pytest.raises(ValueError):
            cfgmod.load(path)
    path.write_text(base + "gate:\n  bogus: 1\n", encoding="utf-8")
    with pytest.raises(ValueError):
        cfgmod.load(path)
    cfgmod.save(Config(store=tmp_path / "store", gate=cfgmod.GateConfig(enabled=False, wait_s=5)), path)
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["gate"] == {"enabled": False, "wait_s": 5}
    assert cfgmod.load(path).gate == cfgmod.GateConfig(enabled=False, wait_s=5)
    cfgmod.save(Config(store=tmp_path / "store"), path)
    assert "\ngate:" not in path.read_text(encoding="utf-8")


def test_laptop_pat_file_roundtrip(tmp_path):
    path = tmp_path / "config.yml"
    sc = cfgmod.SessionsConfig(laptop_pat_file=tmp_path / "pat.txt")
    cfgmod.save(Config(store=tmp_path / "store", sessions=sc), path)
    assert cfgmod.load(path).sessions.laptop_pat_file == tmp_path / "pat.txt"
    assert cfgmod.SessionsConfig().laptop_pat_file is None


# -- v0.18.0 planner block --------------------------------------------------------------------------------------
def test_planner_block_round_trip(tmp_path):
    """Off by default with active_days 7; an absent block writes nothing (byte for byte); shorthands and the
    block form load; only changed keys are written."""
    import yaml
    assert Config(store=Path("s")).planner == cfgmod.PlannerConfig(False, 7)
    plain = tmp_path / "plain.yml"
    cfgmod.save(Config(store=tmp_path / "store"), plain)
    assert "\nplanner:" not in plain.read_text(encoding="utf-8")
    again = tmp_path / "plain2.yml"
    cfgmod.save(cfgmod.load(plain), again)
    assert again.read_bytes() == plain.read_bytes()
    base = f"store: {(tmp_path / 'store').as_posix()}\n"
    path = tmp_path / "config.yml"
    path.write_text(base + "planner: true\n", encoding="utf-8")
    assert cfgmod.load(path).planner == cfgmod.PlannerConfig(enabled=True)
    path.write_text(base + "planner: false\n", encoding="utf-8")
    assert cfgmod.load(path).planner == cfgmod.PlannerConfig()
    path.write_text(base + "planner:\n  enabled: true\n  active_days: 3\n", encoding="utf-8")
    cfg = cfgmod.load(path)
    assert cfg.planner == cfgmod.PlannerConfig(enabled=True, active_days=3)
    out = tmp_path / "out.yml"
    cfgmod.save(cfg, out)
    assert yaml.safe_load(out.read_text(encoding="utf-8"))["planner"] == {"enabled": True, "active_days": 3}
    assert cfgmod.load(out) == cfg
    cfgmod.save(Config(store=tmp_path / "store", planner=cfgmod.PlannerConfig(enabled=True)), out)
    assert yaml.safe_load(out.read_text(encoding="utf-8"))["planner"] == {"enabled": True}


@pytest.mark.parametrize("block", [
    "planner:\n  active_days: 0\n", "planner:\n  active_days: -1\n", "planner:\n  active_days: true\n",
    "planner:\n  active_days: 366\n", "planner:\n  active_days: 7.5\n",
    "planner:\n  enabled: yes please\n", "planner:\n  bogus: 1\n", "planner: 3\n",
])
def test_bad_planner_values_raise(tmp_path, block):
    with pytest.raises(ValueError):
        cfgmod.load(_write(tmp_path / "config.yml", block))


# -- v0.18.0 waker.proactive and hubs blocks ---------------------------------------------------------------------
def test_proactive_and_hubs_blocks_round_trip(tmp_path):
    """Off by default with the proposed numbers; absent blocks write nothing (byte for byte); only changed keys are
    written; 0 turns a part off."""
    import yaml
    d = Config(store=Path("s"))
    assert d.waker.proactive == cfgmod.ProactiveConfig(False, "06:30", 7, 5, False, 2)
    assert d.hubs == cfgmod.HubsConfig({}, 5, None)
    plain = tmp_path / "plain.yml"
    cfgmod.save(Config(store=tmp_path / "store"), plain)
    text = plain.read_text(encoding="utf-8")
    assert "\n  proactive:" not in text and "\nwaker:" not in text and "\nhubs:" not in text
    again = tmp_path / "plain2.yml"
    cfgmod.save(cfgmod.load(plain), again)
    assert again.read_bytes() == plain.read_bytes()
    path = _write(tmp_path / "config.yml",
                  "waker:\n  enabled: true\n  proactive:\n    enabled: true\n    auto_answer: true\n"
                  "    stale_card_days: 0\n    check_at: '06:10'\n"
                  "hubs:\n  import_minutes: 0\n  inbox_dir: /srv/inbox\n"
                  "  map:\n    nova: {projects: [nova], repos: [o/nova-app]}\n    ops: {repos: [o/ops]}\n")
    cfg = cfgmod.load(path)
    assert cfg.waker.proactive == cfgmod.ProactiveConfig(enabled=True, check_at="06:10", stale_card_days=0,
                                                         auto_answer=True)
    assert cfg.hubs.map == {"nova": cfgmod.HubMap(("nova",), ("o/nova-app",)), "ops": cfgmod.HubMap((), ("o/ops",))}
    assert cfg.hubs.import_minutes == 0 and cfg.hubs.inbox_dir == Path("/srv/inbox")
    out = tmp_path / "out.yml"
    cfgmod.save(cfg, out)
    data = yaml.safe_load(out.read_text(encoding="utf-8"))
    assert data["waker"]["proactive"] == {"enabled": True, "check_at": "06:10", "auto_answer": True,
                                          "stale_card_days": 0}
    assert data["hubs"] == {"import_minutes": 0, "inbox_dir": "/srv/inbox",
                            "map": {"nova": {"projects": ["nova"], "repos": ["o/nova-app"]},
                                    "ops": {"repos": ["o/ops"]}}}
    assert cfgmod.load(out) == cfg
    path.write_text(f"store: {(tmp_path / 'store').as_posix()}\nwaker:\n  proactive: true\n", encoding="utf-8")
    assert cfgmod.load(path).waker.proactive == cfgmod.ProactiveConfig(enabled=True)


def test_hubs_phase9_keys_round_trip(tmp_path):
    """Hubs Phase 9: hubs.cards, hubs.worker_refs and hubs.login_file are off by default, absent from a saved config
    unless set, and only the changed keys are written."""
    import yaml
    d = Config(store=Path("s")).hubs
    assert d.cards == cfgmod.HubCardsConfig(False, 6, 20, 10)
    assert d.worker_refs is False and d.login_file is None
    plain = tmp_path / "plain.yml"
    cfgmod.save(Config(store=tmp_path / "store", hubs=cfgmod.HubsConfig(
        map={"nova": cfgmod.HubMap(("nova",), ())})), plain)
    text = plain.read_text(encoding="utf-8")
    assert "cards" not in text and "worker_refs" not in text and "login_file" not in text
    again = tmp_path / "plain2.yml"
    cfgmod.save(cfgmod.load(plain), again)
    assert again.read_bytes() == plain.read_bytes()
    path = _write(tmp_path / "config.yml", "hubs:\n  cards: {enabled: true, per_day: 4}\n  worker_refs: true\n"
                                           "  login_file: /var/lib/dragonos-hubs/login.json\n")
    cfg = cfgmod.load(path)
    assert cfg.hubs.cards == cfgmod.HubCardsConfig(enabled=True, per_day=4)
    assert cfg.hubs.worker_refs is True and cfg.hubs.login_file == Path("/var/lib/dragonos-hubs/login.json")
    out = tmp_path / "out.yml"
    cfgmod.save(cfg, out)
    data = yaml.safe_load(out.read_text(encoding="utf-8"))
    assert data["hubs"] == {"cards": {"enabled": True, "per_day": 4}, "worker_refs": True,
                            "login_file": "/var/lib/dragonos-hubs/login.json"}
    assert cfgmod.load(out) == cfg
    assert cfgmod.load(_write(tmp_path / "t.yml", "hubs:\n  cards: true\n")).hubs.cards.enabled is True


@pytest.mark.parametrize("block", [
    "hubs:\n  cards: 3\n", "hubs:\n  cards: {bogus: 1}\n", "hubs:\n  cards: {per_hour: 0}\n",
    "hubs:\n  cards: {max_open: true}\n", "hubs:\n  cards: {enabled: yes please}\n",
    "hubs:\n  worker_refs: 1\n", "hubs:\n  login_file: ''\n",
])
def test_bad_hubs_phase9_values_raise(tmp_path, block):
    with pytest.raises(ValueError):
        cfgmod.load(_write(tmp_path / "config.yml", block))


def test_hub_of_and_hub_repos(tmp_path):
    cfg = Config(store=tmp_path, adapters=[AdapterSpec("dragonos.adapters.github", options={
        "repos": ["o/nova-app", "o/site", "o/other"], "token_file": "t",
        "project_map": {"o/site": "nova", "o/other": "other"}})])
    cfg.hubs = cfgmod.HubsConfig(map={"nova": cfgmod.HubMap(("nova",), ("O/Nova-App",))})
    assert cfgmod.hub_of(cfg, "nova", None) == "nova"
    assert cfgmod.hub_of(cfg, None, "o/nova-app") == "nova"
    assert cfgmod.hub_of(cfg, None, "o/site") == "nova"        # through the adapter's project_map
    assert cfgmod.hub_of(cfg, "other", "o/other") is None
    assert cfgmod.hub_repos(cfg) == {"o/nova-app", "o/site"}
    assert cfgmod.hubs_inbox_dir(cfg) == Path("/var/lib/dragonos-hubs/inbox")


@pytest.mark.parametrize("block", [
    "waker:\n  proactive:\n    stale_project_days: -1\n", "waker:\n  proactive:\n    stale_card_days: true\n",
    "waker:\n  proactive:\n    hub_event_wakes_per_hour: 1.5\n", "waker:\n  proactive:\n    check_at: '6:30'\n",
    "waker:\n  proactive:\n    auto_answer: yes please\n", "waker:\n  proactive:\n    bogus: 1\n",
    "waker:\n  proactive: 3\n",
    "hubs: 3\n", "hubs:\n  bogus: 1\n", "hubs:\n  import_minutes: -5\n", "hubs:\n  map: [a]\n",
    "hubs:\n  map:\n    Bad Slug: {projects: [a]}\n", "hubs:\n  map:\n    a: {}\n",
    "hubs:\n  map:\n    a: {repos: [not-a-repo]}\n", "hubs:\n  map:\n    a: {projects: [x]}\n    b: {projects: [x]}\n",
    "hubs:\n  map:\n    a: {projects: [x], extra: 1}\n",
])
def test_bad_proactive_and_hubs_values_raise(tmp_path, block):
    with pytest.raises(ValueError):
        cfgmod.load(_write(tmp_path / "config.yml", block))


def test_planner_active_days_range_names_the_fix(tmp_path):
    with pytest.raises(ValueError, match=r"from 1 to 365 \(fix: set it to 7"):
        cfgmod.load(_write(tmp_path / "config.yml", "planner:\n  active_days: 400\n"))
    path = _write(tmp_path / "ok.yml", "planner:\n  active_days: 365\n")
    assert cfgmod.load(path).planner.active_days == 365


def test_proactive_daily_cap_retention_and_last_check_time(tmp_path):
    import yaml
    path = _write(tmp_path / "config.yml", "waker:\n  proactive:\n    hub_event_wakes_per_day: 3\n    check_at: '23:50'\n"
                                           "hubs:\n  retention_days: 0\n")
    cfg = cfgmod.load(path)
    assert cfg.waker.proactive.hub_event_wakes_per_day == 3 and cfg.waker.proactive.check_at == "23:50"
    assert cfg.hubs.retention_days == 0 and Config(store=Path("s")).hubs.retention_days == 30
    assert Config(store=Path("s")).waker.proactive.hub_event_wakes_per_day == 12
    out = tmp_path / "out.yml"
    cfgmod.save(cfg, out)
    data = yaml.safe_load(out.read_text(encoding="utf-8"))
    assert data["hubs"] == {"retention_days": 0} and data["waker"]["proactive"]["hub_event_wakes_per_day"] == 3
    for bad in ("23:51", "23:59"):
        with pytest.raises(ValueError, match="23:50"):
            cfgmod.load(_write(tmp_path / "bad.yml", f"waker:\n  proactive:\n    check_at: '{bad}'\n"))


def test_queue_surface_adds_words_only_while_proactive_is_on(tmp_path):
    """v0.18.0: off, the import's table is the configured one exactly; on, release, customer-text and more money words
    are merged into it (an owner's table keeps its classes, order and words)."""
    cfg = cfgmod.load(_write(tmp_path / "c.yml"))
    assert cfgmod.queue_surface(cfg) is cfg.surface
    cfg.waker = cfgmod.WakerConfig(proactive=cfgmod.ProactiveConfig(enabled=True))
    merged = cfgmod.queue_surface(cfg).card_classes
    assert [c for c, _ in merged] == ["listing", "pricing", "money", "customer", "legal", "identity", "config",
                                      "release", "customer-text"]
    assert dict(merged)["money"][:4] == ("refund", "payment", "pay ", "invoice") and "$" in dict(merged)["money"]
    assert cfg.surface == DEFAULT_SURFACE                    # the config itself is untouched (round trip)
    own = cfgmod.load(_write(tmp_path / "o.yml", "card_classes:\n  - {class: money, words: [zorkmid]}\n"
                                                 "  - {class: release, words: [launch]}\n"))
    own.waker = cfg.waker
    table = cfgmod.queue_surface(own).card_classes
    assert table[0] == ("money", ("zorkmid", "refund", "payment", "pay ", "invoice", "purchase", "buy ",
                                  "company card", "credit card", "subscription", "$"))
    assert table[1][0] == "release" and table[1][1][0] == "launch" and "deploy" in table[1][1]
    assert table[2][0] == "customer-text" and len(table) == 3
