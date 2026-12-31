"""Owner config: store location, project roots, known queues, desk address, lane host and budget, owner adapters."""
from __future__ import annotations

import os
import re
from dataclasses import asdict, dataclass, field, fields, replace
from functools import lru_cache
from pathlib import Path, PurePosixPath, PureWindowsPath
from urllib.parse import urlsplit

import yaml

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8780
DEFAULT_HOST_ROLE = "laptop"
DEFAULT_LANE_HOSTS = ("laptop", "vps")
DEFAULT_MAX_LANES = 3
DEFAULT_IDLE_MINUTES = 15
DEFAULT_DAILY_STARTS = 15
DEFAULT_ORCHESTRATOR = True
DEFAULT_TICK_MINUTES = 20
DEFAULT_BRIEF_HOUR = 7
DEFAULT_IDLE_TICKS = 3
DEFAULT_TICK_CEILING = 48   # orchestrator ticks per local day
DEFAULT_SWEEP_SECONDS = 5   # serve imports owner edits of items/*.md this often
DEFAULT_BACKUP_KEEP = 7     # daily store backups kept
DEFAULT_ALERT_EXPIRE_DAYS = 7   # serve drops a needs-owner alert not re-raised this long; 0 = never
DEFAULT_CARD_MAX_AGE_DAYS = 7   # serve drops a waker card with no refs unchanged this long; 0 = never
DEFAULT_FETCH_TIMEOUT = 60  # seconds an adapter's fetch may run before it counts as failed
DEFAULT_PUSH_SUBJECT = "mailto:dragonos@localhost"   # the VAPID "sub" claim push services may contact


def default_config_path() -> Path:
    env = os.environ.get("DRAGONOS_CONFIG")
    return Path(env) if env else Path.home() / ".dragonos" / "config.yml"


def config_dir() -> Path:
    """The config directory: ``DRAGONOS_CONFIG``'s folder, else ``~/.dragonos``. devices.yml, passcode.json and
    the bridge's token and daemon secret live here, never in the store."""
    return default_config_path().parent


def default_store_path() -> Path:
    return Path.home() / ".dragonos" / "store"


def default_lanes_home() -> Path:
    """Where lane worktrees live when neither ``lanes_dir`` nor ``repos_dir`` is set (the laptop):
    ``<config_dir>/lanes``."""
    return config_dir() / "lanes"


QUIET_HOURS_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)-([01]\d|2[0-3]):([0-5]\d)$")


def in_quiet_hours(spec: str, hour: int, minute: int) -> bool:
    """True if local time ``hour:minute`` is inside ``spec`` ("HH:MM-HH:MM", start inclusive, end exclusive,
    wrapping midnight when start > end). "" (or start == end) is never quiet."""
    m = QUIET_HOURS_RE.match(spec or "")
    if not m:
        return False
    start, end, now = int(m[1]) * 60 + int(m[2]), int(m[3]) * 60 + int(m[4]), hour * 60 + minute
    if start == end:
        return False
    return start <= now < end if start < end else (now >= start or now < end)


@dataclass
class VoiceConfig:
    """The ``voice:`` block: the TV's spoken side (dragonos/voice). Piper speaks when both paths are set and
    exist; otherwise the TV is captions only. ``whisper_model`` needs the ``voice`` extra."""
    phrase: str = "ship it"           # the confirmation phrase the chips show
    idle_s: float = 60.0              # seconds before an idle screen goes black
    idle_reading_s: float = 180.0     # ... while an owner session shows a pending question
    open_recap: bool = True           # say what is waiting when a session opens
    quiet_hours: str = ""             # local "HH:MM-HH:MM" (may wrap midnight); "" = off
    tts: bool = True
    piper_binary: str = ""
    piper_voice: str = ""
    piper_speaker: int | None = None
    voice_pitch: float = 1.0          # <1 lowers the voice (sample-rate trick, see PiperSpeaker)
    voice_tempo: float = 1.0          # overall duration factor (piper length_scale sense): <1 is faster
    whisper_model: str = ""           # e.g. "small"; "" = no speech-to-text
    mcp_tools: list[str] = field(default_factory=list)   # exact MCP tool names allowable by voice
    deny_tools: list[str] = field(default_factory=list)  # tool names never allowable by voice (lanes)
    talk: bool = True                 # free words on the TV talk the item over with claude (4c)
    talk_model: str = "haiku"         # the talk's --model


def _number(v: object) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _load_voice(raw: object) -> VoiceConfig:
    """The ``voice:`` mapping as a VoiceConfig; a bad value is a ValueError naming ``voice.<key>``."""
    if raw is None:
        return VoiceConfig()
    if not isinstance(raw, dict):
        raise ValueError("voice must be a mapping")
    known = {f.name for f in fields(VoiceConfig)}
    unknown = sorted(str(k) for k in raw if k not in known)
    if unknown:
        raise ValueError(f"voice: unknown key(s) {', '.join(unknown)}")
    v = VoiceConfig(**raw)
    for key in ("phrase", "piper_binary", "piper_voice", "whisper_model"):
        if not isinstance(getattr(v, key), str):
            raise ValueError(f"voice.{key} must be a string")
    if v.whisper_model.strip().lower() == "none":
        v.whisper_model = "none"
    if not v.phrase.strip():
        raise ValueError("voice.phrase must not be empty")
    if not isinstance(v.quiet_hours, str) or (v.quiet_hours and not QUIET_HOURS_RE.match(v.quiet_hours)):
        raise ValueError('voice.quiet_hours must be "" or a local-time window like "22:30-07:00"')
    for key in ("idle_s", "idle_reading_s", "voice_pitch", "voice_tempo"):
        if not _number(getattr(v, key)) or not getattr(v, key) > 0:
            raise ValueError(f"voice.{key} must be a positive number")
        setattr(v, key, float(getattr(v, key)))
    for key in ("open_recap", "tts", "talk"):
        if not isinstance(getattr(v, key), bool):
            raise ValueError(f"voice.{key} must be true or false")
    for key in ("mcp_tools", "deny_tools"):
        val = getattr(v, key)
        if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
            raise ValueError(f"voice.{key} must be a list of strings")
        setattr(v, key, list(val))
    if not isinstance(v.talk_model, str) or not v.talk_model.strip() or v.talk_model.startswith("-"):
        raise ValueError("voice.talk_model must be a non-empty string (not starting with '-')")
    spk = v.piper_speaker
    if spk is not None and (not isinstance(spk, int) or isinstance(spk, bool) or spk < 0):
        raise ValueError("voice.piper_speaker must be a non-negative integer or null")
    return v


MODULE_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*")


@dataclass
class AdapterSpec:
    """One ``adapters:`` entry: an owner adapter module (``dragonos.adapters.plugin``), the folder to import
    it from (``path``, put on ``sys.path`` when set) and its ``options`` (handed to the module as is)."""
    module: str
    path: str | None = None
    options: dict = field(default_factory=dict)


def _load_adapters(raw: object) -> list[AdapterSpec]:
    """The ``adapters:`` list: each entry a module name or a mapping with ``module`` (required), ``path``
    and ``options``; a bad entry is a ValueError naming ``adapters[<i>]``."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("adapters must be a list of module names or mappings")
    specs = []
    for i, entry in enumerate(raw):
        if isinstance(entry, str):
            entry = {"module": entry}
        if not isinstance(entry, dict):
            raise ValueError(f"adapters[{i}]: must be a module name or a mapping with 'module'")
        unknown = sorted(str(k) for k in entry if k not in ("module", "path", "options"))
        if unknown:
            raise ValueError(f"adapters[{i}]: unknown key(s) {', '.join(unknown)}")
        module, path, options = entry.get("module"), entry.get("path"), entry.get("options")
        if not isinstance(module, str) or not MODULE_RE.fullmatch(module):
            raise ValueError(f"adapters[{i}]: module must be a dotted module name, got {module!r}")
        if path is not None and (not isinstance(path, str) or not path.strip()):
            raise ValueError(f"adapters[{i}]: path must be a non-empty string")
        if options is not None and not isinstance(options, dict):
            raise ValueError(f"adapters[{i}]: options must be a mapping")
        specs.append(AdapterSpec(module, path, dict(options or {})))
    return specs


def _dump_adapter(spec: AdapterSpec) -> dict:
    data: dict = {"module": spec.module}
    if spec.path is not None:
        data["path"] = spec.path
    if spec.options:
        data["options"] = dict(spec.options)
    return data


@dataclass(frozen=True)
class BriefPublish:
    """The ``brief_publish:`` block: where the redacted morning brief is pushed. ``repo_path`` is a dedicated
    clone, ``branch`` the branch it pushes to, ``path`` the folder inside the repo (relative, no ``..``)."""
    repo_path: Path
    branch: str
    path: str


BRIEF_PUBLISH_KEYS = ("repo_path", "branch", "path")


def _brief_card(data: dict) -> bool:
    """``brief_card`` (v0.14.1): true files the Morning brief card at ``brief_hour``; absent = false."""
    value = data.get("brief_card", False)
    if not isinstance(value, bool):
        raise ValueError("brief_card must be true or false")
    return value


def _load_brief_publish(raw: object) -> BriefPublish | None:
    """``brief_publish``: absent = off; otherwise all three keys, non-empty strings; a bad value is a
    ValueError naming ``brief_publish``."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("brief_publish must be a mapping with repo_path, branch and path")
    unknown = sorted(str(k) for k in raw if k not in BRIEF_PUBLISH_KEYS)
    if unknown:
        raise ValueError(f"brief_publish: unknown key(s) {', '.join(unknown)}")
    for key in BRIEF_PUBLISH_KEYS:
        val = raw.get(key)
        if not isinstance(val, str) or not val.strip():
            raise ValueError(f"brief_publish.{key} must be a non-empty string")
    sub = raw["path"].strip().strip("/")
    if (not sub or sub.startswith("\\") or PurePosixPath(sub).is_absolute()
            or PureWindowsPath(sub).drive or PureWindowsPath(sub).is_absolute()):
        raise ValueError("brief_publish.path must be a relative folder inside the repo")
    if ".." in re.split(r"[/\\]", sub):
        raise ValueError("brief_publish.path must not contain '..'")
    return BriefPublish(Path(raw["repo_path"]).expanduser(), raw["branch"], sub)


def _fetch_timeout(data: dict) -> int:
    val = data.get("fetch_timeout", DEFAULT_FETCH_TIMEOUT)
    if not isinstance(val, int) or isinstance(val, bool) or val <= 0:
        raise ValueError("fetch_timeout must be a positive integer (seconds)")
    return val


DEFAULT_RUBRIC_RETRIES = 1


def _usage_ceiling_day(data: dict) -> float:
    """v0.12.0 D6: the host default usage ceiling per project per local day (API-equivalent USD);
    0 = off."""
    val = data.get("usage_ceiling_day", 0.0)
    if isinstance(val, bool) or not isinstance(val, (int, float)) or val != val \
            or val in (float("inf"), float("-inf")):
        raise ValueError("usage_ceiling_day must be a number (API-equivalent USD per day; 0 = off)")
    if val < 0:
        raise ValueError("usage_ceiling_day must be >= 0")
    return float(val)


def _alert_expire_days(data: dict) -> int:
    """days a needs-owner alert lives without being re-raised (``alerts.expire``); 0 = off."""
    val = data.get("alert_expire_days", DEFAULT_ALERT_EXPIRE_DAYS)
    if not isinstance(val, int) or isinstance(val, bool) or val < 0:
        raise ValueError("alert_expire_days must be an integer >= 0 (0 = off)")
    return val


def _rubric_retries(data: dict) -> int:
    """v0.12.0 D3: extra turns a lane gets when it says Done: with rubric criteria open; 0 = off."""
    val = data.get("rubric_retries", DEFAULT_RUBRIC_RETRIES)
    if not isinstance(val, int) or isinstance(val, bool):
        raise ValueError("rubric_retries must be an integer")
    if val < 0:
        raise ValueError("rubric_retries must be >= 0")
    return val


@dataclass(frozen=True)
class Surface:
    """The owner's vocabulary (spec G2): capability words, regexes that parse needs from text, the ordered card
    classes, queue/pickup file names and skipped folder names. The generic defaults carry no owner product word."""
    capability_words: tuple[str, ...]
    needs_rules: tuple[tuple[str, tuple[str, ...]], ...]      # (word, regex sources), config order
    card_classes: tuple[tuple[str, tuple[str, ...]], ...]     # (class, words), first match wins
    queue_places: tuple[str, ...]
    pickup_names: tuple[str, ...]
    skip_names: frozenset[str]
    is_default: bool

    def compiled_rules(self) -> tuple[tuple[str, tuple[re.Pattern, ...]], ...]:
        return _compile_rules(self.needs_rules)


@lru_cache(maxsize=64)
def _compile_rules(rules: tuple[tuple[str, tuple[str, ...]], ...]) -> tuple[tuple[str, tuple[re.Pattern, ...]], ...]:
    return tuple((w, tuple(re.compile(r, re.IGNORECASE) for r in srcs)) for w, srcs in rules)


DEFAULT_SURFACE = Surface(
    capability_words=("browser", "desktop"),
    needs_rules=(),
    card_classes=(
        ("listing", ("listing", "submit", "publish", "go-live")),
        ("pricing", ("price", "pricing")),
        ("money", ("refund", "payment", "pay ", "invoice")),
        ("customer", ("customer",)),
        ("legal", ("legal", "contract", "signature", "sign ")),
        ("identity", ("identity", "credential", "password")),
        ("config", ("config", "connector")),
    ),
    queue_places=("decision-queue.md", "ops/decision-queue.md"),
    pickup_names=("docs/status.md", "STATUS.md", "docs/STATUS.md", "NEXT.md", "docs/NEXT.md"),
    skip_names=frozenset({"Archive", "node_modules", ".git", "_wt"}),
    is_default=True,
)

# v0.18.0: card-class words added to the queue import's table while ``waker.proactive.enabled`` (``queue_surface``):
# merged into whatever table is in force (the default or the owner's ``card_classes``), never replacing it.
PROACTIVE_CLASS_WORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("release", ("release", "deploy", "ship v", "ship to", "rollout", "roll out")),
    ("money", ("refund", "payment", "pay ", "invoice", "purchase", "buy ", "company card", "credit card",
               "subscription", "$")),
    ("customer-text", ("email the", "email to", "apology", "reply to", "newsletter", "announcement",
                       "send the drafted", "send the reply")),
)


def merge_class_words(classes: tuple[tuple[str, tuple[str, ...]], ...],
                      extra: tuple[tuple[str, tuple[str, ...]], ...] = PROACTIVE_CLASS_WORDS
                      ) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """``classes`` with ``extra``'s words added: a class already there keeps its place and gains the words it lacks;
    a new class goes last. Nothing is removed or reordered."""
    out = [(name, tuple(words)) for name, words in classes]
    for name, words in extra:
        at = next((i for i, (n, _) in enumerate(out) if n == name), None)
        if at is None:
            out.append((name, tuple(words)))
        else:
            have = out[at][1]
            out[at] = (name, have + tuple(w for w in words if w not in have))
    return tuple(out)


SURFACE_KEYS = ("capability_words", "needs_rules", "card_classes", "queue_places", "pickup_names", "skip_names")
WORD_RE = re.compile(r"^[a-z][a-z0-9-]{1,23}$")


def _word(val: object, where: str) -> str:
    if not isinstance(val, str) or not WORD_RE.match(val):
        raise ValueError(f"{where}: '{val}' must match ^[a-z][a-z0-9-]{{1,23}}$")
    return val


def _rel_paths(data: dict, key: str, default: tuple[str, ...]) -> tuple[str, ...]:
    if data.get(key) is None:
        return default
    raw = data[key]
    if not isinstance(raw, list) or not raw or not all(isinstance(x, str) and x.strip() for x in raw):
        raise ValueError(f"{key} must be a non-empty list of relative paths")
    for x in raw:
        if ("\\" in x or x.startswith("/") or PureWindowsPath(x).drive or ".." in x.split("/")):
            raise ValueError(f"{key}: '{x}' must be a relative POSIX path without '..'")
    return tuple(raw)


def _surface(data: dict) -> Surface:
    """The G2 keys of a loaded mapping as a Surface; a bad value is a ValueError naming the key."""
    from dragonos.cards import _canonical_class, voice_class_ok
    d = DEFAULT_SURFACE
    words = d.capability_words
    if data.get("capability_words") is not None:
        raw = data["capability_words"]
        if not isinstance(raw, list) or not raw:
            raise ValueError("capability_words must be a non-empty list of words")
        words = tuple(dict.fromkeys(_word(w, "capability_words") for w in raw))
    rules = d.needs_rules
    if data.get("needs_rules") is not None:
        raw = data["needs_rules"]
        if not isinstance(raw, dict):
            raise ValueError("needs_rules must be a mapping of capability word to regex list")
        out = []
        for w, srcs in raw.items():
            if w not in words:
                raise ValueError(f"needs_rules: '{w}' is not in capability_words")
            if not isinstance(srcs, list) or not srcs or not all(isinstance(x, str) and x for x in srcs):
                raise ValueError(f"needs_rules.{w} must be a non-empty list of regexes")
            for x in srcs:
                try:
                    re.compile(x, re.IGNORECASE)
                except re.error as e:
                    raise ValueError(f"needs_rules.{w}: bad regex '{x}': {e}") from None
            out.append((w, tuple(srcs)))
        rules = tuple(out)
    classes = d.card_classes
    if data.get("card_classes") is not None:
        raw = data["card_classes"]
        if not isinstance(raw, list) or not raw:
            raise ValueError("card_classes must be a non-empty list of {class, words}")
        out, seen = [], set()
        for i, entry in enumerate(raw):
            if (not isinstance(entry, dict) or set(entry) != {"class", "words"}):
                raise ValueError(f"card_classes[{i}]: must be a mapping with 'class' and 'words'")
            raw_cls, ws = entry["class"], entry["words"]
            if not isinstance(raw_cls, str):
                raise ValueError(f"card_classes[{i}].class must be a string")
            cls = _word(_canonical_class(raw_cls), f"card_classes[{i}].class")   # canonical slug, as cards.py keys it
            if voice_class_ok(cls):
                raise ValueError(f"card_classes[{i}].class: '{cls}' is voice-approvable, a config cannot gate it")
            if cls in seen:
                raise ValueError(f"card_classes[{i}].class: '{cls}' is listed twice")
            seen.add(cls)
            if (not isinstance(ws, list) or not ws
                    or not all(isinstance(x, str) and x.strip() and x == x.lower() for x in ws)):
                raise ValueError(f"card_classes[{i}].words must be a non-empty list of lowercase strings")
            out.append((cls, tuple(ws)))
        classes = tuple(out)
    skip = d.skip_names
    if data.get("skip_names") is not None:
        raw = data["skip_names"]
        if (not isinstance(raw, list) or not raw
                or not all(isinstance(x, str) and x.strip() and "/" not in x and "\\" not in x for x in raw)):
            raise ValueError("skip_names must be a non-empty list of bare names without '/'")
        skip = frozenset(raw)
    s = Surface(words, rules, classes, _rel_paths(data, "queue_places", d.queue_places),
                _rel_paths(data, "pickup_names", d.pickup_names), skip, False)
    return d if replace(s, is_default=True) == d else s


@dataclass
class SessionsConfig:
    """The ``sessions:`` block (v0.13.0): owner-driven Claude Code sessions. YAML ``max_live_sessions`` is ``max_live``."""
    max_live: int = 3                 # live sessions per host before the oldest idle one parks
    park_minutes: int = 10            # idle minutes before a session parks (process closed)
    laptop_root: Path | None = None   # where laptop sessions may open folders; None = the project roots
    typed_window_minutes: int = 60    # minutes a typed answer to a card stays valid
    rotate_mb: int = 8                # transcript.jsonl rotates past this size
    rotate_keep: int = 2              # rotated transcript files kept
    done_ring_s: int = 60             # seconds a finished turn rings
    watch_grace_s: int = 120          # seconds a watched session keeps the phone quiet
    recent_days: int = 14             # closed sessions listed for this many days
    record_turn_s: int = 120          # seconds the record turn may take
    delta_hz: int = 4                 # streamed text deltas per second at most
    laptop_pat_file: Path | None = None   # v0.13.2 (V-3): a fine-grained PAT file; laptop sessions get it as GH_TOKEN


@dataclass
class GateConfig:
    """The ``gate:`` block (v0.13.2): the git/gh shims. YAML ``gate: false`` is shorthand for ``enabled: false``."""
    enabled: bool = True
    allow_s: int = 600                # seconds an allowed gate request stays good (one-shot per approval)
    wait_s: int = 540                 # seconds a shim waits on the owner's card


@dataclass
class ClaudeHomeConfig:
    """The ``claude_home:`` block (v0.13.0): the owner's Claude home repo a box session pulls before its first turn."""
    repo: str = ""                    # clone URL; "" = no Claude home
    path: Path | None = None          # None = default_lanes_home().parent / "claude-home"
    skills: list[str] | None = None   # None = every folder under ~/.claude/skills not in skip_skills
    skip_skills: tuple[str, ...] = ("synced",)
    timer_minutes: int = 10           # how often the home is pulled
    pull_fresh_s: int = 60            # a pull newer than this is fresh enough
    git_timeout_s: int = 30           # one git call's limit
    start_wait_s: int = 10            # harden H5 (L7-3): a session's first turn waits at most this on the pull


def claude_home_path(ch: ClaudeHomeConfig) -> Path:
    return ch.path if ch.path is not None else default_lanes_home().parent / "claude-home"


def _int_block(raw: dict, where: str, names: dict[str, str]) -> dict:
    """The integer keys of a block: ``names`` maps field -> yaml key; a value below 1 raises."""
    out = {}
    for fname, ykey in names.items():
        if ykey not in raw:
            continue
        v = raw[ykey]
        if not isinstance(v, int) or isinstance(v, bool) or v < 1:
            raise ValueError(f"{where}.{ykey} must be an integer >= 1")
        out[fname] = v
    return out


def _block(raw: object, where: str, known: set[str]) -> dict:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"{where} must be a mapping")
    unknown = sorted(str(k) for k in raw if k not in known)
    if unknown:
        raise ValueError(f"{where}: unknown key(s) {', '.join(unknown)}")
    return raw


_SESSION_INTS = ("max_live", "park_minutes", "typed_window_minutes", "rotate_mb", "rotate_keep",
                 "done_ring_s", "watch_grace_s", "recent_days", "record_turn_s", "delta_hz")


def _yaml_session_key(name: str) -> str:
    return "max_live_sessions" if name == "max_live" else name


def _load_sessions(raw: object) -> SessionsConfig:
    known = {_yaml_session_key(n) for n in _SESSION_INTS} | {"laptop_root", "laptop_pat_file"}
    raw = _block(raw, "sessions", known)
    kw = _int_block(raw, "sessions", {n: _yaml_session_key(n) for n in _SESSION_INTS})
    if raw.get("laptop_root") is not None:
        if not isinstance(raw["laptop_root"], str) or not raw["laptop_root"].strip():
            raise ValueError("sessions.laptop_root must be a path string")
        kw["laptop_root"] = Path(raw["laptop_root"])
    if raw.get("laptop_pat_file") is not None:
        if not isinstance(raw["laptop_pat_file"], str) or not raw["laptop_pat_file"].strip():
            raise ValueError("sessions.laptop_pat_file must be a path string")
        kw["laptop_pat_file"] = Path(raw["laptop_pat_file"])
    return SessionsConfig(**kw)


def _load_gate(raw: object) -> GateConfig:
    if raw is False:   # V-13: `gate: false`
        return GateConfig(enabled=False)
    if raw is True:
        return GateConfig()
    raw = _block(raw, "gate", {"enabled", "allow_s", "wait_s"})
    kw = _int_block(raw, "gate", {"allow_s": "allow_s", "wait_s": "wait_s"})
    if "enabled" in raw:
        if not isinstance(raw["enabled"], bool):
            raise ValueError("gate.enabled must be true or false")
        kw["enabled"] = raw["enabled"]
    return GateConfig(**kw)


def _dump_gate(g: GateConfig) -> dict:
    d, out = GateConfig(), {}
    for n in ("enabled", "allow_s", "wait_s"):
        if getattr(g, n) != getattr(d, n):
            out[n] = getattr(g, n)
    return out


def _load_claude_home(raw: object) -> ClaudeHomeConfig:
    known = {"repo", "path", "skills", "skip_skills", "timer_minutes", "pull_fresh_s", "git_timeout_s",
             "start_wait_s"}
    raw = _block(raw, "claude_home", known)
    kw = _int_block(raw, "claude_home",
                    {n: n for n in ("timer_minutes", "pull_fresh_s", "git_timeout_s", "start_wait_s")})
    if "repo" in raw:
        if not isinstance(raw["repo"], str):
            raise ValueError("claude_home.repo must be a string")
        kw["repo"] = raw["repo"]
    if raw.get("path") is not None:
        if not isinstance(raw["path"], str) or not raw["path"].strip():
            raise ValueError("claude_home.path must be a path string")
        kw["path"] = Path(raw["path"])
    for key in ("skills", "skip_skills"):
        val = raw.get(key)
        if val is None:
            continue
        if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
            raise ValueError(f"claude_home.{key} must be a list of strings")
        kw[key] = list(val) if key == "skills" else tuple(val)
    return ClaudeHomeConfig(**kw)


@dataclass
class ProjectWorkConfig:
    """``waker.work.projects.<slug>`` (v0.17.0): an answer-triggered work run for ONE project. When the owner answers
    an item of that project (or of one of ``sources``) with an option in ``on_answers``, the waker queues a run
    (no triage involved). The run works on a copy of the project tree in ``waker.work.sandbox_dir`` as
    ``waker.work.user``; the launcher copies back only the files matching ``paths``, commits them and merges them
    into the clone's branch ``base`` (never a push: the project's adapter pushes, as it does for answers)."""
    prompt: Path                                   # the run's instructions (an absolute file; trusted, root-owned)
    paths: tuple[str, ...]                         # repo-relative globs the run may change (``*`` one level, ``**`` any)
    on_answers: tuple[str, ...] = ("fix", "redraw")
    sources: tuple[str, ...] = ()                  # item sources that count as this project (items with no project)
    model: str = ""                                # "" = waker.work.model
    timeout_s: int = 0                             # 0 = waker.work.timeout_s
    base: str = ""                                 # branch the result lands on; "" = the clone's current branch
    require: tuple[str, ...] = ()                  # each glob must match at least one changed file
    links: tuple[tuple[str, Path], ...] = ()       # (repo-relative path, absolute target): symlinks in the copy
    path_prepend: tuple[Path, ...] = ()            # dirs put first on the run's PATH (a pinned runtime)
    verify: tuple[tuple[str, ...], ...] = ()       # argv lists run as the work uid on the landed tree; any non-0 fails
    allow: tuple[str, ...] = ()                    # extra allowed tools for the model (added to PROJECT_ALLOW)


@dataclass
class WakerWorkConfig:
    """``waker.work`` (v0.14.0): the work-run launcher. Off by default; when off, a triage's request for a work run
    becomes a card instead."""
    enabled: bool = False
    model: str = "opus"
    user: str = ""                    # run the work as this uid (``sudo -n -u <user>``); "" = the waker's own uid
    repos_dir: Path | None = None     # project clones the worktrees branch from; None = config ``repos_dir``
    token_file: Path | None = None    # a narrow fine-grained PAT file handed to the run as GH_TOKEN
    timeout_s: int = 7200
    max_runs_day: int = 4
    sandbox_dir: Path | None = None   # v0.17.0 project runs: <dir>/in (the launcher writes) and <dir>/runs (work uid)
    projects: dict[str, ProjectWorkConfig] = field(default_factory=dict)   # v0.17.0: answer-triggered runs


@dataclass
class ProactiveConfig:
    """``waker.proactive`` (v0.18.0, hubs spec §6.2 and §15 Phase 5): the waker's model-free rules. Off by default. Every
    number is a starting point. ``stale_project_days: 0`` turns the stale check off,
    ``stale_card_days: 0`` the unanswered-card rule, ``hub_event_wakes_per_hour: 0`` the hub events; ``auto_answer``
    (off) lets a non-gated card take its recommended option on the owner's behalf (dragonos.waker.proactive)."""
    enabled: bool = False
    check_at: str = "06:30"              # local time of the daily stale check
    stale_project_days: int = 7          # a project with no merge or answered card this long gets one notice
    stale_card_days: int = 5             # a decision unanswered this long goes on top of the next brief, once
    auto_answer: bool = False            # after that brief: an allow-listed card takes the line's proposal
    hub_event_wakes_per_hour: int = 2    # rings per hub per rolling hour
    hub_event_wakes_per_day: int = 12    # rings per hub per local day


@dataclass
class WakerConfig:
    """The ``waker:`` block (v0.14.0): the slim Dragon waker (``dragonos wake``). ``enabled: false`` (the default)
    makes ``dragonos wake`` a no-op that exits 0. YAML ``waker: false`` is shorthand for the default."""
    enabled: bool = False
    ledger_dir: Path | None = None    # a clone of the private ledger repo (LEDGER.md, NOW.md, jobs/); None = no ledger
    ledger_push: bool = False         # push the ledger clone after each commit
    state_dir: Path | None = None     # cursor, wake counts, lock, wake flag; None = config_dir() / "waker"
    max_per_hour: int = 4             # model wakes per rolling hour
    max_per_day: int = 24             # model wakes per local day
    morning: str = ""                 # local "HH:MM" of an optional forced pass a day; "" (default) = none
    triage_model: str = "sonnet"
    triage_timeout_s: int = 1800
    prompt_dir: Path | None = None    # triage.md and work.md overrides; None = the packaged prompts
    work: WakerWorkConfig = field(default_factory=WakerWorkConfig)
    proactive: ProactiveConfig = field(default_factory=ProactiveConfig)   # v0.18.0; off by default
    card_max_age_days: int = DEFAULT_CARD_MAX_AGE_DAYS   # a card with no refs ages out; 0 = never


@dataclass
class InvestigateConfig:
    """The ``investigate:`` block (v0.15.0): the box investigator behind an alert's "Investigate" option. Off by
    default: an Investigate answer is refused (409) and ``dragonos investigate`` prints one line and exits 0. One
    bounded, read-only Claude run per alert, through a fixed set of Python diagnostic tools (dragonos.investigate)."""
    enabled: bool = False
    model: str = "sonnet"
    timeout_s: int = 300              # wall clock per investigation
    max_turns: int = 12               # model turns per investigation
    max_per_day: int = 10             # investigations per local day (its own count, not the waker's)
    state_dir: Path | None = None     # lock, flag, investigations.jsonl, the empty cwd; None = config_dir() / "investigate"
    log_dir: Path = Path("/var/log/dragonos-routines")       # box routine logs (read when this uid may)
    routines_state: Path | None = None   # the routine reporter's state dir; None = config_dir() / "routines"
    units: tuple[str, ...] = ()       # more systemd units the journal and systemctl tools may read
    health_urls: tuple[tuple[str, str], ...] = ()   # (name, https URL) pairs the http_get tool may GET


@dataclass
class LiveSessionsConfig:
    """The ``live_sessions:`` block (v0.14.0): the read-only live-session strip. Off by default: the routes answer
    404 for the hook and an empty, disabled list for the page."""
    enabled: bool = False
    stale_minutes: int = 240          # a session not heard from for this long drops off the strip
    max_sessions: int = 20


@dataclass
class PlannerConfig:
    """The ``planner:`` block (v0.18.0, hubs spec §11): the derived project planner on the phone and the desk. Off by
    default: ``GET /api/planner`` answers ``{"enabled": false}`` and the pause route 404. ``active_days`` is the window
    a merge or an answered card keeps a project active (7)."""
    enabled: bool = False
    active_days: int = 7


@dataclass
class MailConfig:
    """The ``mail:`` block (Hubs build Phase 7b, spec §12): the gmail-nightly decision queue as read-only cards
    (``dragonos.adapters.gmail_queue``) and the nightly mail brief as a notice (``dragonos.mail_brief``), read from a
    local clone of mail-routine. Off by default: nothing is read and no item is filed. ``repo_dir`` is the clone
    (required when enabled; no git calls here: serve's sync cycle pulls it when it sits under ``repos_dir`` and
    ``git_commit`` is on); ``project``
    is the slug the cards carry; ``queue_path`` (under ``gmail/``), ``rules_path`` and ``brief_glob`` are relative
    to the clone. A missing rules file means open lines are not cross-checked against rules.md (reported)."""
    enabled: bool = False
    repo_dir: Path | None = None
    project: str = "mail-routine"
    queue_path: str = "gmail/decision-queue.md"
    rules_path: str = "gmail/rules.md"
    brief_glob: str = "logs/gmail/brief-*.json"


MAIL_KEYS = ("enabled", "repo_dir", "project", "queue_path", "rules_path", "brief_glob")


ROLES_STATE_DIR = Path("/var/lib/dragonos-hubs/roles")   # the claude-home agents README, Paths: hit-rate.json


@dataclass
class RolesConfig:
    """The ``roles:`` block (Hubs build Phase 8, spec §5.4, §5.5; dragonos.roles): the role agents' Opportunities and
    Monday cards, the hit-rate record, and the ``agents/`` link of the Claude home. Off by default: nothing is read,
    filed or written, and no link is made. ``hubs_dir`` holds ``<hub>/roles/<role>/<filed>-r<run>.json`` (the hubs'
    saved growth officer and CTO replies; the sessions account's ``~/.dragonos/hubs``); ``monday_dir`` the auditor's
    saved replies (``~/.dragonos/auditor/monday`` of its own account); ``state_dir`` is where DragonOS writes
    ``hit-rate.json`` and ``monday-answers.json`` (the folder must exist: never made here). ``agents_sync`` links
    ``~/.claude/agents`` to the clone's ``agents/`` on the box (one way: the repo's files, never collected back).
    ``businesses`` is ``{business: {hubs: [hub slugs], words: [refused words], patterns: [refused regexes]}}``: the
    business text rules of the claude-home checker (owner product words, so never in the package). Every path is
    proposed (the claude-home agents README, Paths), none confirmed by the owner."""
    enabled: bool = False
    agents_sync: bool = False
    hubs_dir: Path | None = None
    monday_dir: Path | None = None
    state_dir: Path = ROLES_STATE_DIR
    businesses: dict | None = None    # None: not configured (an error while enabled); {}: no business has rules


ROLES_KEYS = ("enabled", "agents_sync", "hubs_dir", "monday_dir", "state_dir", "businesses")
_ROLE_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{1,39}")   # dragonos.roles.contracts.NAME


@dataclass
class HubMap:
    """One ``hubs.map.<hub>`` entry: the project slugs and GitHub repos (``owner/name``) that are that hub's."""
    projects: tuple[str, ...] = ()
    repos: tuple[str, ...] = ()


@dataclass
class HubCardsConfig:
    """``hubs.cards`` (Hubs Phase 9, offload design §1.2): the hub card routes (``dragonos.hubcards``). Off by default:
    the three routes answer 404. ``per_hour`` (6) and ``per_day`` (20) cap the cards one hub files (withdrawn cards
    count), ``max_open`` (10) its live cards. Every number is proposed (design §7 N1)."""
    enabled: bool = False
    per_hour: int = 6
    per_day: int = 20
    max_open: int = 10


HUB_CARDS_INTS = ("per_hour", "per_day", "max_open")


@dataclass
class HubsConfig:
    """The ``hubs:`` block (v0.18.0, hubs spec §6.2): which projects and repos belong to which hub. Empty by default, so
    nothing below runs. ``import_minutes`` (5) is how often serve
    re-reads the GitHub PRs of hub repos (other repos stay on ``import_minutes``) while ``waker.proactive.enabled``;
    0 = off. ``retention_days`` (30, proposed) prunes event files by age. ``inbox_dir`` is where
    hub events are dropped (None = ``/var/lib/dragonos-hubs/inbox``, outside the dragonos home the hub units hide;
    dragonos.waker.hub_inbox).

    Hubs Phase 9 (offload design), each off by default: ``cards`` (``HubCardsConfig``) the hub card routes;
    ``worker_refs`` the GitHub adapter's read of each hub repo's ``worker/`` branches (the ``worker-pushed`` event);
    ``login_file`` the sessions uid's login check (``/var/lib/dragonos-hubs/login.json``, written by your
    ``hub-login-check``) that the waker's daily check reads for the login notice (None = no notice)."""
    map: dict[str, HubMap] = field(default_factory=dict)
    import_minutes: int = 5
    inbox_dir: Path | None = None
    retention_days: int = 30          # event files older than this are pruned (by age; 0 = never)
    cards: HubCardsConfig = field(default_factory=HubCardsConfig)
    worker_refs: bool = False
    login_file: Path | None = None


# -- releases (Hubs Phase 6) ---------------------------------------------------------------------------------------
RELEASE_PLATFORMS = ("box", "hosted", "packaged", "site")   # "hosted": an app host with a Publish button
RELEASE_VERSION_KINDS = ("self", "http", "manual")
RELEASE_FLAG_NAMES = ("database", "auth", "payments", "text", "deps")
RELEASE_APP_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
RELEASE_COMMAND_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
RELEASE_KEYS = ("enabled", "owner", "confirm_dir", "confirm_hours", "poll_seconds", "max_open", "apps")
RELEASE_APP_KEYS = ("repo", "platform", "project", "customer_facing", "version", "version_file", "publish",
                    "timeout_minutes", "evidence", "customer_paths", "flags", "rollback", "rollback_verified")
RELEASE_CONFIRM_DIR = Path("/var/lib/dragonos/releases")
RELEASE_EVIDENCE = "docs/releases/{tag}.md"
_RELEASE_LOOPBACK = re.compile(r"127\.\d{1,3}\.\d{1,3}\.\d{1,3}|localhost|::1"
                               r"|100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}"
                               r"|[a-z0-9-]+(\.[a-z0-9-]+)*\.ts\.net")


@dataclass(frozen=True)
class ReleaseApp:
    """One ``releases.apps.<name>`` entry (Hubs Phase 6, design section 7). ``version`` is ``{kind: self|http|manual}``
    with ``src_dir`` (self), ``url``, ``field`` and ``commit_field`` (http); ``version_file`` is ``{path, pattern}``
    (the pattern's one group is the version); ``publish_commands`` are the Phase 1 command names a confirmation
    allows (empty: the owner publishes by hand and no confirmation file is written). Every default is proposed."""
    name: str
    repo: str
    platform: str
    project: str | None = None
    customer_facing: bool = True
    version: tuple[tuple[str, str], ...] = (("kind", "manual"),)
    version_file: tuple[str, str] | None = None
    publish_commands: tuple[str, ...] = ()
    timeout_minutes: int = 1440
    evidence: str = RELEASE_EVIDENCE
    customer_paths: tuple[str, ...] = ()
    flags: tuple[tuple[str, tuple[str, ...]], ...] = ()
    rollback: str = ""
    rollback_verified: str = ""

    def version_spec(self) -> dict:
        return dict(self.version)

    def flag_paths(self, name: str) -> tuple[str, ...]:
        return dict(self.flags).get(name, ())


@dataclass
class ReleasesConfig:
    """The ``releases:`` block (Hubs Phase 6): release cards, the confirmation file and the observed-version close.
    Off by default and absent from a saved config until set; with ``enabled`` false no release card is filed or
    answered and no file is written (the dry run still works). Every number is proposed (design section 8, N1-N4)."""
    enabled: bool = False
    owner: str = ""
    confirm_dir: Path = RELEASE_CONFIRM_DIR
    confirm_hours: int = 4
    poll_seconds: int = 60
    max_open: int = 5
    apps: dict[str, ReleaseApp] = field(default_factory=dict)


HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_WAKER_INTS = ("max_per_hour", "max_per_day", "triage_timeout_s")
_WORK_INTS = ("timeout_s", "max_runs_day")


def _model_word(val: object, where: str) -> str:
    if not isinstance(val, str) or not val.strip() or val.startswith("-") or any(c.isspace() for c in val):
        raise ValueError(f"{where} must be a model name (non-empty, no spaces, not starting with '-')")
    return val


def _opt_block_path(raw: dict, key: str, where: str) -> Path | None:
    val = raw.get(key)
    if val is None:
        return None
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"{where}.{key} must be a path string")
    return Path(val).expanduser()


def _bool_key(raw: dict, key: str, where: str, kw: dict) -> None:
    if key in raw:
        if not isinstance(raw[key], bool):
            raise ValueError(f"{where}.{key} must be true or false")
        kw[key] = raw[key]


_SLUG_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_WORD_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_PW_KEYS = {"prompt", "paths", "on_answers", "sources", "model", "timeout_s", "base", "require", "links",
            "path_prepend", "verify", "allow"}


def _pw_list(raw: dict, key: str, where: str, *, pattern: re.Pattern | None = None) -> tuple[str, ...]:
    val = raw.get(key)
    if val is None:
        return ()
    if not isinstance(val, list) or not all(isinstance(x, str) and x.strip() for x in val):
        raise ValueError(f"{where}.{key} must be a list of non-empty strings")
    if pattern is not None:
        bad = [x for x in val if not pattern.fullmatch(x)]
        if bad:
            raise ValueError(f"{where}.{key}: bad value(s) {', '.join(bad)}")
    return tuple(val)


def _rel_glob(g: str, where: str) -> str:
    """A repo-relative path or glob: no leading '/', no drive, no backslash, no '.'/'..' segment, no .git."""
    parts = g.split("/")
    if g.startswith("/") or "\\" in g or ":" in g or any(p in ("", "..", ".") for p in parts) \
            or any(p.startswith(".git") for p in parts):
        raise ValueError(f"{where}: {g!r} must be a repo-relative path (no '..', no .git, no leading '/')")
    return g


def _abs_posix(val: str) -> bool:
    return val.startswith("/") and ".." not in val.split("/")


def _load_project_work(slug: object, raw: object) -> ProjectWorkConfig:
    if not isinstance(slug, str) or not _SLUG_RE.fullmatch(slug):
        raise ValueError(f"waker.work.projects: {slug!r} is not a project slug")
    where = f"waker.work.projects.{slug}"
    raw = _block(raw, where, _PW_KEYS)
    prompt = raw.get("prompt")
    if not isinstance(prompt, str) or not _abs_posix(prompt):
        raise ValueError(f"{where}.prompt must be an absolute file path")
    paths = tuple(_rel_glob(g, f"{where}.paths") for g in _pw_list(raw, "paths", where))
    if not paths:
        raise ValueError(f"{where}.paths must list at least one repo-relative glob")
    kw: dict = {"prompt": Path(prompt), "paths": paths}
    if "on_answers" in raw:
        kw["on_answers"] = _pw_list(raw, "on_answers", where, pattern=_WORD_RE)
        if not kw["on_answers"]:
            raise ValueError(f"{where}.on_answers must not be empty")
    kw["sources"] = _pw_list(raw, "sources", where, pattern=_WORD_RE)
    kw["require"] = tuple(_rel_glob(g, f"{where}.require") for g in _pw_list(raw, "require", where))
    kw["allow"] = _pw_list(raw, "allow", where)
    if "model" in raw:
        kw["model"] = _model_word(raw["model"], f"{where}.model")
    kw.update(_int_block(raw, where, {"timeout_s": "timeout_s"}))
    if "base" in raw:
        b = raw["base"]
        if not isinstance(b, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,99}", b) or ".." in b:
            raise ValueError(f"{where}.base must be a branch name")
        kw["base"] = b
    links = raw.get("links")
    if links is not None:
        if not isinstance(links, dict):
            raise ValueError(f"{where}.links must map a repo-relative path to an absolute target")
        out = []
        for rel, target in links.items():
            if not isinstance(rel, str) or not isinstance(target, str) or not _abs_posix(target):
                raise ValueError(f"{where}.links: {rel!r} needs a repo-relative path and an absolute target")
            out.append((_rel_glob(rel, f"{where}.links"), Path(target)))
        kw["links"] = tuple(out)
    pre = _pw_list(raw, "path_prepend", where)
    if any(not _abs_posix(p) or ":" in p for p in pre):
        raise ValueError(f"{where}.path_prepend must list absolute directories")
    kw["path_prepend"] = tuple(Path(p) for p in pre)
    verify = raw.get("verify")
    if verify is not None:
        if not isinstance(verify, list) or not all(
                isinstance(v, list) and v and all(isinstance(a, str) and a for a in v) for v in verify):
            raise ValueError(f"{where}.verify must be a list of argv lists")
        kw["verify"] = tuple(tuple(v) for v in verify)
    return ProjectWorkConfig(**kw)


def _load_waker_work(raw: object) -> WakerWorkConfig:
    raw = _block(raw, "waker.work", {"enabled", "model", "user", "repos_dir", "token_file", "sandbox_dir",
                                     "projects", *_WORK_INTS})
    kw = _int_block(raw, "waker.work", {n: n for n in _WORK_INTS})
    _bool_key(raw, "enabled", "waker.work", kw)
    if "model" in raw:
        kw["model"] = _model_word(raw["model"], "waker.work.model")
    if "user" in raw:
        user = raw["user"]
        if user is None:
            user = ""
        if not isinstance(user, str) or (user and not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", user)):
            raise ValueError("waker.work.user must be a Linux user name or empty")
        kw["user"] = user
    for key in ("repos_dir", "token_file", "sandbox_dir"):
        kw[key] = _opt_block_path(raw, key, "waker.work")
    projects = raw.get("projects")
    if projects is not None:
        if not isinstance(projects, dict):
            raise ValueError("waker.work.projects must map a project slug to its settings")
        kw["projects"] = {slug: _load_project_work(slug, v) for slug, v in projects.items()}
    return WakerWorkConfig(**kw)


def _load_waker(raw: object) -> WakerConfig:
    if raw is False:
        return WakerConfig()
    known = {"enabled", "ledger_dir", "ledger_push", "state_dir", "morning", "triage_model", "prompt_dir", "work",
             "proactive", "card_max_age_days", *_WAKER_INTS}
    raw = _block(raw, "waker", known)
    kw = _int_block(raw, "waker", {n: n for n in _WAKER_INTS})
    kw.update(_zero_or_more(raw, "waker", ("card_max_age_days",)))
    for key in ("enabled", "ledger_push"):
        _bool_key(raw, key, "waker", kw)
    for key in ("ledger_dir", "state_dir", "prompt_dir"):
        kw[key] = _opt_block_path(raw, key, "waker")
    if "morning" in raw:
        m = raw["morning"] if raw["morning"] is not None else ""
        if not isinstance(m, str) or (m and not HHMM_RE.match(m)):
            raise ValueError('waker.morning must be "" or a local time like "07:05"')
        kw["morning"] = m
    if "triage_model" in raw:
        kw["triage_model"] = _model_word(raw["triage_model"], "waker.triage_model")
    if raw.get("work") is not None:
        kw["work"] = _load_waker_work(raw["work"])
    if raw.get("proactive") is not None:
        kw["proactive"] = _load_proactive(raw["proactive"])
    return WakerConfig(**kw)


_PROACTIVE_INTS = ("stale_project_days", "stale_card_days", "hub_event_wakes_per_hour", "hub_event_wakes_per_day")
LAST_CHECK_AT = "23:50"   # a later daily check could miss its day


def _zero_or_more(raw: dict, where: str, names: tuple[str, ...]) -> dict:
    """Integer keys where 0 means off; a negative, bool or non-integer value raises."""
    out = {}
    for n in names:
        if n in raw:
            v = raw[n]
            if not isinstance(v, int) or isinstance(v, bool) or v < 0:
                raise ValueError(f"{where}.{n} must be an integer >= 0 (0 = off)")
            out[n] = v
    return out


def _load_proactive(raw: object) -> ProactiveConfig:
    if raw is False:
        return ProactiveConfig()
    if raw is True:
        return ProactiveConfig(enabled=True)
    raw = _block(raw, "waker.proactive", {"enabled", "check_at", "auto_answer", *_PROACTIVE_INTS})
    kw = _zero_or_more(raw, "waker.proactive", _PROACTIVE_INTS)
    for key in ("enabled", "auto_answer"):
        _bool_key(raw, key, "waker.proactive", kw)
    if "check_at" in raw:
        if not isinstance(raw["check_at"], str) or not HHMM_RE.match(raw["check_at"]) \
                or raw["check_at"] > LAST_CHECK_AT:
            raise ValueError(f'waker.proactive.check_at must be a local time from "00:00" to "{LAST_CHECK_AT}", '
                             'like "06:30"')
        kw["check_at"] = raw["check_at"]
    return ProactiveConfig(**kw)


_REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


def _load_hubs(raw: object) -> HubsConfig:
    if raw is None or raw is False:
        return HubsConfig()
    raw = _block(raw, "hubs", {"map", "import_minutes", "inbox_dir", "retention_days", "cards", "worker_refs",
                               "login_file"})
    kw: dict = _zero_or_more(raw, "hubs", ("import_minutes", "retention_days"))
    kw["inbox_dir"] = _opt_block_path(raw, "inbox_dir", "hubs")
    kw["login_file"] = _opt_block_path(raw, "login_file", "hubs")   # Hubs Phase 9: None = no login notice
    _bool_key(raw, "worker_refs", "hubs", kw)
    if raw.get("cards") is not None:
        kw["cards"] = _load_hub_cards(raw["cards"])
    hubs = raw.get("map")
    if hubs is not None:
        if not isinstance(hubs, dict):
            raise ValueError("hubs.map must map a hub slug to {projects, repos}")
        out: dict[str, HubMap] = {}
        owner: dict[str, str] = {}
        for slug, entry in hubs.items():
            if not isinstance(slug, str) or not _SLUG_RE.fullmatch(slug):
                raise ValueError(f"hubs.map: {slug!r} is not a hub slug")
            if slug == "owner":   # Hubs Phase 6: a release confirmation names hub "owner" when no hub owns the repo
                raise ValueError("hubs.map: owner is reserved (a release confirmation uses it for the owner); "
                                 "fix: give the hub another name")
            where = f"hubs.map.{slug}"
            entry = _block(entry, where, {"projects", "repos"})
            projects = _pw_list(entry, "projects", where, pattern=_SLUG_RE)
            repos = _pw_list(entry, "repos", where, pattern=_REPO_RE)
            if not projects and not repos:
                raise ValueError(f"{where} must list at least one project or repo")
            for thing in (*projects, *(r.lower() for r in repos)):
                if thing in owner:
                    raise ValueError(f"{where}: {thing} already belongs to hub {owner[thing]}")
                owner[thing] = slug
            out[slug] = HubMap(projects, repos)
        kw["map"] = out
    return HubsConfig(**kw)


def _load_hub_cards(raw: object) -> HubCardsConfig:
    """``hubs.cards`` (Hubs Phase 9): ``true``/``false`` or ``{enabled, per_hour, per_day, max_open}``."""
    if raw is False:
        return HubCardsConfig()
    if raw is True:
        return HubCardsConfig(enabled=True)
    raw = _block(raw, "hubs.cards", {"enabled", *HUB_CARDS_INTS})
    kw: dict = {}
    _bool_key(raw, "enabled", "hubs.cards", kw)
    for n in HUB_CARDS_INTS:
        if n in raw:
            v = raw[n]
            if not isinstance(v, int) or isinstance(v, bool) or not 1 <= v <= 1000:
                raise ValueError(f"hubs.cards.{n} must be a whole number from 1 to 1000 (fix: leave it out for the "
                                 f"proposed {getattr(HubCardsConfig(), n)})")
            kw[n] = v
    return HubCardsConfig(**kw)


def _release_url_ok(url: str) -> bool:
    """https://, or http:// to a loopback or tailnet host; never a user part."""
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        parts.port   # noqa: B018 - a bad port raises here
    except ValueError:
        return False
    if parts.username or parts.password or not host:
        return False
    return parts.scheme == "https" or (parts.scheme == "http" and bool(_RELEASE_LOOPBACK.fullmatch(host)))


def _release_rule(g: object, where: str) -> str:
    """A repo-relative path, glob, or folder ending in one ``/``."""
    if not isinstance(g, str) or not g.strip("/"):
        raise ValueError(f"{where}: {g!r} must be a repo-relative path")
    _rel_glob(g[:-1] if g.endswith("/") else g, where)
    return g


def _load_release_version(raw: object, where: str) -> tuple[tuple[str, str], ...]:
    raw = _block(raw, where, {"kind", "src_dir", "url", "field", "commit_field"})
    kind = raw.get("kind", "manual")
    if kind not in RELEASE_VERSION_KINDS:
        raise ValueError(f"{where}.kind must be one of {', '.join(RELEASE_VERSION_KINDS)} (fix: manual when the app "
                         "has no version address)")
    out = {"kind": kind}
    for key in ("src_dir", "url", "field", "commit_field"):
        if key in raw:
            if not isinstance(raw[key], str) or not raw[key].strip():
                raise ValueError(f"{where}.{key} must be text")
            out[key] = raw[key]
    if kind == "http" and not _release_url_ok(out.get("url", "")):
        raise ValueError(f"{where}.url must be https://, or http:// to a loopback or tailnet address, with no user "
                         "part (fix: the app's /api/healthz address)")
    return tuple(out.items())


def _load_release_app(name: object, raw: object) -> ReleaseApp:
    if not isinstance(name, str) or not RELEASE_APP_RE.fullmatch(name):
        raise ValueError(f"releases.apps: {name!r} is not an app name (lower case, digits, . _ -)")
    where = f"releases.apps.{name}"
    raw = _block(raw, where, set(RELEASE_APP_KEYS))
    repo = raw.get("repo")
    if not isinstance(repo, str) or not _REPO_RE.fullmatch(repo):
        raise ValueError(f"{where}.repo must be owner/name")
    platform = raw.get("platform")
    if platform not in RELEASE_PLATFORMS:
        raise ValueError(f"{where}.platform must be one of {', '.join(RELEASE_PLATFORMS)}")
    kw: dict = {"name": name, "repo": repo, "platform": platform}
    if raw.get("project") is not None:
        if not isinstance(raw["project"], str) or not _SLUG_RE.fullmatch(raw["project"]):
            raise ValueError(f"{where}.project must be a project slug")
        kw["project"] = raw["project"]
    _bool_key(raw, "customer_facing", where, kw)
    if "version" in raw:
        kw["version"] = _load_release_version(raw["version"], f"{where}.version")
    if raw.get("version_file") is not None:
        vf = _block(raw["version_file"], f"{where}.version_file", {"path", "pattern"})
        path, pattern = vf.get("path"), vf.get("pattern")
        if not isinstance(path, str) or not isinstance(pattern, str):
            raise ValueError(f"{where}.version_file needs path and pattern")
        try:
            groups = re.compile(pattern).groups
        except re.error as e:
            raise ValueError(f"{where}.version_file.pattern: {e}") from None
        if groups != 1:
            raise ValueError(f"{where}.version_file.pattern must have exactly one group (the version)")
        kw["version_file"] = (_rel_glob(path, f"{where}.version_file.path"), pattern)
    if raw.get("publish") is not None:
        pub = _block(raw["publish"], f"{where}.publish", {"commands"})
        kw["publish_commands"] = _pw_list(pub, "commands", f"{where}.publish", pattern=RELEASE_COMMAND_RE)
    if "timeout_minutes" in raw:
        v = raw["timeout_minutes"]
        if not isinstance(v, int) or isinstance(v, bool) or not 1 <= v <= 10080:
            raise ValueError(f"{where}.timeout_minutes must be a whole number of minutes from 1 to 10080")
        kw["timeout_minutes"] = v
    if "evidence" in raw:
        ev = raw["evidence"]
        if not isinstance(ev, str) or "{tag}" not in ev:
            raise ValueError(f"{where}.evidence must be a repo path with {{tag}} (fix: {RELEASE_EVIDENCE})")
        kw["evidence"] = _rel_glob(ev, f"{where}.evidence")
    if "customer_paths" in raw:
        kw["customer_paths"] = tuple(_release_rule(p, f"{where}.customer_paths")
                                     for p in _pw_list(raw, "customer_paths", where))
    if raw.get("flags") is not None:
        flags = _block(raw["flags"], f"{where}.flags", set(RELEASE_FLAG_NAMES))
        kw["flags"] = tuple((n, tuple(_release_rule(p, f"{where}.flags.{n}") for p in _pw_list(flags, n, f"{where}.flags")))
                            for n in RELEASE_FLAG_NAMES if n in flags)
    for key in ("rollback", "rollback_verified"):
        if raw.get(key) is not None:
            if not isinstance(raw[key], str):
                raise ValueError(f"{where}.{key} must be text")
            kw[key] = raw[key].strip()
    if kw.get("rollback_verified") and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", kw["rollback_verified"]):
        raise ValueError(f"{where}.rollback_verified must be a date like 2026-12-01")
    return ReleaseApp(**kw)


def _load_releases(raw: object) -> ReleasesConfig:
    if raw is None or raw is False:
        return ReleasesConfig()
    raw = _block(raw, "releases", set(RELEASE_KEYS))
    kw: dict = {}
    _bool_key(raw, "enabled", "releases", kw)
    if raw.get("owner") is not None:
        if not isinstance(raw["owner"], str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", raw["owner"]):
            raise ValueError("releases.owner must be a GitHub owner name")
        kw["owner"] = raw["owner"]
    if raw.get("confirm_dir") is not None:
        d = raw["confirm_dir"]
        if not isinstance(d, str) or not _abs_posix(d):
            raise ValueError(f"releases.confirm_dir must be an absolute path (fix: {RELEASE_CONFIRM_DIR.as_posix()})")
        kw["confirm_dir"] = Path(d)
    for key, low, high in (("confirm_hours", 1, 24), ("poll_seconds", 10, 3600), ("max_open", 1, 50)):
        if key in raw:
            v = raw[key]
            if not isinstance(v, int) or isinstance(v, bool) or not low <= v <= high:
                raise ValueError(f"releases.{key} must be a whole number from {low} to {high}")
            kw[key] = v
    apps = raw.get("apps")
    if apps is not None:
        if not isinstance(apps, dict):
            raise ValueError("releases.apps must map an app name to its settings")
        kw["apps"] = {name: _load_release_app(name, entry) for name, entry in apps.items()}
    cfg = ReleasesConfig(**kw)
    if cfg.enabled and not cfg.owner:
        raise ValueError("releases.owner is required when releases.enabled is true (fix: the GitHub owner of the "
                         "app repos, or set releases.enabled to false)")
    for app in cfg.apps.values():
        if cfg.owner and app.repo.split("/")[0].lower() != cfg.owner.lower():
            raise ValueError(f"releases.apps.{app.name}.repo must belong to releases.owner {cfg.owner}")
    return cfg


def _dump_release_app(app: ReleaseApp) -> dict:
    out: dict = {"repo": app.repo, "platform": app.platform}
    default = ReleaseApp(app.name, app.repo, app.platform)
    if app.project is not None:
        out["project"] = app.project
    if app.customer_facing != default.customer_facing:
        out["customer_facing"] = app.customer_facing
    if app.version != default.version:
        out["version"] = dict(app.version)
    if app.version_file is not None:
        out["version_file"] = {"path": app.version_file[0], "pattern": app.version_file[1]}
    if app.publish_commands:
        out["publish"] = {"commands": list(app.publish_commands)}
    for key in ("timeout_minutes", "evidence", "rollback", "rollback_verified"):
        if getattr(app, key) != getattr(default, key):
            out[key] = getattr(app, key)
    if app.customer_paths:
        out["customer_paths"] = list(app.customer_paths)
    if app.flags:
        out["flags"] = {n: list(paths) for n, paths in app.flags}
    return out


def _dump_releases(r: ReleasesConfig) -> dict:
    out = _dump_changed(r, ReleasesConfig(), ("enabled", "owner", "confirm_dir", "confirm_hours", "poll_seconds",
                                              "max_open"))
    if r.apps:
        out["apps"] = {name: _dump_release_app(app) for name, app in r.apps.items()}
    return out


_INVESTIGATE_INTS = ("timeout_s", "max_turns", "max_per_day")
INVESTIGATE_UNIT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9@._-]{0,99}\.(service|timer|path|socket)")
INVESTIGATE_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
INVESTIGATE_URL_RE = re.compile(r"https://[A-Za-z0-9.-]+(:[0-9]{1,5})?(/[A-Za-z0-9._~/-]*)?")


def _load_investigate(raw: object) -> InvestigateConfig:
    if raw is False:
        return InvestigateConfig()
    known = {"enabled", "model", "state_dir", "log_dir", "routines_state", "units", "health_urls",
             *_INVESTIGATE_INTS}
    raw = _block(raw, "investigate", known)
    kw = _int_block(raw, "investigate", {n: n for n in _INVESTIGATE_INTS})
    _bool_key(raw, "enabled", "investigate", kw)
    if "model" in raw:
        kw["model"] = _model_word(raw["model"], "investigate.model")
    for key in ("state_dir", "routines_state"):
        kw[key] = _opt_block_path(raw, key, "investigate")
    if raw.get("log_dir") is not None:
        kw["log_dir"] = _opt_block_path(raw, "log_dir", "investigate")
    units = raw.get("units")
    if units is not None:
        if not isinstance(units, list) or not all(isinstance(u, str) and INVESTIGATE_UNIT_RE.fullmatch(u)
                                                  for u in units):
            raise ValueError("investigate.units must be a list of systemd unit names (name.service, .timer, ...)")
        kw["units"] = tuple(units)
    urls = raw.get("health_urls")
    if urls is not None:
        if not isinstance(urls, dict):
            raise ValueError("investigate.health_urls must be a mapping name -> https URL")
        pairs = []
        for name, url in urls.items():
            name_ok = isinstance(name, str) and INVESTIGATE_NAME_RE.fullmatch(name)
            if not name_ok or not isinstance(url, str) or not INVESTIGATE_URL_RE.fullmatch(url):
                raise ValueError("investigate.health_urls: names [a-z0-9_-], values plain https://host/path URLs "
                                 "(no query, no credentials)")
            pairs.append((name, url))
        kw["health_urls"] = tuple(pairs)
    return InvestigateConfig(**kw)


def _dump_investigate(c: InvestigateConfig) -> dict:
    out = _dump_changed(c, InvestigateConfig(), ("enabled", "model", "state_dir", "log_dir", "routines_state",
                                                  *_INVESTIGATE_INTS))
    if c.units:
        out["units"] = list(c.units)
    if c.health_urls:
        out["health_urls"] = dict(c.health_urls)
    return out


def investigate_state_dir(c: InvestigateConfig) -> Path:
    return c.state_dir if c.state_dir is not None else config_dir() / "investigate"


def _load_live_sessions(raw: object) -> LiveSessionsConfig:
    if raw is False:
        return LiveSessionsConfig()
    if raw is True:
        return LiveSessionsConfig(enabled=True)
    raw = _block(raw, "live_sessions", {"enabled", "stale_minutes", "max_sessions"})
    kw = _int_block(raw, "live_sessions", {"stale_minutes": "stale_minutes", "max_sessions": "max_sessions"})
    _bool_key(raw, "enabled", "live_sessions", kw)
    return LiveSessionsConfig(**kw)


def _load_planner(raw: object) -> PlannerConfig:
    if raw is False:
        return PlannerConfig()
    if raw is True:
        return PlannerConfig(enabled=True)
    raw = _block(raw, "planner", {"enabled", "active_days"})
    kw: dict = {}
    if "active_days" in raw:
        v = raw["active_days"]
        if not isinstance(v, int) or isinstance(v, bool) or not 1 <= v <= 365:
            raise ValueError("planner.active_days must be a whole number of days from 1 to 365 "
                             "(fix: set it to 7, the default, or remove the key)")
        kw["active_days"] = v
    _bool_key(raw, "enabled", "planner", kw)
    return PlannerConfig(**kw)


def _load_mail(raw: object) -> MailConfig:
    if raw is None or raw is False:
        return MailConfig()
    raw = _block(raw, "mail", set(MAIL_KEYS))
    kw: dict = {}
    _bool_key(raw, "enabled", "mail", kw)
    kw["repo_dir"] = _opt_block_path(raw, "repo_dir", "mail")
    if "project" in raw:
        if not isinstance(raw["project"], str) or not _SLUG_RE.fullmatch(raw["project"]):
            raise ValueError("mail.project must be a project slug (fix: mail-routine, the default)")
        kw["project"] = raw["project"]
    for key in ("queue_path", "rules_path", "brief_glob"):
        if key in raw:
            if not isinstance(raw[key], str) or not raw[key].strip():
                raise ValueError(f"mail.{key} must be a path relative to mail.repo_dir")
            kw[key] = _rel_glob(raw[key], f"mail.{key}")
    if "queue_path" in kw and (not kw["queue_path"].startswith("gmail/") or any(c in kw["queue_path"] for c in "*?[")):
        raise ValueError("mail.queue_path must be a file under gmail/ (fix: gmail/decision-queue.md, the default)")
    if any(c in kw.get("rules_path", "") for c in "*?["):
        raise ValueError("mail.rules_path must be one file, not a glob (fix: gmail/rules.md, the default)")
    cfg = MailConfig(**kw)
    if cfg.enabled and cfg.repo_dir is None:
        raise ValueError("mail.repo_dir is required when mail.enabled is true (fix: the path of the mail-routine "
                         "clone, or set mail.enabled to false)")
    return cfg


def _load_businesses(raw: object) -> dict:
    fix = "(fix: {<business>: {hubs: [<hub>], words: [<word>], patterns: [<regex>]}}, slugs in lower case)"
    if not isinstance(raw, dict):
        raise ValueError(f"roles.businesses must be a mapping {fix}")
    out: dict = {}
    for business, rule in raw.items():
        if not isinstance(business, str) or not _ROLE_NAME_RE.fullmatch(business) or not isinstance(rule, dict) \
                or set(rule) - {"hubs", "words", "patterns"}:
            raise ValueError(f"roles.businesses.{business}: not a business rule {fix}")
        entry: dict = {}
        for key in ("hubs", "words", "patterns"):
            val = rule.get(key, [])
            if not isinstance(val, list) or not all(isinstance(x, str) and x.strip() for x in val):
                raise ValueError(f"roles.businesses.{business}.{key} must be a list of non-empty strings {fix}")
            if key == "hubs" and not all(_ROLE_NAME_RE.fullmatch(x) for x in val):
                raise ValueError(f"roles.businesses.{business}.hubs must be hub slugs {fix}")
            if key == "patterns":
                for x in val:
                    try:
                        re.compile(x)
                    except re.error as e:
                        raise ValueError(f"roles.businesses.{business}.patterns: {x!r} is not a regex ({e})") from None
            if key in rule:
                entry[key] = list(val)
        out[business] = entry
    return out


def _load_roles(raw: object) -> RolesConfig:
    if raw is None or raw is False:
        return RolesConfig()
    raw = _block(raw, "roles", set(ROLES_KEYS))
    kw: dict = {}
    _bool_key(raw, "enabled", "roles", kw)
    _bool_key(raw, "agents_sync", "roles", kw)
    for key in ("hubs_dir", "monday_dir", "state_dir"):
        val = _opt_block_path(raw, key, "roles")
        if val is not None:
            kw[key] = val
    if "businesses" in raw:
        kw["businesses"] = _load_businesses(raw["businesses"])
    cfg = RolesConfig(**kw)
    if cfg.enabled and cfg.businesses is None:
        raise ValueError("roles.enabled needs roles.businesses (fix: copy the business text rules from claude-home "
                         "agents/check_outputs.py as {<business>: {hubs, words, patterns}}, or write {} for none)")
    if cfg.enabled and cfg.hubs_dir is None and cfg.monday_dir is None:
        raise ValueError("roles.enabled needs roles.hubs_dir or roles.monday_dir (fix: the folder of the hubs' "
                         "saved role replies, the auditor's Monday folder, or both; or set roles.enabled to false)")
    return cfg


def _dump_changed(obj, default, names) -> dict:
    out = {}
    for n in names:
        v = getattr(obj, n)
        if v != getattr(default, n):
            out[n] = v.as_posix() if isinstance(v, Path) else v
    return out


def _dump_waker(w: WakerConfig) -> dict:
    out = _dump_changed(w, WakerConfig(), ("enabled", "ledger_dir", "ledger_push", "state_dir", "morning",
                                           "triage_model", "prompt_dir", "card_max_age_days", *_WAKER_INTS))
    work = _dump_changed(w.work, WakerWorkConfig(), ("enabled", "model", "user", "repos_dir", "token_file",
                                                     "sandbox_dir", *_WORK_INTS))
    if w.work.projects:
        work["projects"] = {slug: _dump_project_work(pw) for slug, pw in w.work.projects.items()}
    if work:
        out["work"] = work
    if w.proactive != ProactiveConfig():
        out["proactive"] = _dump_changed(w.proactive, ProactiveConfig(),
                                         ("enabled", "check_at", "auto_answer", *_PROACTIVE_INTS))
    return out


def _dump_hubs(h: HubsConfig) -> dict:
    out = _dump_changed(h, HubsConfig(), ("import_minutes", "inbox_dir", "retention_days", "worker_refs",
                                          "login_file"))
    if h.cards != HubCardsConfig():   # Hubs Phase 9: absent unless set, so a config round-trips byte for byte
        out["cards"] = _dump_changed(h.cards, HubCardsConfig(), ("enabled", *HUB_CARDS_INTS))
    if h.map:
        out["map"] = {slug: {k: list(getattr(m, k)) for k in ("projects", "repos") if getattr(m, k)}
                      for slug, m in h.map.items()}
    return out


HUBS_INBOX = Path("/var/lib/dragonos-hubs/inbox")   # dragonos.waker.hub_inbox.DEFAULT_INBOX


def queue_surface(cfg) -> "Surface":
    """The surface the decision-queue import uses: ``cfg.surface`` as is while ``waker.proactive.enabled`` is off;
    with it on, its card classes gain ``PROACTIVE_CLASS_WORDS`` (merged, never replaced)."""
    if not cfg.waker.proactive.enabled:
        return cfg.surface
    return replace(cfg.surface, card_classes=merge_class_words(cfg.surface.card_classes))


def proactive_import_kw(cfg) -> dict:
    """``import_file``'s extra keywords: ``{"proactive": True}`` while ``waker.proactive.enabled``, else none (the
    import is then called exactly as before 0.19)."""
    return {"proactive": True} if cfg.waker.proactive.enabled else {}


def hubs_inbox_dir(cfg) -> Path:
    """Where hub events are dropped: ``hubs.inbox_dir``, else ``/var/lib/dragonos-hubs/inbox``."""
    return cfg.hubs.inbox_dir if cfg.hubs.inbox_dir is not None else HUBS_INBOX


GITHUB_ADAPTER = "dragonos.adapters.github"


def _project_map(cfg) -> dict[str, str]:
    """``repo (lower case) -> project slug`` from every GitHub adapter's ``options.project_map``."""
    out: dict[str, str] = {}
    for spec in cfg.adapters:
        pm = spec.options.get("project_map") if spec.module == GITHUB_ADAPTER else None
        if isinstance(pm, dict):
            out.update({str(k).lower(): v for k, v in pm.items() if isinstance(v, str)})
    return out


def hub_of(cfg, project: str | None, repo: str | None) -> str | None:
    """The hub a project or a repo belongs to (``hubs.map``; a repo also through its GitHub ``project_map``
    project), or None."""
    for slug, m in cfg.hubs.map.items():
        if project and project in m.projects:
            return slug
        if repo and repo.lower() in (r.lower() for r in m.repos):
            return slug
    if repo:
        mapped = _project_map(cfg).get(repo.lower())
        if mapped:
            return next((slug for slug, m in cfg.hubs.map.items() if mapped in m.projects), None)
    return None


def hub_repos(cfg) -> set[str]:
    """The GitHub repos (lower case) of every hub: listed under ``hubs.map.<hub>.repos`` or mapped to a hub's
    project by a GitHub adapter's ``project_map``."""
    out = {r.lower() for m in cfg.hubs.map.values() for r in m.repos}
    projects = {p for m in cfg.hubs.map.values() for p in m.projects}
    out |= {repo for repo, slug in _project_map(cfg).items() if slug in projects}
    return out


def _dump_project_work(pw: ProjectWorkConfig) -> dict:
    d = ProjectWorkConfig(prompt=pw.prompt, paths=pw.paths)
    out: dict = {"prompt": pw.prompt.as_posix(), "paths": list(pw.paths)}
    for n in ("on_answers", "sources", "require", "allow"):
        if getattr(pw, n) != getattr(d, n):
            out[n] = list(getattr(pw, n))
    for n in ("model", "timeout_s", "base"):
        if getattr(pw, n) != getattr(d, n):
            out[n] = getattr(pw, n)
    if pw.links:
        out["links"] = {rel: t.as_posix() for rel, t in pw.links}
    if pw.path_prepend:
        out["path_prepend"] = [p.as_posix() for p in pw.path_prepend]
    if pw.verify:
        out["verify"] = [list(v) for v in pw.verify]
    return out


def waker_state_dir(w: WakerConfig) -> Path:
    return w.state_dir if w.state_dir is not None else config_dir() / "waker"


def _dump_sessions(sc: SessionsConfig) -> dict:
    d, out = SessionsConfig(), {}
    for n in _SESSION_INTS:
        if getattr(sc, n) != getattr(d, n):
            out[_yaml_session_key(n)] = getattr(sc, n)
    if sc.laptop_root is not None:
        out["laptop_root"] = sc.laptop_root.as_posix()
    if sc.laptop_pat_file is not None:
        out["laptop_pat_file"] = sc.laptop_pat_file.as_posix()
    return out


def _dump_claude_home(ch: ClaudeHomeConfig) -> dict:
    d, out = ClaudeHomeConfig(), {}
    for n in ("repo", "timer_minutes", "pull_fresh_s", "git_timeout_s", "start_wait_s"):
        if getattr(ch, n) != getattr(d, n):
            out[n] = getattr(ch, n)
    if ch.path is not None:
        out["path"] = ch.path.as_posix()
    if ch.skills is not None:
        out["skills"] = list(ch.skills)
    if ch.skip_skills != d.skip_skills:
        out["skip_skills"] = list(ch.skip_skills)
    return out


@dataclass
class Config:
    store: Path
    roots: list[Path] = field(default_factory=list)
    queues: list[Path] = field(default_factory=list)
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    host_role: str = DEFAULT_HOST_ROLE
    lane_hosts: list[str] = field(default_factory=lambda: list(DEFAULT_LANE_HOSTS))
    max_lanes: int = DEFAULT_MAX_LANES
    idle_minutes: int = DEFAULT_IDLE_MINUTES
    daily_starts: int = DEFAULT_DAILY_STARTS
    claude_cli: str | None = None
    orchestrator: bool = DEFAULT_ORCHESTRATOR
    tick_minutes: int = DEFAULT_TICK_MINUTES
    brief_hour: int = DEFAULT_BRIEF_HOUR
    idle_ticks: int = DEFAULT_IDLE_TICKS
    tick_ceiling: int = DEFAULT_TICK_CEILING
    sweep_seconds: int = DEFAULT_SWEEP_SECONDS
    backup_keep: int = DEFAULT_BACKUP_KEEP
    voice: VoiceConfig = field(default_factory=VoiceConfig)
    adapters: list[AdapterSpec] = field(default_factory=list)
    # Plan 5 (store on the VPS); save() writes each only when it is not the default
    allowed_hosts: list[str] = field(default_factory=list)      # extra Host names the desk answers to
    remote_lane_hosts: list[str] = field(default_factory=list)  # lane hosts that run elsewhere (laptop)
    repos_dir: Path | None = None        # where the box keeps its project clones
    git_commit: bool = False             # commit projection changes in the store repo
    import_minutes: int = 0              # serve re-imports decision-queue.md files this often; 0 = off
    desk_url: str = ""                   # the desk a laptop lane host talks to
    laptop_token_file: Path | None = None   # None = config_dir() / "laptop-token"
    host_token_file: Path | None = None     # v0.13.0 (R15): the box session host's token; None = config_dir() / "host-token"
    browser_mcp: list[str] | None = None    # stdio MCP command for item lanes' browser; None = no browser
    lanes_dir: Path | None = None        # v0.10.1: lane worktrees' root; None = lanes_root()'s default
    # Plan 5e: the capability words this host has (words of surface.capability_words); always written
    capabilities: list[str] = field(default_factory=list)
    # Plan 5a; save() writes each only when it is not the default
    fetch_timeout: int = DEFAULT_FETCH_TIMEOUT   # seconds per adapter fetch
    brief_publish: BriefPublish | None = None    # None = the brief is not published
    brief_card: bool = False                     # v0.14.1: the "Morning brief" card at brief_hour (dragonos.brief_card)
    surface: Surface = DEFAULT_SURFACE   # v0.12.0 (spec G2); save() writes each key only when not the default
    # Plan 5b; save() writes each only when it is not the default
    timezone: str = ""        # IANA zone of the process clock (dragonos.clock); "" = host local
    quiet_hours: str = ""     # "HH:MM-HH:MM": no push; voice falls back to it when voice.quiet_hours is ""
    public_url: str = ""      # https://<host>[:port] the phone opens (no path); "" = none
    push_subject: str = DEFAULT_PUSH_SUBJECT     # VAPID contact: mailto: or https://
    rubric_retries: int = DEFAULT_RUBRIC_RETRIES  # v0.12.0 D3; save() writes it only when not 1
    alert_expire_days: int = DEFAULT_ALERT_EXPIRE_DAYS   # save() writes it only when not 7
    # v0.12.0 D6: usage (API-equivalent USD) per project per local day; 0 = off; saved only when set
    usage_ceiling_day: float = 0.0
    sessions: SessionsConfig = field(default_factory=SessionsConfig)       # v0.13.0
    claude_home: ClaudeHomeConfig = field(default_factory=ClaudeHomeConfig)
    gate: GateConfig = field(default_factory=GateConfig)                   # v0.13.2
    waker: WakerConfig = field(default_factory=WakerConfig)                # v0.14.0; off by default
    live_sessions: LiveSessionsConfig = field(default_factory=LiveSessionsConfig)   # v0.14.0; off by default
    investigate: InvestigateConfig = field(default_factory=InvestigateConfig)     # v0.15.0; off by default
    releases: ReleasesConfig = field(default_factory=ReleasesConfig)              # Hubs Phase 6; off by default
    planner: PlannerConfig = field(default_factory=PlannerConfig)                 # v0.18.0; off by default
    hubs: HubsConfig = field(default_factory=HubsConfig)                          # v0.18.0; empty by default
    mail: MailConfig = field(default_factory=MailConfig)                          # Hubs Phase 7b; off by default
    roles: RolesConfig = field(default_factory=RolesConfig)                       # Hubs Phase 8; off by default


def _str_list(data: dict, key: str) -> list[str]:
    val = data.get(key)
    if val is None:
        return []
    if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
        raise ValueError(f"{key} must be a list of strings")
    return list(val)


def _opt_path(data: dict, key: str) -> Path | None:
    val = data.get(key)
    if val is None:
        return None
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"{key} must be a non-empty path")
    return Path(val).expanduser()   # "~/.dragonos/laptop-token" as the README shows it


def _browser_mcp(data: dict) -> list[str] | None:
    """``browser_mcp``: a command (non-empty list of non-empty strings) or absent."""
    if data.get("browser_mcp") is None:
        return None
    cmd = _str_list(data, "browser_mcp")
    if not cmd or not all(x.strip() for x in cmd):
        raise ValueError("browser_mcp must be a non-empty list of non-empty strings")
    return cmd


def _capabilities(data: dict, surface: Surface = DEFAULT_SURFACE) -> list[str]:
    """``capabilities``: a list of known capability words; missing = []."""
    words = _str_list(data, "capabilities")
    for w in words:
        if w not in surface.capability_words:
            raise ValueError(f"capabilities: unknown word '{w}'")
    return list(dict.fromkeys(words))


def _plan5(data: dict, surface: Surface = DEFAULT_SURFACE) -> dict:
    """The Plan 5 keys of a loaded mapping, validated; a bad value is a ValueError naming the key."""
    git_commit = data.get("git_commit", False)
    if not isinstance(git_commit, bool):
        raise ValueError("git_commit must be true or false")
    minutes = data.get("import_minutes", 0)
    if not isinstance(minutes, int) or isinstance(minutes, bool):
        raise ValueError("import_minutes must be an integer")
    if minutes < 0:
        raise ValueError("import_minutes must be >= 0")
    desk_url = data.get("desk_url", "")
    if desk_url is None:
        desk_url = ""
    if not isinstance(desk_url, str):
        raise ValueError("desk_url must be a string")
    return {"allowed_hosts": _str_list(data, "allowed_hosts"),
            "remote_lane_hosts": _str_list(data, "remote_lane_hosts"),
            "repos_dir": _opt_path(data, "repos_dir"), "git_commit": git_commit,
            "import_minutes": minutes, "desk_url": desk_url,
            "laptop_token_file": _opt_path(data, "laptop_token_file"),
            "host_token_file": _opt_path(data, "host_token_file"),
            "browser_mcp": _browser_mcp(data), "capabilities": _capabilities(data, surface),
            "lanes_dir": _opt_path(data, "lanes_dir")}


def lanes_root(cfg: Config) -> Path:
    """The folder holding every lane's worktree (``<root>/<slug>/<item-id>``): ``lanes_dir``, else
    ``<repos_dir>/_lanes`` (the box), else ``default_lanes_home()`` (the laptop)."""
    if cfg.lanes_dir is not None:
        return cfg.lanes_dir
    if cfg.repos_dir is not None:
        return cfg.repos_dir / "_lanes"
    return default_lanes_home()


def _public_url(val) -> str:
    """``public_url``: "" or ``https://<host>[:port]`` (one trailing "/" dropped); no path, query,
    fragment or user part."""
    msg = "public_url must be https://<host>[:port] with no path, query or fragment"
    if val is None or val == "":
        return ""
    if not isinstance(val, str):
        raise ValueError(msg)
    url = val[:-1] if val.endswith("/") else val
    try:
        parts = urlsplit(url)
        port_ok = parts.port is None or parts.port > 0
    except ValueError:
        raise ValueError(msg) from None
    if (parts.scheme != "https" or not parts.hostname or parts.path or parts.query or parts.fragment
            or "?" in url or "#" in url or "@" in parts.netloc or not port_ok):
        raise ValueError(msg)
    return url


def _plan5b(data: dict) -> dict:
    """The Plan 5b keys of a loaded mapping, validated; a bad value is a ValueError naming the key."""
    from dragonos import clock
    tz = data.get("timezone") or ""
    if not isinstance(tz, str):
        raise ValueError("timezone must be a string (an IANA zone like Europe/Berlin)")
    clock.zone(tz)   # ValueError "timezone: unknown zone ..."
    quiet = data.get("quiet_hours") or ""
    if not isinstance(quiet, str) or (quiet and not QUIET_HOURS_RE.match(quiet)):
        raise ValueError('quiet_hours must be "" or a local-time window like "22:00-07:00"')
    subject = data.get("push_subject", DEFAULT_PUSH_SUBJECT)
    if not isinstance(subject, str) or not subject.startswith(("mailto:", "https://")):
        raise ValueError("push_subject must start with mailto: or https://")
    return {"timezone": tz, "quiet_hours": quiet, "public_url": _public_url(data.get("public_url")),
            "push_subject": subject}


def load(path: Path | None = None) -> Config:
    path = Path(path) if path else default_config_path()
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or "store" not in data:
        raise ValueError(f"{path}: not a DragonOS config (missing 'store')")
    surface = _surface(data)
    return Config(
        store=Path(data["store"]),
        roots=[Path(r) for r in data.get("roots") or []],
        queues=[Path(q) for q in data.get("queues") or []],
        host=str(data.get("host", DEFAULT_HOST)),
        port=int(data.get("port", DEFAULT_PORT)),
        host_role=str(data.get("host_role") or DEFAULT_HOST_ROLE),
        lane_hosts=[str(h) for h in data.get("lane_hosts") or DEFAULT_LANE_HOSTS],
        max_lanes=int(data.get("max_lanes", DEFAULT_MAX_LANES)),
        idle_minutes=int(data.get("idle_minutes", DEFAULT_IDLE_MINUTES)),
        daily_starts=int(data.get("daily_starts", DEFAULT_DAILY_STARTS)),
        claude_cli=str(data["claude_cli"]) if data.get("claude_cli") else None,
        orchestrator=bool(data.get("orchestrator", DEFAULT_ORCHESTRATOR)),
        tick_minutes=int(data.get("tick_minutes", DEFAULT_TICK_MINUTES)),
        brief_hour=int(data.get("brief_hour", DEFAULT_BRIEF_HOUR)),
        idle_ticks=int(data.get("idle_ticks", DEFAULT_IDLE_TICKS)),
        tick_ceiling=int(data.get("tick_ceiling", DEFAULT_TICK_CEILING)),
        sweep_seconds=int(data.get("sweep_seconds", DEFAULT_SWEEP_SECONDS)),
        backup_keep=int(data.get("backup_keep", DEFAULT_BACKUP_KEEP)),
        voice=_load_voice(data.get("voice")),
        adapters=_load_adapters(data.get("adapters")),
        **_plan5(data, surface),
        fetch_timeout=_fetch_timeout(data),
        brief_publish=_load_brief_publish(data.get("brief_publish")),
        brief_card=_brief_card(data),
        surface=surface,
        **_plan5b(data),
        rubric_retries=_rubric_retries(data),
        alert_expire_days=_alert_expire_days(data),
        usage_ceiling_day=_usage_ceiling_day(data),
        sessions=_load_sessions(data.get("sessions")),
        claude_home=_load_claude_home(data.get("claude_home")),
        gate=_load_gate(data.get("gate")),
        waker=_load_waker(data.get("waker")),
        live_sessions=_load_live_sessions(data.get("live_sessions")),
        investigate=_load_investigate(data.get("investigate")),
        releases=_load_releases(data.get("releases")),
        planner=_load_planner(data.get("planner")),
        hubs=_load_hubs(data.get("hubs")),
        mail=_load_mail(data.get("mail")),
        roles=_load_roles(data.get("roles")),
    )


def save(cfg: Config, path: Path | None = None) -> None:
    path = Path(path) if path else default_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "store": cfg.store.as_posix(),
        "roots": [r.as_posix() for r in cfg.roots],
        "queues": [q.as_posix() for q in cfg.queues],
        "host": cfg.host,
        "port": cfg.port,
        "host_role": cfg.host_role,
        "lane_hosts": list(cfg.lane_hosts),
        "max_lanes": cfg.max_lanes,
        "idle_minutes": cfg.idle_minutes,
        "daily_starts": cfg.daily_starts,
        "claude_cli": cfg.claude_cli,
        "orchestrator": cfg.orchestrator,
        "tick_minutes": cfg.tick_minutes,
        "brief_hour": cfg.brief_hour,
        "idle_ticks": cfg.idle_ticks,
        "tick_ceiling": cfg.tick_ceiling,
        "sweep_seconds": cfg.sweep_seconds,
        "backup_keep": cfg.backup_keep,
    }
    if cfg.voice != VoiceConfig():
        data["voice"] = asdict(cfg.voice)
    if cfg.adapters:
        data["adapters"] = [_dump_adapter(a) for a in cfg.adapters]
    # Plan 5 keys: only when set, so an existing config file round-trips byte for byte
    if cfg.allowed_hosts:
        data["allowed_hosts"] = list(cfg.allowed_hosts)
    if cfg.remote_lane_hosts:
        data["remote_lane_hosts"] = list(cfg.remote_lane_hosts)
    if cfg.repos_dir is not None:
        data["repos_dir"] = cfg.repos_dir.as_posix()
    if cfg.git_commit:
        data["git_commit"] = True
    if cfg.import_minutes:
        data["import_minutes"] = cfg.import_minutes
    if cfg.desk_url:
        data["desk_url"] = cfg.desk_url
    if cfg.laptop_token_file is not None:
        data["laptop_token_file"] = cfg.laptop_token_file.as_posix()
    if cfg.host_token_file is not None:
        data["host_token_file"] = cfg.host_token_file.as_posix()
    if cfg.browser_mcp is not None:
        data["browser_mcp"] = list(cfg.browser_mcp)
    if cfg.lanes_dir is not None:
        data["lanes_dir"] = cfg.lanes_dir.as_posix()
    data["capabilities"] = list(cfg.capabilities)   # Plan 5e: always explicit, [] included
    if cfg.fetch_timeout != DEFAULT_FETCH_TIMEOUT:
        data["fetch_timeout"] = cfg.fetch_timeout
    if cfg.brief_card:
        data["brief_card"] = True
    if cfg.brief_publish is not None:
        bp = cfg.brief_publish
        data["brief_publish"] = {"repo_path": bp.repo_path.as_posix(), "branch": bp.branch, "path": bp.path}
    for key in ("timezone", "quiet_hours", "public_url"):   # Plan 5b: only when set
        if getattr(cfg, key):
            data[key] = getattr(cfg, key)
    if cfg.push_subject != DEFAULT_PUSH_SUBJECT:
        data["push_subject"] = cfg.push_subject
    if cfg.rubric_retries != DEFAULT_RUBRIC_RETRIES:
        data["rubric_retries"] = cfg.rubric_retries
    if cfg.alert_expire_days != DEFAULT_ALERT_EXPIRE_DAYS:
        data["alert_expire_days"] = cfg.alert_expire_days
    if cfg.usage_ceiling_day:
        data["usage_ceiling_day"] = cfg.usage_ceiling_day
    if cfg.sessions != SessionsConfig():
        data["sessions"] = _dump_sessions(cfg.sessions)
    if cfg.claude_home != ClaudeHomeConfig():
        data["claude_home"] = _dump_claude_home(cfg.claude_home)
    if cfg.gate != GateConfig():
        data["gate"] = _dump_gate(cfg.gate)
    if cfg.waker != WakerConfig():
        data["waker"] = _dump_waker(cfg.waker)
    if cfg.investigate != InvestigateConfig():
        data["investigate"] = _dump_investigate(cfg.investigate)
    if cfg.releases != ReleasesConfig():   # Hubs Phase 6: absent unless set, so a config round-trips byte for byte
        data["releases"] = _dump_releases(cfg.releases)
    if cfg.live_sessions != LiveSessionsConfig():
        data["live_sessions"] = _dump_changed(cfg.live_sessions, LiveSessionsConfig(),
                                              ("enabled", "stale_minutes", "max_sessions"))
    if cfg.planner != PlannerConfig():
        data["planner"] = _dump_changed(cfg.planner, PlannerConfig(), ("enabled", "active_days"))
    if cfg.hubs != HubsConfig():
        data["hubs"] = _dump_hubs(cfg.hubs)
    if cfg.mail != MailConfig():
        data["mail"] = _dump_changed(cfg.mail, MailConfig(), MAIL_KEYS)
    if cfg.roles != RolesConfig():   # Hubs Phase 8: absent unless set, so a config round-trips byte for byte
        data["roles"] = _dump_changed(cfg.roles, RolesConfig(), ROLES_KEYS)
    sf, df = cfg.surface, DEFAULT_SURFACE   # v0.12.0: each surface key only when it differs from the default
    if sf.capability_words != df.capability_words:
        data["capability_words"] = list(sf.capability_words)
    if sf.needs_rules != df.needs_rules:
        data["needs_rules"] = {w: list(srcs) for w, srcs in sf.needs_rules}
    if sf.card_classes != df.card_classes:
        data["card_classes"] = [{"class": c, "words": list(ws)} for c, ws in sf.card_classes]
    for key in ("queue_places", "pickup_names"):
        if getattr(sf, key) != getattr(df, key):
            data[key] = list(getattr(sf, key))
    if sf.skip_names != df.skip_names:
        data["skip_names"] = sorted(sf.skip_names)
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
                    encoding="utf-8", newline="\n")
