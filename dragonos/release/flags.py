"""The five release flags (design section 2, Flags): path rules first, then keyword rules on the added lines of the
patch. Pure. A flag reads ``yes: <up to 3 paths> (+N)``, ``no match`` or ``unknown: diff not fully read``; never
"no" or "safe": these rules miss changes outside the listed paths (each detector's docstring says what it misses).
"""
from __future__ import annotations

import fnmatch
import json
import re
import tomllib

FLAG_ORDER = ("database", "auth", "payments", "text", "deps")
FLAG_TITLES = {"database": "Database changes", "auth": "Sign-in and permissions", "payments": "Payments",
               "text": "Customer-facing text", "deps": "New dependencies"}
OWNER_TEXT_TITLE = "Owner-facing screens"   # an app with customer_facing: false
HEADING_NOTE = "path and keyword rules, they miss changes outside the listed paths"
UNKNOWN = "unknown: diff not fully read"
NO_MATCH = "no match"
SHOWN_PATHS = 3

# -- path and keyword tables (built in; config releases.apps.<app>.flags.<name> adds paths) -----------------------
DB_DIRS = ("migrations/", "drizzle/", "core/schema/")
DB_GLOBS = ("*/schema.ts", "*/schema.py", "*/schema.sql", "*/schema.prisma", "schema.ts", "schema.py", "schema.sql",
            "schema.prisma", "*.sql")
DB_FILES = ("dragonos/store/schema.py",)
DB_WORDS = re.compile(r"(?i:CREATE TABLE|ALTER TABLE|ADD COLUMN|pgTable\(|\bDROP\s+(TABLE|COLUMN|INDEX|VIEW|SCHEMA|"
                      r"DATABASE|CONSTRAINT)\b)|DROP ")   # "DROP " in capitals; lower case only before a SQL word
AUTH_WORDS = ("auth", "login", "session", "passcode", "permission", "role", "access")
AUTH_DIRS = ()
AUTH_BOX = ("dragonos/desk/access.py", "dragonos/desk/devices.py", "dragonos/desk/answers.py", "dragonos/gate/",
            "dragonos/cards.py", "dragonos/release/", "dragonos/desk/release_answers.py", "deploy/release/")
ROUTE_RE = re.compile(r"\bapp\.(get|post|put|patch|delete|use|all)\(|\brouter\.|\(\"(GET|POST|PUT|PATCH|DELETE)\",\s*\"/api/")
PAY_WORDS = ("stripe", "billing", "payment", "checkout", "webhook", "license", "pricing")
PAY_LINE_RE = re.compile(r"stripe|price_|refund|charge", re.IGNORECASE)
TEXT_GLOBS = ()
MANIFESTS = re.compile(r"(^|/)(package\.json|pyproject\.toml|requirements[^/]*\.txt|[^/]+\.csproj)$")
LOCKS = re.compile(r"(^|/)(package-lock\.json|yarn\.lock|pnpm-lock\.yaml|poetry\.lock|uv\.lock|Pipfile\.lock"
                   r"|packages\.lock\.json)$")
WORKFLOW_RE = re.compile(r"^\.github/workflows/[^/]+\.ya?ml$")
USES_RE = re.compile(r"^\s*-?\s*uses:\s*\S")


def _match(path: str, rule: str) -> bool:
    """A rule ending in ``/`` is a folder anywhere in the path; one with a wildcard is a glob on the whole path;
    anything else is an exact path."""
    if rule.endswith("/"):
        return path.startswith(rule) or f"/{rule}" in f"/{path}"
    if any(c in rule for c in "*?["):
        return fnmatch.fnmatchcase(path, rule) or fnmatch.fnmatchcase(path.rsplit("/", 1)[-1], rule)
    return path == rule


def _any(path: str, rules) -> bool:
    return any(_match(path, r) for r in rules)


def _word_in_path(path: str, words) -> bool:
    low = path.lower()
    return any(w in low for w in words)


def _shown(text: object) -> str:
    """A path or package name as the card shows it: one line, control and bidi characters gone, clipped
    (``evidence.clean``): a name from the diff can never start a card line of its own."""
    from dragonos.release.evidence import clean
    return clean(text, 120)


def _line(state: str, hits: list[str], extra: str = "") -> str:
    if state != "yes":
        return state
    shown = ", ".join(_shown(x) for x in hits[:SHOWN_PATHS])
    more = f" (+{len(hits) - SHOWN_PATHS})" if len(hits) > SHOWN_PATHS else ""
    return f"yes: {shown}{more}{extra}"


def _result(hits: list[str], complete: bool, extra: str = "", **more) -> dict:
    hits = list(dict.fromkeys(hits))
    state = "yes" if hits else (NO_MATCH if complete else UNKNOWN)
    return {"state": "yes" if hits else ("no match" if complete else "unknown"), "hits": hits,
            "line": _line(state, hits, extra), **more}


PROSE_RE = re.compile(r"(^|/)docs/|\.(md|markdown|txt|rst)$", re.IGNORECASE)


def _added(patches: dict, path: str) -> list[str]:
    """The added lines of ``path``; none for prose (``docs/``, Markdown, text): keyword rules read code only, so a
    design note that quotes ``DROP TABLE`` is no hit (and a real change described only in prose is a miss)."""
    if PROSE_RE.search(path):
        return []
    entry = patches.get(path) if isinstance(patches, dict) else None
    lines = entry.get("added") if isinstance(entry, dict) else None
    return [x for x in lines if isinstance(x, str)] if isinstance(lines, list) else []


def database(paths: list[str], patches: dict, complete: bool, extra_paths=()) -> dict:
    """Misses: schema built in code elsewhere; raw SQL in app code; data fixes in scripts; changes made by hand in a
    database console. It cannot tell additive from destructive; the removed-line count is a hint."""
    rules = (*DB_DIRS, *DB_GLOBS, *DB_FILES, *extra_paths)
    by_path = [p for p in paths if _any(p, rules)]
    by_line = [p for p in paths if any(DB_WORDS.search(x) for x in _added(patches, p))]
    removed = sum(int((patches.get(p) or {}).get("removed") or 0) for p in by_path)
    extra = f"; removed or renamed: {removed}" if removed else ""
    return _result(by_path + by_line, complete, extra, removed=removed)


def auth(paths: list[str], patches: dict, complete: bool, platform: str, extra_paths=()) -> dict:
    """Misses: a new route with no sign-in check touches no auth file (the route rule is the only net and it is by
    pattern); permission changes made in a platform console."""
    rules = (*AUTH_DIRS, *(AUTH_BOX if platform == "box" else ()), *extra_paths)
    by_path = [p for p in paths if _word_in_path(p, AUTH_WORDS) or _any(p, rules)]
    by_line = [p for p in paths if any(ROUTE_RE.search(x) for x in _added(patches, p))]
    return _result(by_path + by_line, complete)


def payments(paths: list[str], patches: dict, complete: bool, extra_paths=()) -> dict:
    """Misses: prices and keys held in the app host's secrets or the payment dashboard are in no diff."""
    by_path = [p for p in paths if _word_in_path(p, PAY_WORDS) or _any(p, extra_paths)]
    by_line = [p for p in paths if any(PAY_LINE_RE.search(x) for x in _added(patches, p))]
    return _result(by_path + by_line, complete)


def text(paths: list[str], complete: bool, customer_paths=(), extra_paths=()) -> dict:
    """Misses: copy held in a database or a CMS; strings built in server code."""
    rules = (*customer_paths, *TEXT_GLOBS, *extra_paths)
    return _result([p for p in paths if _any(p, rules)], complete)


# -- dependencies ---------------------------------------------------------------------------------------------------
def _package_json(text: str) -> dict[str, str]:
    data = json.loads(text)
    out: dict[str, str] = {}
    for key in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies"):
        block = data.get(key) if isinstance(data, dict) else None
        if isinstance(block, dict):
            out.update({str(k): str(v) for k, v in block.items()})
    return out


_REQ_NAME = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)(\[[^\]]*\])?\s*(.*)$")


def _req(spec: str) -> tuple[str, str] | None:
    m = _REQ_NAME.match(spec.split("#", 1)[0])
    if not m or not m.group(1):
        return None
    return m.group(1).lower().replace("_", "-"), " ".join(m.group(3).split())


def _pyproject(text: str) -> dict[str, str]:
    data = tomllib.loads(text)
    project = data.get("project") if isinstance(data.get("project"), dict) else {}
    specs = list(project.get("dependencies") or [])
    for group in (project.get("optional-dependencies") or {}).values():
        specs += list(group or [])
    out = {}
    for spec in specs:
        got = _req(str(spec))
        if got:
            out[got[0]] = got[1]
    return out


def _requirements(text: str) -> dict[str, str]:
    out = {}
    for line in text.splitlines():
        if line.strip() and not line.strip().startswith(("#", "-")):
            got = _req(line)
            if got:
                out[got[0]] = got[1]
    return out


_CSPROJ = re.compile(r"<PackageReference\s+Include=\"([^\"]+)\"(?:\s+Version=\"([^\"]*)\")?", re.IGNORECASE)


def _csproj(text: str) -> dict[str, str]:
    return {m.group(1): m.group(2) or "" for m in _CSPROJ.finditer(text)}


def parse_manifest(path: str, text: str | None) -> dict[str, str]:
    """``{package: version spec}`` of one manifest; {} for none. A manifest that does not parse raises ValueError."""
    if not text:
        return {}
    name = path.rsplit("/", 1)[-1]
    try:
        if name == "package.json":
            return _package_json(text)
        if name == "pyproject.toml":
            return _pyproject(text)
        if name.endswith(".csproj"):
            return _csproj(text)
        return _requirements(text)
    except (ValueError, tomllib.TOMLDecodeError, AttributeError, TypeError) as e:
        raise ValueError(f"{path}: {type(e).__name__}") from None


def deps(paths: list[str], patches: dict, manifests: dict, complete: bool, extra_paths=()) -> dict:
    """Parses package.json, pyproject.toml, requirements*.txt and *.csproj at both commits and names what was added,
    removed or changed; a lock file changed with no manifest change reads "lock only"; also the app host's own
    platform files (named in config ``flags.deps``) and ``uses:`` lines in workflows. Misses: vendored code; script tags from a CDN; npx or pip install in scripts."""
    added, removed, changed, hits, unread = [], [], [], [], []
    for path in paths:
        if not MANIFESTS.search(path):
            continue
        both = manifests.get(path) if isinstance(manifests, dict) else None
        if not isinstance(both, dict):
            unread.append(path)
            continue
        try:
            old, new = parse_manifest(path, both.get("from")), parse_manifest(path, both.get("to"))
        except ValueError:
            unread.append(path)
            continue
        a = sorted(set(new) - set(old))
        r = sorted(set(old) - set(new))
        c = sorted(k for k in set(old) & set(new) if old[k] != new[k])
        if a or r or c:
            hits.append(path)
            added += a
            removed += r
            changed += c
    parts = []
    for word, names in (("added", added), ("removed", removed), ("changed", changed)):
        if names:
            shown = ", ".join(_shown(x) for x in names[:SHOWN_PATHS]) + (
                f" (+{len(names) - SHOWN_PATHS})" if len(names) > SHOWN_PATHS else "")
            parts.append(f"{word} {shown}")
    platform = [p for p in paths if _any(p, extra_paths)]
    actions = [p for p in paths if WORKFLOW_RE.match(p) and any(USES_RE.match(x) for x in _added(patches, p))]
    locks = [p for p in paths if LOCKS.search(p)]
    def names(paths):
        return ", ".join(_shown(x) for x in paths[:SHOWN_PATHS])
    if platform:
        parts.append("platform file " + names(platform))
    if actions:
        parts.append("workflow uses: " + names(actions))
    if unread:
        parts.append("manifest not read: " + names(unread))
    if locks and not hits:
        parts.append("lock only: " + names(locks))
    all_hits = hits + platform + actions + unread + (locks if not hits else [])
    if not all_hits:
        state = "no match" if complete else "unknown"
        return {"state": state, "hits": [], "line": NO_MATCH if complete else UNKNOWN,
                "added": [], "removed": [], "changed": []}
    return {"state": "yes", "hits": list(dict.fromkeys(all_hits)), "line": "yes: " + "; ".join(parts),
            "added": added, "removed": removed, "changed": changed}


def detect(paths: list[str], patches: dict, manifests: dict, complete: bool, *, platform: str,
           customer_paths=(), extra=None) -> dict[str, dict]:
    """All five flags, in card order. ``extra`` is ``{flag name: (paths...)}`` from the app's config."""
    extra = dict(extra or {})
    return {
        "database": database(paths, patches, complete, extra.get("database", ())),
        "auth": auth(paths, patches, complete, platform, extra.get("auth", ())),
        "payments": payments(paths, patches, complete, extra.get("payments", ())),
        "text": text(paths, complete, customer_paths, extra.get("text", ())),
        "deps": deps(paths, patches, manifests, complete, extra.get("deps", ())),
    }
