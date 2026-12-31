"""Work item model and its markdown + YAML front matter file format."""
from __future__ import annotations

import datetime as _dt
from dataclasses import dataclass, field

import yaml

KINDS = frozenset({"ask", "approval", "proposal", "flag", "task", "change", "done-check"})
STATES = frozenset({"open", "needs-owner", "in-progress", "blocked", "done", "dropped"})

_FENCE = "---\n"
_REQUIRED = ("id", "kind", "state", "title")


class ItemParseError(ValueError):
    def __init__(self, path: str, reason: str):
        super().__init__(f"{path or '<text>'}: {reason}")
        self.path = path
        self.reason = reason


@dataclass
class Option:
    id: str
    label: str
    recommended: bool = False


@dataclass
class Item:
    id: str
    kind: str
    state: str
    title: str
    body: str = ""
    project: str | None = None
    source: str | None = None
    source_path: str | None = None
    klass: str | None = None
    major: bool = False
    options: list[Option] = field(default_factory=list)
    deliverables: list[str] = field(default_factory=list)
    created: str = ""
    updated: str = ""
    answer: dict | None = None
    extra: dict = field(default_factory=dict)


# Front matter keys, in file order (body and extra are handled separately).
_KEYS = ("id", "kind", "state", "title", "project", "source", "source_path", "class",
         "major", "options", "deliverables", "created", "updated", "answer")


def _attr(key: str) -> str:
    return "klass" if key == "class" else key


def dumps(item: Item) -> str:
    data: dict = {}
    for key in _KEYS:
        value = getattr(item, _attr(key))
        if key == "options":
            value = [
                {"id": o.id, "label": o.label, **({"recommended": True} if o.recommended else {})}
                for o in value
            ]
        if key in _REQUIRED or value:
            data[key] = value
    for key, value in item.extra.items():
        data[key] = value
    front = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
    return f"{_FENCE}{front}---\n{item.body}"


def _iso(value):
    if isinstance(value, _dt.datetime):
        text = value.isoformat()
        return text[:-6] + "Z" if text.endswith("+00:00") else text
    if isinstance(value, _dt.date):
        return value.isoformat()
    return value


def loads(text: str, *, path: str = "") -> Item:
    if not text.startswith(_FENCE):
        raise ItemParseError(path, "missing opening front matter fence")
    rest = text[len(_FENCE):]
    if rest.startswith("---\n") or rest == "---":
        front, body = "", rest[4:]
    else:
        idx = rest.find("\n---\n")
        if idx == -1:
            if rest.endswith("\n---"):
                front, body = rest[:-4], ""
            else:
                raise ItemParseError(path, "missing closing front matter fence")
        else:
            front, body = rest[: idx + 1], rest[idx + 5:]
    try:
        data = yaml.safe_load(front)
    except yaml.YAMLError as exc:
        raise ItemParseError(path, f"invalid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise ItemParseError(path, "front matter is not a mapping")
    for key in _REQUIRED:
        if not data.get(key):
            raise ItemParseError(path, f"missing required key: {key}")
        if not isinstance(data[key], str):
            raise ItemParseError(path, f"{key} must be a string, got {type(data[key]).__name__}")
    if data["kind"] not in KINDS:
        raise ItemParseError(path, f"unknown kind: {data['kind']!r}")
    if data["state"] not in STATES:
        raise ItemParseError(path, f"unknown state: {data['state']!r}")
    try:
        options = [
            Option(str(o["id"]), str(o["label"]), bool(o.get("recommended", False)))
            for o in data.get("options") or []
        ]
    except (KeyError, TypeError, AttributeError) as exc:
        raise ItemParseError(path, f"malformed options: {exc!r}") from exc
    known = {k: data[k] for k in _KEYS if k in data and k not in ("options", "class")}
    for key in ("created", "updated"):
        if key in known:
            known[key] = _iso(known[key])
    kwargs = {_attr(k): v for k, v in known.items()}
    kwargs["klass"] = data.get("class")
    return Item(
        **kwargs,
        options=options,
        body=body,
        extra={k: v for k, v in data.items() if k not in _KEYS},
    )
