"""The investigator's tools: a fixed, read-only set implemented here in Python. The model gets these and nothing else
(no shell, no file tools, no web): every argument is checked against a pattern or a configured list, every command
is a fixed argv (no shell), and every output is redacted (``scrub``) and clipped before the model or a card sees it.

- ``journal(unit, lines, hours)``: ``journalctl -u <unit>`` for an allowlisted unit, the last N lines;
- ``systemctl(action, unit)``: ``status``, ``is-active`` or ``list-timers`` for an allowlisted unit;
- ``routine_log(routine, lines)``: the tail of the newest ``<log_dir>/<routine>/*.log`` (when this uid may read it);
- ``routine_state(routine)``: the reporter's state for one routine and its last runs (``runs.jsonl``);
- ``store_item(id)`` / ``store_ledger(limit)``: an item's fields and ledger lines, the store ledger tail (never a
  laptop question: those are the owner's alone);
- ``http_get(name)``: GET one configured health URL by its name (no redirects, no proxy, 64 KiB at most);
- ``git_log(project, n)``: ``git log`` of a box clone under ``repos_dir``.

Allowlisted units: ``dragonos*`` and ``dragon-*`` service/timer/path/socket units (the routines are
``dragonos-routine@<name>``), plus ``investigate.units``. Subprocesses get a minimal environment (never the Claude
token).
"""
from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from dragonos.config import Config, config_dir
from dragonos.desk.redact import redact as _redact_desk
from dragonos.waker.cards import redact as _redact_waker

OUT_MAX = 8000                 # characters of one tool's output
READ_MAX = 64 * 1024           # bytes read from a log file's tail or an HTTP body
LINES_MAX = 200
HOURS_MAX = 24 * 7
GIT_MAX = 40
LEDGER_MAX = 50
CMD_TIMEOUT = 20
HTTP_TIMEOUT = 10

UNIT_RE = re.compile(r"(dragonos|dragon-[a-z0-9]+)(-[a-z0-9]+)*(@[a-z0-9][a-z0-9._-]{0,63})?"
                     r"\.(service|timer|path|socket)")
ROUTINE_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,40}")
PROJECT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
ITEM_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@-]{0,119}")
SYSTEMCTL_ACTIONS = ("status", "is-active", "list-timers")
PRIVATE_SOURCES = ("laptop", "gmail-queue", "mail-brief",   # Hubs 7b: mail text is untrusted, never read here
                   "roles-opportunities", "roles-monday", "roles-notice",   # Hubs 8: role text, likewise
                   "hub")   # Hubs 9: a hub's own cards (dragonos.hubcards): hub text, likewise
# the owner's own Claude sessions (the box session host, the pinned Dragon session): their journals may hold chat
PRIVATE_UNIT_RE = re.compile(r"dragonos-(sessions|dragon)")
ITEM_EXTRA_KEYS = ("routine", "routine_key", "waker_key", "alert_members", "alert_update", "refs", "tv_label")

# Secret shapes beyond the shared helpers: long runs of mixed letters and digits (keys, hashes) and URL credentials.
_LONG = re.compile(r"\b(?=[A-Za-z0-9+_/]*[0-9])(?=[A-Za-z0-9+_/]*[A-Za-z])[A-Za-z0-9+_/]{32,}={0,2}")
_URL_CRED = re.compile(r"(?i)(\b[a-z][a-z0-9+.-]*://)[^/\s:@]+:[^/\s@]+@")
_KV = re.compile(r"""(?i)(["']?[\w.-]*(?:pass(?:wd|word)?|secret|token|api[_-]?key|private[_-]?key|credential"""
                 r"""|auth)[\w.-]*["']?)(\s*[:=]\s*)(?:"[^"\n]*"|'[^'\n]*'|[^\s,;}\]]+)""")
_COOKIE = re.compile(r"(?i)\b(cookie|set-cookie|x-api-key|api-key|(?:proxy-)?authorization)(\s*[:=]\s*)[^\n]+")


def scrub(text: object) -> str:
    """Redact secrets: the waker's patterns (key=value secrets, GitHub/API tokens, bearer values), the desk's
    (``token=``), cookies and API-key headers, URL credentials, and any 32+ character run of mixed letters and
    digits."""
    text = text if isinstance(text, str) else str(text or "")
    text = _COOKIE.sub(r"\1\2***", text)   # whole header values first: "Authorization: Bearer x" keeps no part
    text = _KV.sub(r"\1\2***", text)       # review 0.15.0 I-2: JSON / env shapes ("password": "x", DB_PASS=x)
    text = _redact_waker(text)
    text = _redact_desk(text)
    text = _URL_CRED.sub(r"\1***@", text)
    return _LONG.sub("***", text)


def clip(text: str, n: int = OUT_MAX) -> str:
    return text if len(text) <= n else "…" + text[-(n - 1):]


@dataclass
class Proc:
    returncode: int
    stdout: str = ""
    stderr: str = ""


Exec = Callable[[list[str], dict, int], Proc]   # exec(argv, env, timeout) -> Proc


def run_fixed(argv: list[str], env: dict, timeout: int) -> Proc:
    """The real exec: ``subprocess.run`` of a fixed argv, no shell, no stdin; a timeout is 124, a missing binary 127."""
    try:
        p = subprocess.run(argv, env=env, timeout=timeout, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", stdin=subprocess.DEVNULL, shell=False)
    except subprocess.TimeoutExpired:
        return Proc(124, "", f"timed out after {timeout} s")
    except OSError as e:
        return Proc(127, "", f"cannot run {argv[0]}: {e.strerror or e}")
    return Proc(p.returncode, p.stdout or "", p.stderr or "")


Fetch = Callable[[str, int], tuple[int | None, str]]   # fetch(url, timeout) -> (status or None, text)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):   # noqa: D401 - urllib's hook
        return None


def http_fetch(url: str, timeout: int) -> tuple[int | None, str]:
    """GET ``url``: no proxy, no redirects, no cookies, at most READ_MAX bytes; (status, body) or (None, why)."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    req = urllib.request.Request(url, headers={"User-Agent": "dragonos-investigate", "Accept": "application/json"})
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.status, r.read(READ_MAX).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        try:
            body = e.read(READ_MAX).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001 - the status is the news
            body = ""
        return e.code, body
    except (urllib.error.URLError, OSError, ValueError) as e:
        return None, f"no answer: {getattr(e, 'reason', e)}"


def tool_env() -> dict:
    """The fixed environment of every tool subprocess: no token, no pager, no colour, no user git config."""
    return {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
            "HOME": os.environ.get("HOME", "/nonexistent"), "SYSTEMD_PAGER": "", "PAGER": "cat",
            "SYSTEMD_COLORS": "0", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"}


class ToolError(ValueError):
    """A refused argument: its text goes back to the model as the tool's answer."""


def _int(val, default: int, lo: int, hi: int) -> int:
    try:
        n = int(val) if val is not None else default
    except (TypeError, ValueError):
        raise ToolError("a whole number was expected") from None
    return max(lo, min(n, hi))


class Tools:
    """The tool set over one config and store. ``exec_`` and ``fetch`` are injectable (tests)."""

    def __init__(self, cfg: Config, store, *, exec_: Exec = run_fixed, fetch: Fetch = http_fetch):
        self.cfg = cfg
        self.inv = cfg.investigate
        self.store = store
        self.exec = exec_
        self.fetch = fetch
        self.calls: list[str] = []   # "name(args)" per call, for the ledger

    # -- checks ---------------------------------------------------------------------------------------------------
    def unit_ok(self, unit: object) -> str:
        if isinstance(unit, str) and PRIVATE_UNIT_RE.match(unit):
            raise ToolError("unit not allowed: the owner's session hosts are private")
        if not isinstance(unit, str) or not (UNIT_RE.fullmatch(unit) or unit in self.inv.units):
            raise ToolError("unit not allowed: only dragonos*/dragon-* units (e.g. dragonos-routine@<name>.service, "
                            "dragonos.service, dragon-wake.service) and the configured extra units")
        return unit

    def _run(self, argv: list[str]) -> str:
        p = self.exec(argv, tool_env(), CMD_TIMEOUT)
        out = p.stdout
        if p.returncode != 0 and p.stderr.strip():
            out = (out + "\n" if out else "") + f"[exit {p.returncode}] {p.stderr.strip()}"
        elif p.returncode != 0:
            out = (out + "\n" if out else "") + f"[exit {p.returncode}]"
        return clip(scrub(out.strip() or "(no output)"))

    # -- the tools ------------------------------------------------------------------------------------------------
    def journal(self, unit: str, lines: int | None = None, hours: int | None = None) -> str:
        unit = self.unit_ok(unit)
        n = _int(lines, 80, 1, LINES_MAX)
        h = _int(hours, 24, 1, HOURS_MAX)
        self.calls.append(f"journal({unit},{n},{h}h)")
        return self._run(["journalctl", "--no-pager", "--quiet", "-o", "short-iso", f"--since=-{h}h", "-n", str(n),
                          "-u", unit])

    def systemctl(self, action: str, unit: str | None = None) -> str:
        if action not in SYSTEMCTL_ACTIONS:
            raise ToolError(f"action must be one of {', '.join(SYSTEMCTL_ACTIONS)}")
        if action == "list-timers":
            pattern = self.unit_ok(unit) if unit else None
            self.calls.append(f"systemctl(list-timers,{pattern or 'dragon*'})")
            pats = [pattern] if pattern else ["dragonos*", "dragon-*"]
            return self._run(["systemctl", "list-timers", "--all", "--no-pager", "--no-legend", "--", *pats])
        unit = self.unit_ok(unit)
        self.calls.append(f"systemctl({action},{unit})")
        if action == "is-active":
            return self._run(["systemctl", "is-active", "--", unit])
        return self._run(["systemctl", "status", "--no-pager", "--lines=20", "--", unit])

    def routine_log(self, routine: str, lines: int | None = None) -> str:
        if not isinstance(routine, str) or not ROUTINE_RE.fullmatch(routine):
            raise ToolError("routine: a routine name like tidepool-check")
        n = _int(lines, 80, 1, LINES_MAX)
        self.calls.append(f"routine_log({routine},{n})")
        root = Path(self.inv.log_dir)
        d = root / routine
        try:
            st = os.lstat(d)
            if not stat.S_ISDIR(st.st_mode):
                return "no log folder for that routine"
            logs = sorted((p for p in d.iterdir() if p.name.endswith(".log") and not p.is_symlink()),
                          key=lambda p: p.name)
        except PermissionError:
            return ("this uid cannot read that routine's log folder (each routine's logs are its own uid's); "
                    f"use journal on dragonos-routine@{routine}.service, which has the same lines")
        except OSError:
            return "no log folder for that routine"
        if not logs:
            return "no log files"
        path = logs[-1]
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        except PermissionError:
            return f"this uid cannot read {path.name}; use journal on dragonos-routine@{routine}.service"
        except OSError as e:
            return f"cannot open {path.name}: {e.strerror}"
        with os.fdopen(fd, "rb") as fh:
            st = os.fstat(fh.fileno())
            if not stat.S_ISREG(st.st_mode):   # a FIFO or device would block the pass
                return f"{path.name} is not a regular file"
            size = st.st_size
            fh.seek(max(0, size - READ_MAX))
            text = fh.read(READ_MAX).decode("utf-8", "replace")
        tail = text.splitlines()[-n:]
        return clip(scrub(f"{path.name} (last {len(tail)} lines):\n" + "\n".join(tail)))

    def _routines_dir(self) -> Path:
        return Path(self.inv.routines_state) if self.inv.routines_state is not None else config_dir() / "routines"

    def routine_state(self, routine: str) -> str:
        if not isinstance(routine, str) or not ROUTINE_RE.fullmatch(routine):
            raise ToolError("routine: a routine name like tidepool-check")
        self.calls.append(f"routine_state({routine})")
        d = self._routines_dir()
        try:
            state = json.loads((d / "state.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            state = {}
        mine = (state.get("routines") or {}).get(routine) if isinstance(state, dict) else None
        runs = []
        try:
            with open(d / "runs.jsonl", "rb") as fh:
                size = os.fstat(fh.fileno()).st_size
                fh.seek(max(0, size - 4 * READ_MAX))
                for line in fh.read().decode("utf-8", "replace").splitlines():
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(row, dict) and row.get("routine") == routine:
                        runs.append(row)
        except OSError:
            pass
        out = {"state": mine or "no state for that routine", "last_runs": runs[-15:]}
        return clip(scrub(json.dumps(out, indent=1, ensure_ascii=False)))

    def store_item(self, item_id: str) -> str:
        if not isinstance(item_id, str) or not ITEM_RE.fullmatch(item_id):
            raise ToolError("id: a store item id like RTN-14")
        self.calls.append(f"store_item({item_id})")
        try:
            it = self.store.get(item_id)
        except KeyError:
            return "no such item"
        if it.source in PRIVATE_SOURCES or self._private_project(it.project):
            return "no such item"
        extra = it.extra if isinstance(it.extra, dict) else {}
        out = {"id": it.id, "kind": it.kind, "state": it.state, "title": it.title, "project": it.project,
               "source": it.source, "major": it.major, "created": it.created, "updated": it.updated,
               "options": [o.label for o in it.options], "body": it.body[:3000],
               "extra": {k: extra[k] for k in ITEM_EXTRA_KEYS if k in extra},
               "ledger": self.store.ledger_for(it.id, 15)}
        return clip(scrub(json.dumps(out, indent=1, ensure_ascii=False, default=str)))

    def _private_project(self, slug: object) -> bool:
        if not isinstance(slug, str) or not slug:
            return False
        try:
            return bool(self.store.get_project(slug).private)
        except (KeyError, ValueError):
            return False

    def store_ledger(self, limit: int | None = None) -> str:
        n = _int(limit, 30, 1, LEDGER_MAX)
        self.calls.append(f"store_ledger({n})")
        private = {it.id for it in self.store.list_items()
                   if it.source in PRIVATE_SOURCES or self._private_project(it.project)}
        lines = [ln for ln in self.store.ledger_tail(n * 2) if not any(p in ln for p in private)][-n:]
        return clip(scrub("\n".join(lines) or "(empty)"))

    def http_get(self, name: str) -> str:
        urls = dict(self.inv.health_urls)
        if not isinstance(name, str) or name not in urls:
            raise ToolError("name: one of the configured health URLs: " + (", ".join(urls) or "(none configured)"))
        self.calls.append(f"http_get({name})")
        status, body = self.fetch(urls[name], HTTP_TIMEOUT)
        head = f"HTTP {status}" if status is not None else "no HTTP answer"
        return clip(scrub(f"{head}\n{body}"))

    def git_log(self, project: str, n: int | None = None) -> str:
        if not isinstance(project, str) or not PROJECT_RE.fullmatch(project) or project in (".", ".."):
            raise ToolError("project: a project clone name under the repos dir, like deploy-repo")
        count = _int(n, 15, 1, GIT_MAX)
        base = self.cfg.repos_dir
        if not base:
            return "no repos_dir configured on this host"
        root = Path(base).resolve()
        repo = (root / project).resolve()
        if repo.parent != root or not (repo / ".git").exists():
            return "no such clone"
        self.calls.append(f"git_log({project},{count})")
        return self._run(["git", "-c", "core.fsmonitor=false", "-c", "log.showSignature=false",
                          "-c", "core.pager=cat", "--no-pager", "-C", str(repo), "log", "--no-color",
                          "--date=iso", "--format=%h %ad %an %s", "-n", str(count), "--"])

    def routine_names(self) -> list[str]:
        """The routine names the reporter knows (its state.json), for the prompt's hints."""
        try:
            state = json.loads((self._routines_dir() / "state.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        names = (state.get("routines") or {}) if isinstance(state, dict) else {}
        return sorted(n for n in names if isinstance(n, str) and ROUTINE_RE.fullmatch(n))[:40]

    def health_names(self) -> list[str]:
        return [n for n, _ in self.inv.health_urls]


# name -> (description, {param: (json type, description)}, required)
SPECS: dict[str, tuple[str, dict[str, tuple[str, str]], tuple[str, ...]]] = {
    "journal": ("The last lines of the systemd journal for one unit (dragonos*/dragon-* units only, e.g. "
                "dragonos-routine@tidepool-worker.service).",
                {"unit": ("string", "unit name"), "lines": ("integer", "lines, at most 200 (default 80)"),
                 "hours": ("integer", "look back this many hours, at most 168 (default 24)")}, ("unit",)),
    "systemctl": ("systemctl status, is-active or list-timers for a dragonos*/dragon-* unit (list-timers without a "
                  "unit lists the DragonOS timers).",
                  {"action": ("string", "status | is-active | list-timers"), "unit": ("string", "unit name")},
                  ("action",)),
    "routine_log": ("The tail of a box routine's newest log file under /var/log/dragonos-routines/<routine>/.",
                    {"routine": ("string", "routine name"), "lines": ("integer", "lines, at most 200")},
                    ("routine",)),
    "routine_state": ("The routine reporter's state for one routine (fails in a row, last report, last ok) and its "
                      "last runs with their outcome and summary.", {"routine": ("string", "routine name")},
                      ("routine",)),
    "store_item": ("One DragonOS store item: title, body, state, options, routine key, its ledger lines.",
                   {"id": ("string", "item id, e.g. RTN-14")}, ("id",)),
    "store_ledger": ("The last lines of the DragonOS store ledger (every item change).",
                     {"limit": ("integer", "lines, at most 50")}, ()),
    "http_get": ("GET one configured health URL by name and return its status and body.",
                 {"name": ("string", "the URL's configured name")}, ("name",)),
    "git_log": ("git log (hash, date, author, subject) of a project clone on the box.",
                {"project": ("string", "clone name under the repos dir"), "n": ("integer", "commits, at most 40")},
                ("project",)),
}
TOOL_NAMES = tuple(SPECS)
_ARGS = {"journal": ("unit", "lines", "hours"), "systemctl": ("action", "unit"), "routine_log": ("routine", "lines"),
         "routine_state": ("routine",), "store_item": ("id",), "store_ledger": ("limit",), "http_get": ("name",),
         "git_log": ("project", "n")}


def call(tools: Tools, name: str, args: dict) -> str:
    """Run tool ``name`` with ``args`` (unknown keys ignored); a refused argument or an error is the answer text."""
    if name not in SPECS:
        return f"unknown tool {name!r}"
    args = args if isinstance(args, dict) else {}
    kw = {k: args.get(k) for k in _ARGS[name] if args.get(k) is not None}
    method = getattr(tools, "store_item" if name == "store_item" else name)
    try:
        if name == "store_item":
            return method(kw.get("id"))
        return method(**kw)
    except ToolError as e:
        return f"refused: {e}"
    except TypeError as e:
        return f"refused: {e}"
    except Exception as e:  # noqa: BLE001 - a tool failure is the model's information, never a crash
        return f"tool failed: {type(e).__name__}: {scrub(str(e))[:300]}"


def json_schema(name: str) -> dict:
    _desc, params, required = SPECS[name]
    return {"type": "object", "properties": {k: {"type": t, "description": d} for k, (t, d) in params.items()},
            "required": list(required)}
