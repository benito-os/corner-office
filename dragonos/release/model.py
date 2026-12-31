"""The release card's shared shapes (design sections 1 to 3): names, patterns, the facts a collector returns, the
``extra.release`` block's canonical JSON and content hash, and the three payload texts. Pure: no I/O, no clock.

All card wording here is proposed (design O7) except the option labels, which are the spec's (Publish, Hold, Ask for
changes)."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field

SOURCE = "release"
CLASS = "release"
KIND = "approval"
SCHEMA = 1
PUBLISH, HOLD, CHANGES = "publish", "hold", "changes"
OPTIONS = ((PUBLISH, "Publish"), (HOLD, "Hold"), (CHANGES, "Ask for changes"))   # spec words, in this order
TEXT_OPTIONS = (CHANGES,)          # an option that needs the answer box (desk.js text_options)
FOLLOWUP_KEY = "release_followup"  # extra key of a failure or "is it live?" card (never a release block)

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
TAG_RE = re.compile(r"^v[0-9]+\.[0-9]+\.[0-9]+(\.post[0-9]+)?$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

# Proposed numbers (design section 8): N1 life, N4 caps, N5 builder budget and card size, N6 evidence clips.
CONFIRM_HOURS_MAX = 24
MAX_CALLS = 60
MAX_SECONDS = 45
MAX_FILES = 300
MAX_PR_LINES = 40
BODY_MAX = 7500
WHY_MAX = 140
PAYLOAD_MAX = 400
EVIDENCE_MAX = 800
REVIEW_MAX = 1200
MAX_IMAGES = 4


MAIN_REFS = ("main", "refs/heads/main", "refs/remotes/origin/main")   # the configured main, as a ref may name it


def tag_key(tag: str) -> tuple:
    """Sort key of a ``vX.Y.Z[.postN]`` tag (higher is later)."""
    m = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)(?:\.post(\d+))?", tag)
    return tuple(int(x) for x in m.groups(default="-1")) if m else (-1,)


def latest(tags) -> str | None:
    """The highest release tag among ``tags`` (names that are not ``vX.Y.Z`` are ignored)."""
    good = [t for t in tags if isinstance(t, str) and TAG_RE.fullmatch(t)]
    return max(good, key=tag_key) if good else None


def safe_name(name: object) -> bool:
    """A repo or tag name that may become one path part: the pattern, and no ``..``."""
    return isinstance(name, str) and bool(NAME_RE.fullmatch(name)) and ".." not in name


def item_id(repo_name: str, tag: str, sha: str) -> str:
    """``REL-<repo>-<tag>@<sha7>``."""
    return f"REL-{repo_name}-{tag}@{sha[:7]}"


def version_of(tag: str) -> str:
    """The version text a tag stands for: the tag without its ``v``."""
    return tag[1:] if tag.startswith("v") else tag


@dataclass
class ReleaseFacts:
    """What a collector read (design section 2, Collect). Plain data, so a dry run can print it and a test can build
    one by hand. ``patches`` holds per file the added lines and the count of removed lines; ``manifests`` the text of
    each changed manifest at both commits; ``review`` the freshness facts of the evidence file's ``reviewed_sha``."""
    repo: str
    from_tag: str
    to_ref: str
    mode: str = "git"                       # git (local clone) | api (GitHub GETs)
    from_sha: str | None = None
    to_sha: str | None = None
    main_ref: str = "main"
    on_main: bool | None = None
    from_is_ancestor: bool | None = None
    tag: str | None = None
    tag_given: bool = False
    tag_at: str | None = None               # the commit an existing tag names; None when the tag does not exist
    latest_tag: str | None = None           # the highest vX.Y.Z tag reachable on main (None: not read)
    version_path: str = ""
    version_text: str | None = None
    prs: list = field(default_factory=list)       # [{n, title, labels, files, sha}]
    loose: list = field(default_factory=list)     # [{sha, subject, commits}]
    files: list = field(default_factory=list)     # [{path, status, previous}]
    patches: dict = field(default_factory=dict)   # path -> {"added": [lines], "removed": int}
    manifests: dict = field(default_factory=dict)  # path -> {"from": text | None, "to": text | None}
    files_complete: bool = True
    checks: str = "not read"
    evidence_path: str = ""
    evidence_text: str | None = None
    review: dict | None = None              # {reviewed_sha, ancestor, changed: [paths]}
    images: list = field(default_factory=list)    # [{file, role, caption, alt, id, error}]
    compare_url: str = ""
    calls: int = 0
    notes: list = field(default_factory=list)     # what the collector could not read, one line each

    def to_json(self) -> dict:
        return asdict(self)


def canonical_json(obj: object) -> str:
    """Sorted keys, no spaces, UTF-8 text: the form the content hash covers."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def content_sha(block: dict, image_ids: list[str] | tuple[str, ...]) -> str:
    """SHA-256 of the block's canonical JSON without ``content_sha`` and ``confirm``, plus the image ids in order."""
    body = {k: v for k, v in block.items() if k not in ("content_sha", "confirm")}
    text = canonical_json({"release": body, "images": list(image_ids)})
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def face_of(title: str, body: str, options) -> dict:
    """What the card shows beyond the payloads: the title, a hash of the body (the commands to copy are there) and the
    options. It goes into the block before ``content_sha``, so an edit of any of them breaks the hash."""
    return {"title": title, "body_sha": hashlib.sha256(body.encode("utf-8")).hexdigest(),
            "options": [[o.id, o.label, bool(o.recommended)] for o in options]}


def address_of(version: dict, app_name: str) -> str:
    """Where the card's close reads the version (proposed wording)."""
    kind = version.get("kind")
    if kind == "self":
        return "this desk"
    if kind == "http":
        return str(version.get("url") or "")
    return "you"


def publish_payload(block: dict) -> str:
    """The Publish action (design section 2, What the digest binds; proposed wording, O7)."""
    repo, tag, sha = block.get("repo"), block.get("tag"), block.get("tag_sha")
    version = block.get("version") if isinstance(block.get("version"), dict) else {}
    allow = block.get("allow") or []
    who = block.get("hub") or "owner"
    first = f"publish {repo} {tag} at {sha}."
    if allow:
        second = f"{who} may run: {', '.join(allow)} for {block.get('confirm_hours')} hours."
    else:
        second = "you press Publish yourself; no agent runs anything."
    third = f"Closes when {address_of(version, str(block.get('app')))} reports {version.get('expect')}."
    return f"{first} {second} {third} Card content {block.get('content_sha')}."


HOLD_PAYLOAD = "nothing is published; the card closes."
CHANGES_PAYLOAD = "nothing is published; your note goes to the hub; the card closes."


def payloads(block: dict) -> dict[str, str]:
    """``extra.payloads``: the action text of each option (``cards.payload_text`` reads it)."""
    return {PUBLISH: publish_payload(block), HOLD: HOLD_PAYLOAD, CHANGES: CHANGES_PAYLOAD}


def block_problem(block: object) -> str | None:
    """Why ``extra.release`` is not a well-formed release block, or None (form only; the content hash is separate)."""
    if not isinstance(block, dict):
        return "extra.release is not a mapping"
    if block.get("schema") != SCHEMA:
        return f"extra.release.schema is not {SCHEMA}"
    for key in ("app", "repo", "platform", "tag", "tag_sha", "hub", "content_sha"):
        if not isinstance(block.get(key), str) or not block.get(key):
            return f"extra.release.{key} is missing"
    repo = block["repo"]
    if repo.count("/") != 1 or not all(safe_name(p) for p in repo.split("/")):
        return "extra.release.repo is not owner/name"
    if not TAG_RE.fullmatch(block["tag"]):
        return "extra.release.tag is not vX.Y.Z"
    if not SHA_RE.fullmatch(block["tag_sha"]):
        return "extra.release.tag_sha is not a 40-hex commit"
    if not HEX64_RE.fullmatch(block["content_sha"]):
        return "extra.release.content_sha is not 64 hex"
    allow = block.get("allow")
    if not isinstance(allow, list) or not all(isinstance(a, str) and a for a in allow):
        return "extra.release.allow is not a list of command names"
    version = block.get("version")
    if not isinstance(version, dict) or version.get("kind") not in ("self", "http", "manual") \
            or not isinstance(version.get("expect"), str):
        return "extra.release.version is not {kind, expect}"
    face = block.get("face")
    if not isinstance(face, dict) or not isinstance(face.get("title"), str) \
            or not HEX64_RE.fullmatch(str(face.get("body_sha"))) or not isinstance(face.get("options"), list):
        return "extra.release.face is not {title, body_sha, options}"
    hours = block.get("confirm_hours")
    if not isinstance(hours, int) or isinstance(hours, bool) or not 1 <= hours <= CONFIRM_HOURS_MAX:
        return f"extra.release.confirm_hours is not 1 to {CONFIRM_HOURS_MAX}"
    return None


def is_release(item) -> bool:
    """A release card: source ``release`` with a release block (the rule is never keyed on the class word alone)."""
    extra = item.extra if isinstance(getattr(item, "extra", None), dict) else {}
    return getattr(item, "source", None) == SOURCE and isinstance(extra.get("release"), dict)
