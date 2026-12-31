"""``build(facts, app, ...)``: the release card draft, pure (design section 2). It never reads the network, the store
or the clock (``now`` is passed in) and never runs a model. ``draft.refusals`` lists every reason a real card is
refused; the dry run prints them and exits 3. ``to_item`` is the store item; ``file`` (in ``dragonos.release.file``)
writes it.

Card wording other than the option labels is proposed (design O7)."""
from __future__ import annotations

from dataclasses import dataclass, field

from dragonos.release import evidence as _evidence
from dragonos.release import flags as _flags
from dragonos.release import rollback as _rollback
from dragonos.release.model import (BODY_MAX, CLASS, KIND, MAIN_REFS, MAX_PR_LINES, OPTIONS, PAYLOAD_MAX, PUBLISH, SCHEMA,
                                    SOURCE, TAG_RE, WHY_MAX, ReleaseFacts, content_sha, face_of, item_id, payloads,
                                    safe_name, version_of)
from dragonos.store.items import Item, Option

GROUPS = ("Customer-visible", "Internal", "Fixes")
LOOSE_GROUP = "Not from a PR"
LABEL_GROUPS = {"fix": "Fixes", "customer-visible": "Customer-visible", "internal": "Internal"}
FIX_PREFIXES = ("fix", "hotfix", "bug")
FLAG_SHORT = {"database": "database", "auth": "sign-in", "payments": "payments", "text": "text", "deps": "deps"}
TITLE_CLIP = 120


@dataclass
class CardDraft:
    app: str
    id: str
    question: str
    why: str
    body: str
    options: list = field(default_factory=list)      # [Option]
    block: dict = field(default_factory=dict)
    payloads: dict = field(default_factory=dict)
    images: list = field(default_factory=list)       # facts.images entries that passed
    refusals: list = field(default_factory=list)
    project: str | None = None
    notes: list = field(default_factory=list)


def group_of(pr: dict, customer_paths) -> str:
    """First rule that matches: a label (fix, customer-visible, internal); a title starting fix, hotfix or bug; a file
    under the app's customer paths; else Internal."""
    for label in pr.get("labels") or []:
        if str(label).lower() in LABEL_GROUPS:
            return LABEL_GROUPS[str(label).lower()]
    title = str(pr.get("title") or "").strip().lower()
    if title.startswith(FIX_PREFIXES):
        return "Fixes"
    if any(_flags._any(p, customer_paths) for p in pr.get("files") or []):
        return "Customer-visible"
    return "Internal"


def _flag_title(name: str, customer_facing: bool) -> str:
    if name == "text" and not customer_facing:
        return _flags.OWNER_TEXT_TITLE
    return _flags.FLAG_TITLES[name]


def _checks_word(checks: str) -> str:
    return "green" if checks == "success" else checks


def build(facts: ReleaseFacts, app, *, enabled: bool, configured: bool = True, hub: str | None = None,
          confirm_hours: int = 4, now: str, by: str = "dragonos", open_items: list | None = None,
          max_open: int = 5, owner: str = "") -> CardDraft:
    """The draft. ``app`` is a ``config.ReleaseApp``; ``open_items`` the store's release items that wait or are in
    progress (None in a dry run: the store is not read)."""
    tag = facts.tag or ""
    sha = facts.to_sha or ""
    repo_name = facts.repo.split("/")[-1]
    # a rename's old path counts too: moving a file out of a watched folder is a change to that folder
    paths = list(dict.fromkeys([f["path"] for f in facts.files]
                               + [f["previous"] for f in facts.files if f.get("previous")]))
    flags = _flags.detect(paths, facts.patches, facts.manifests, facts.files_complete, platform=app.platform,
                          customer_paths=app.customer_paths, extra=dict(app.flags))
    prs = []
    for pr in facts.prs:
        hit = [n for n in _flags.FLAG_ORDER if set(pr.get("files") or []) & set(flags[n]["hits"])]
        prs.append({"n": pr.get("n"), "title": _evidence.clean(pr.get("title"), TITLE_CLIP),
                    "group": group_of(pr, app.customer_paths), "flags": hit})
    loose = [{"sha7": str(c.get("sha"))[:7], "subject": _evidence.clean(c.get("subject"), TITLE_CLIP),
              "commits": int(c.get("commits") or 1)} for c in facts.loose]
    ev = _evidence.parse(facts.evidence_text, tag=tag or None, from_tag=facts.from_tag)
    ev_dir = app.evidence.split("{tag}")[0]
    fresh, stale_n = _evidence.fresh(facts.review, ev_dir)
    images = [i for i in facts.images if i.get("id") and not i.get("error")]
    image_ids = [i["id"] for i in images]
    version = app.version_spec()
    block_version = {"kind": version.get("kind", "manual"), "expect": version_of(tag) if tag else ""}
    allow = list(app.publish_commands)
    db_yes = flags["database"]["state"] == "yes"
    rollback_text = _rollback.text(app.platform, previous_tag=facts.from_tag, own=app.rollback,
                                   database_changed=db_yes)
    checks = _checks_word(facts.checks)
    verdict = str(ev.front.get("verdict") or "")
    holds = _evidence.holds_back(ev)
    evidence_ok = not ev.missing and not ev.problems
    recommended = PUBLISH if (checks == "green" and evidence_ok and fresh and verdict == "publish" and not holds
                              and all(not i.get("error") for i in facts.images)) else "hold"
    yes = [FLAG_SHORT[n] for n in _flags.FLAG_ORDER if flags[n]["state"] == "yes"]
    why = _why(len(prs), len(loose), yes, checks, ev, fresh, holds)
    block = {
        "schema": SCHEMA, "app": app.name, "repo": facts.repo, "platform": app.platform,
        "from_tag": facts.from_tag, "from_sha": facts.from_sha or "", "tag": tag, "tag_sha": sha,
        "hub": hub or "owner", "allow": allow, "confirm_hours": confirm_hours, "version": block_version,
        "prs": prs, "loose": loose,
        "flags": {n: {"state": flags[n]["state"], "hits": flags[n]["hits"], "line": flags[n]["line"]}
                  for n in _flags.FLAG_ORDER},
        "evidence": {"path": facts.evidence_path, **{k: ev.sections.get(k, _evidence.MISSING)
                                                       for k, _ in _evidence.SECTIONS}},
        "review": {"reviewed_sha": str(ev.front.get("reviewed_sha") or ""),
                   "reviewer": _evidence.clean(ev.front.get("reviewer"), 80), "verdict": verdict,
                   "read": ev.sections.get("read", _evidence.MISSING),
                   "hold_back": ev.sections.get("hold_back", _evidence.MISSING), "fresh": fresh},
        "checks": checks, "rollback": rollback_text, "why": why,
        "built": {"at": now, "by": by, "files_complete": facts.files_complete},
    }
    question = f"Publish {app.name} {tag or '(no tag)'}?"
    options = [Option(oid, label, recommended=oid == recommended) for oid, label in OPTIONS]
    body = _body(facts, app, block, flags, ev, fresh, stale_n, images, rollback_text)
    block["face"] = face_of(question, body, options)   # the body is bound too, not only the payloads
    block["content_sha"] = content_sha(block, image_ids)
    texts = payloads(block)
    draft = CardDraft(app=app.name, id=item_id(repo_name, tag or "v0.0.0", sha or "0" * 40), question=question,
                      why=why, body=body, options=options, block=block, payloads=texts, images=images,
                      project=app.project, notes=list(facts.notes))
    draft.refusals = _refusals(facts, app, draft, ev, fresh, stale_n, enabled=enabled, configured=configured,
                               open_items=open_items, max_open=max_open, owner=owner)
    return draft


def _why(n_prs: int, n_loose: int, yes: list[str], checks: str, ev, fresh: bool, holds: bool) -> str:
    parts = [f"{n_prs} PR{'s' if n_prs != 1 else ''}" + (f", {n_loose} not from a PR" if n_loose else "")]
    parts.append("flags: " + ", ".join(yes) if yes else "flags: no match")
    parts.append(f"CI {checks}")
    if "file" in ev.missing:
        parts.append("no evidence")
    elif not fresh:
        parts.append("review stale")
    else:
        parts.append("review holds back" if holds else "review holds nothing back")
    text = " · ".join(parts)
    return text if len(text) <= WHY_MAX else text[:WHY_MAX - 1] + "…"


def _body(facts, app, block, flags, ev, fresh, stale_n, images, rollback_text) -> str:
    sha = facts.to_sha or ""
    where = "on main" if facts.on_main else "NOT on main"
    lines = [f"RELEASE {app.name} {block['tag'] or '(no tag)'}",
             f"{facts.repo} at {sha[:12]} {where}. Previous release {facts.from_tag}.", facts.compare_url, ""]
    prs, loose = block["prs"], block["loose"]
    lines.append(f"CONTENTS: {len(prs)} PR{'s' if len(prs) != 1 else ''}, {len(loose)} commit"
                 f"{'s' if len(loose) != 1 else ''} from no PR (read by DragonOS)")
    shown = 0
    total = len(prs) + len(loose)
    for group in GROUPS:
        members = [p for p in prs if p["group"] == group]
        if not members:
            continue
        lines.append(group)
        for p in members:
            if shown < MAX_PR_LINES:
                lines.append(f"  #{p['n']} {p['title']}")
                shown += 1
    if loose:
        lines.append(LOOSE_GROUP)
        for c in loose:
            if shown < MAX_PR_LINES:
                more = f" (+{c['commits']} commits)" if c["commits"] > 1 else ""
                lines.append(f"  {c['sha7']} {c['subject']}{more}")
                shown += 1
    if total > shown:
        lines.append(f"  and {total - shown} more: {facts.compare_url}")
    lines += ["", f"FLAGS (read by DragonOS; {_flags.HEADING_NOTE})"]
    for n in _flags.FLAG_ORDER:
        lines.append(f"  {_flag_title(n, app.customer_facing)}: {flags[n]['line']}")
    if not facts.files_complete:
        lines.append("  The diff was not fully read; a flag with no match reads unknown.")
    lines += ["", _images_line(images, facts.images), ""]
    lines.append("TEST EVIDENCE (written by the hub; not checked by DragonOS)")
    if "file" in ev.missing:
        lines.append(f"  {_evidence.MISSING}: {facts.evidence_path or 'docs/releases/<tag>.md'} at {sha[:7]}")
    else:
        for key, head in _evidence.SECTIONS:
            lines.append(f"  {head}: {block['evidence'][key]}")
        for problem in ev.problems:
            lines.append(f"  Front matter: {problem}")
    lines.append(f"  CI on {sha[:7]}: {block['checks']} (read by DragonOS)")
    lines.append("")
    review = block["review"]
    if "file" in ev.missing:
        lines += ["REVIEW", f"  {_evidence.MISSING}"]
    else:
        if fresh:
            lines.append(f"REVIEW (written by the hub's reviewer on {review['reviewed_sha'][:7]}; only "
                         f"{app.evidence.split('{tag}')[0].rstrip('/')} changed since)")
        elif stale_n > 0:
            lines.append(f"REVIEW STALE: {stale_n} files changed after the review")
        elif stale_n == -2:
            lines.append("REVIEW STALE: too many files changed after the review to read them all")
        else:
            lines.append("REVIEW STALE: the reviewed commit is not an ancestor of the release commit")
        lines.append(f"  Reviewer: {review['reviewer'] or _evidence.MISSING}; verdict: {review['verdict'] or _evidence.MISSING}")
        lines.append(f"  Read: {review['read']}")
        lines.append(f"  Would hold back: {review['hold_back']}")
    lines += ["", _rollback.heading(app.rollback_verified), f"  {rollback_text}", ""]
    lines += _publish_path(app, block, facts)
    body = "\n".join(lines)
    if len(body) > BODY_MAX:
        body = body[:BODY_MAX - 40].rstrip() + f"\n… cut at {BODY_MAX} characters"
    return body


def _images_line(images: list, all_images: list) -> str:
    if not all_images:
        return "IMAGES: none"
    words = []
    for i in images:
        word = i.get("role", "").capitalize() or "Image"
        words.append(f"{word}: {i['caption']}" if i.get("caption") else word)
    bad = [f"{_evidence.clean(i['file'], 120)}: {_evidence.clean(i['error'], 120)}" for i in all_images
           if i.get("error")]
    text = f"IMAGES: {len(images)}" + (f" ({', '.join(words)})" if words else "")
    return text + ("; refused: " + "; ".join(bad) if bad else "")


def _publish_path(app, block, facts) -> list[str]:
    tag, sha = block["tag"], block["tag_sha"]
    expect = block["version"]["expect"]
    hours = block["confirm_hours"]
    out = ["PUBLISH PATH"]
    if block["allow"]:
        if app.platform == "box":
            out += ["  Scripted: tag push, then the box deploy. Run by: you, after you confirm:",
                    f"    git push origin {sha}:refs/tags/{tag}        (any clone)",
                    f"    sudo dragonos-release --tag {tag}            (on the box)"]
        else:
            out.append(f"  Scripted: {', '.join(block['allow'])}. Run by: {block['hub']}, after you confirm.")
    else:
        out.append("  You press Publish on the app host yourself; no agent runs anything.")
    kind = block["version"]["kind"]
    if kind == "self":
        close = f"Closes when this desk reports {expect} at {sha[:7]}."
    elif kind == "http":
        close = f"Closes when {app.version_spec().get('url')} reports {expect}."
    else:
        close = f"After Publish a second card asks whether {app.name} {tag} is live; your answer closes both."
    life = f" The confirmation lasts {hours} hours." if block["allow"] else \
        f" Not seen within {app.timeout_minutes} minutes: the card closes as failed."
    out.append(f"  {close}{life}")
    return out


def _refusals(facts, app, draft, ev, fresh, stale_n, *, enabled, configured, open_items, max_open, owner) -> list:
    out = []
    if not enabled:
        out.append("releases are off (config releases.enabled: false)")
    if not configured:
        out.append(f"app {app.name} is not configured under releases.apps")
    if owner and facts.repo.split("/")[0].lower() != owner.lower():
        out.append(f"repo {facts.repo} does not belong to releases.owner {owner}")
    for note in facts.notes:
        if "not found" in note or "did not resolve" in note:
            out.append(note)
    if not TAG_RE.fullmatch(facts.from_tag or ""):
        out.append(f"from-tag {facts.from_tag} is not of the form vX.Y.Z"
                   + (f" (fix: --from {facts.latest_tag})" if facts.latest_tag else ""))
    elif facts.latest_tag is None:
        out.append("the release tags on main could not be read (fix: git fetch --tags in the clone, or give the token "
                   "read access to the repo's tags)")
    elif facts.latest_tag != facts.from_tag:
        out.append(f"from-tag {facts.from_tag} is not the latest release tag on main (fix: --from {facts.latest_tag})")
    if facts.main_ref not in MAIN_REFS:
        out.append(f"main ref {facts.main_ref} is not the configured main (fix: leave out --main)")
    if facts.from_sha and facts.to_sha:
        if facts.from_is_ancestor is not True:
            out.append(f"{facts.from_tag} is not an ancestor of {facts.to_sha[:12]}")
        if facts.on_main is not True:
            out.append(f"ref not on main: {facts.to_ref} ({facts.to_sha[:12]}) is not on {facts.main_ref}")
    tag = facts.tag
    bumped = True
    if facts.version_path and facts.version_text is None:
        out.append(f"no version found in {facts.version_path}")
    elif facts.version_text is not None and facts.version_text == version_of(facts.from_tag):
        bumped = False
        out.append(f"version not bumped: {facts.version_path} says {facts.version_text}, the same as "
                   f"{facts.from_tag}")
    if not tag:
        out.append("no tag: give --tag or a version_file")
    elif not bumped and not facts.tag_given:
        pass   # the tag came from the unbumped version: "version not bumped" says it all
    else:
        if not TAG_RE.fullmatch(tag) or not safe_name(tag):
            out.append(f"tag {tag} is not of the form vX.Y.Z")
        elif tag == facts.from_tag and (facts.tag_given or bumped):
            out.append(f"tag {tag} equals the from-tag")
        if facts.tag_at and facts.tag_at != facts.to_sha:
            out.append(f"tag {tag} already exists at {facts.tag_at[:12]}, not at the release commit")
        if bumped and facts.version_text is not None and facts.version_text != version_of(tag):
            out.append(f"the version in the code is {facts.version_text}, the tag says {version_of(tag)}")
    if draft.block["checks"] != "green":
        out.append(f"CI on the release commit is not green ({draft.block['checks']})")
    if "file" in ev.missing:
        out.append(f"no evidence file: {facts.evidence_path or 'docs/releases/<tag>.md'} is missing at the "
                   "release commit")
    else:
        out += [f"evidence: {m} is {_evidence.MISSING}" for m in ev.missing]
        out += [f"evidence: {p}" for p in ev.problems]
        if not fresh:
            out.append(f"REVIEW STALE: {stale_n} files changed after the review" if stale_n > 0
                       else "REVIEW STALE: too many files changed after the review to read them all" if stale_n == -2
                       else "review: the reviewed commit is not an ancestor of the release commit")
    out += [f"image {_evidence.clean(i['file'], 120)}: {_evidence.clean(i['error'], 120)}" for i in facts.images
            if i.get("error")]
    if len(f"Publish: {draft.payloads[PUBLISH]}") > PAYLOAD_MAX:
        out.append(f"the publish payload is over {PAYLOAD_MAX} characters and would be trimmed")
    if open_items is not None:
        live = [i for i in open_items if i.state in ("needs-owner", "in-progress")]
        same = [i for i in live if str(i.extra.get("release", {}).get("repo", "")).lower() == facts.repo.lower()]
        if any(i.state == "in-progress" for i in same):
            out.append(f"a release of {facts.repo} is in progress")
        superseded = [i for i in same if i.state == "needs-owner"]
        if len(live) - len(superseded) >= max_open:
            out.append(f"max_open reached: {len(live) - len(superseded)} release cards wait or are in progress")
    return out


def to_item(draft: CardDraft) -> Item:
    """The store item for the draft (``needs-owner``, built by ``dragonos``)."""
    return Item(id=draft.id, kind=KIND, state="needs-owner", title=draft.question, body=draft.body,
                project=draft.project, source=SOURCE, klass=CLASS, major=False,
                options=[Option(o.id, o.label, o.recommended) for o in draft.options],
                extra={"release": draft.block, "payloads": dict(draft.payloads)})
