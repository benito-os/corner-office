"""The role agents' output contracts (Hubs build Phase 8, spec §5.4, §5.5): a vendored subset of claude-home
``agents/check_outputs.py``.

The rules for ``hubs.role-proposals/1``, ``hubs.opportunities-card/1``, ``hubs.hit-rate/1`` and ``hubs.monday-card/1``
are the source's, unchanged and in the source's order, with one deviation: the business tables come from config
``roles.businesses`` through ``configure`` (see "Text rules" below), and a business with no rules there fails
closed; the money rule applies to every text, with or without a business; ``NAME_RE`` is used with
``fullmatch``. Left out: the reviewer record (``hubs.review/1``: DragonOS does
not read it, so ``check`` calls its schema unknown), the agent-definition frontmatter checks (the definitions and their
model choices stay in claude-home) and the command line. Re-vendor when the source changes;
``tests/roles/test_contracts.py::test_vendored_contracts_match_the_snapshot`` pins this file's sha256.

The numbers are starting values: 3 proposals per card, a 14-day expiry, 10
declines in a row, one card per ISO week.
"""
from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path

ROLE_PROPOSALS = "hubs.role-proposals/1"
OPPORTUNITIES = "hubs.opportunities-card/1"
REVIEW = "hubs.review/1"
HIT_RATE = "hubs.hit-rate/1"
MONDAY = "hubs.monday-card/1"

# Starting values.
EXPIRY_DAYS = 14
MAX_PROPOSALS = 3
PAUSE_STREAK = 10
SMALL_PR_FILES = 5
SMALL_PR_LINES = 100
RETIRE_DAYS = 30

PROPOSING_ROLES = ("growth-officer", "cto")
WAKE_KINDS = {"growth-officer": {"release", "customer-mail", "weekly"},
              "cto": {"release", "large-work", "manual-step-x3"}}
TRIGGER_KINDS = {"growth-officer": {"release", "customer-mail"},
                 "cto": {"release", "large-work", "manual-step-x3"}}
EFFORTS = {"small", "medium", "large"}
# DragonOS card classes: the gated (card-only, always hold) set, plus "other" for lines that change nothing alone.
GATED = {"money", "listing", "pricing", "customer-text", "config", "release"}
CLASSES = GATED | {"other"}
PROPOSAL_CLASSES = {"other", "config"}     # money, listings, prices, customer-text, release: escalation only
PROPOSAL_OPTIONS = ["accept", "decline", "later"]
LINE_OPTIONS = ["approve", "decline"]
DRAFT_KINDS = {"reply", "page-copy", "post", "release-note"}
AUDIENCES = {"customer", "internal"}
ESCALATION_KINDS = {"untrusted-request", "gated-class", "needs-owner", "rule-blocks", "fix-failed-twice",
                    "architecture", "security"}
ANSWERS = ("accepted", "declined", "expired", "dropped-by-cap")
LINE_KINDS = {"pickup-drift", "carry-over", "rule-change", "routing-rule", "new-hub", "retire-hub", "role-brief",
              "escalation-review", "memory-unused"}
CONFIG_KINDS = {"rule-change", "routing-rule", "role-brief", "new-hub", "retire-hub", "memory-unused"}
HUB_CRITERIA = {"own-repo-and-target", "own-customers-or-releases", "steady-three-weeks", "parent-split",
                "different-rules"}
ESCALATION_VERDICTS = {"fit", "too-loose", "too-tight"}
FINDING_SEVERITIES = {"blocker", "should-fix", "nit"}
BUSINESS_HUBS: dict[str, str] = {}   # a business hub keeps its text rules even with business: null (``configure``)

# Vendored copy of the hub policy hook's name rule (scripts/policy_hook.py _NAME) and the source's regexes.
NAME = r"[a-z0-9][a-z0-9-]{1,39}"
NAME_RE = re.compile(rf"^{NAME}$")   # DragonOS: used with fullmatch ("$" would let a trailing newline through)
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+$")
PR_URL_RE = re.compile(r"^https://github\.com/([^/\s]+/[^/\s]+)/pull/([0-9]+)$")

EFFORT_LEVELS = {"low", "medium", "high", "xhigh"}   # "max" exists; nothing runs at max unless the owner asks

# Text rules for business hubs (seatbelts: the owner still reads every draft). They come from config ``roles.businesses`` through
# ``configure`` (empty until then: no business text rule applies). The money rule is the source's.
BUSINESS_WORDS: dict[str, tuple[str, ...]] = {}           # business -> words refused (whole words, any case)
BUSINESS_PATTERNS: dict[str, tuple[re.Pattern, ...]] = {}   # business -> regexes refused
MONEY_RE = re.compile(r"(\$\s?\d|\bUSD\b|\bEUR\b|€\s?\d|£\s?\d)")


def configure(businesses: dict) -> None:
    """Set the business tables from config ``roles.businesses`` (``{business: {hubs, words, patterns}}``)."""
    BUSINESS_HUBS.clear()
    BUSINESS_WORDS.clear()
    BUSINESS_PATTERNS.clear()
    for business, rule in (businesses or {}).items():   # None (not configured): no business has rules
        for hub in rule.get("hubs") or ():
            BUSINESS_HUBS[hub] = business
        BUSINESS_WORDS[business] = tuple(rule.get("words") or ())
        BUSINESS_PATTERNS[business] = tuple(re.compile(x) for x in rule.get("patterns") or ())


class Problems(list):
    def add(self, where: str, problem: str, fix: str) -> None:
        self.append(f"{where}: {problem}; fix: {fix}")


def _date(value) -> dt.date | None:
    if not isinstance(value, str):
        return None
    try:
        return dt.date.fromisoformat(value)
    except ValueError:
        return None


def iso_week(day: dt.date) -> str:
    y, w, _ = day.isocalendar()
    return f"{y}-W{w:02d}"


def _text(value) -> bool:
    return isinstance(value, str) and value.strip() != ""


def _int(value, low: int = 1) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= low


def _str_list(value, *, nonempty: bool = True) -> bool:
    return isinstance(value, list) and all(_text(x) for x in value) and (bool(value) or not nonempty)


def _key(value):
    """A hashable stand-in for any JSON value (so odd shapes report, never raise)."""
    return value if isinstance(value, (str, int, float, bool, type(None))) else json.dumps(value, sort_keys=True)


def text_problems(text: str, business: str | None) -> list[str]:
    """Rule breaks in one piece of text for a business (None: no business rules). DragonOS: fails closed, so a
    business with no rules in config ``roles.businesses`` is itself a rule break."""
    out = []
    low = text.lower()
    if business is not None and business not in BUSINESS_WORDS:
        out.append(f"business {business!r} has no text rules (fix: add it to roles.businesses)")
    for term in BUSINESS_WORDS.get(business, ()) if business is not None else ():
        if re.search(rf"\b{re.escape(term.lower())}\b", low):
            out.append(f"refused word {term!r} ({business} rules)")
    for pattern in BUSINESS_PATTERNS.get(business, ()) if business is not None else ():
        if pattern.search(text):
            out.append(f"text matching a refused pattern ({business} rules)")
    if MONEY_RE.search(text):   # DragonOS: for every reply, a business or not (businesses: {} keeps it on)
        out.append("a money or price figure (prices and money are the owner's, gated)")
    return out


def business_of(hub, business) -> str | None:
    if isinstance(business, str) and business:
        return business
    return BUSINESS_HUBS.get(hub) if isinstance(hub, str) else None


# -- proposals -------------------------------------------------------------------------------------------------
def check_proposal(p, role: str, where: str, probs: Problems, *, filed: dt.date | None = None,
                   business: str | None = None) -> None:
    if not isinstance(p, dict):
        probs.add(where, "a proposal is not an object", "write each proposal as a JSON object")
        return
    if not _text(p.get("id")):
        probs.add(where, "no id", f"set id to {role}-<hub>-<filed>-r<run>-<rank>")
    if not _int(p.get("rank")):
        probs.add(where, "rank is not a number", "rank proposals 1, 2, 3 (best first)")
    title = p.get("title")
    if not _text(title) or len(title) > 120:
        probs.add(where, "title missing or over 120 characters", "give one short line")
    trig = p.get("trigger")
    if not isinstance(trig, dict) or _key(trig.get("kind")) not in TRIGGER_KINDS[role]:
        probs.add(where, f"no valid trigger (role {role} may name {sorted(TRIGGER_KINDS[role])})",
                  "no trigger, no proposal: name the release, customer mail, landed work or thrice-done step, "
                  "or drop the proposal")
    elif not _text(trig.get("ref")) or not _text(trig.get("evidence")):
        probs.add(where, "trigger has no ref or evidence", "give the tag, PR, pointer or ledger lines and one line "
                  "of evidence")
    if not _text(p.get("proposal")):
        probs.add(where, "proposal text is empty", "say what to do and why in two to four lines")
    if _key(p.get("effort")) not in EFFORTS:
        probs.add(where, f"effort {p.get('effort')!r} is not one of {sorted(EFFORTS)}", "set effort")
    cls = _key(p.get("class"))
    if cls not in PROPOSAL_CLASSES:
        probs.add(where, f"class {p.get('class')!r} is not one of {sorted(PROPOSAL_CLASSES)}",
                  "money, listings, prices, customer-text and releases are escalations for the owner, not proposals")
    approve = p.get("owner_must_approve")
    if not _str_list(approve):
        probs.add(where, "owner_must_approve is empty", "list what the owner would have to approve (at least "
                  "'Accept on the Opportunities card')")
    elif p.get("effort") == "large" and not any(a.lower().startswith("start") for a in approve):
        probs.add(where, "large work without a start approval", "add 'Start this work' to owner_must_approve")
    if p.get("options") != PROPOSAL_OPTIONS:
        probs.add(where, f"options must be {PROPOSAL_OPTIONS}", "the owner accepts, declines or defers each proposal")
    if p.get("recommended") != "none":
        probs.add(where, "recommended must be 'none'", "no option is recommended, so no unanswered rule takes one")
    pf, pe = _date(p.get("filed")), _date(p.get("expires"))
    if pf is None or pe is None:
        probs.add(where, "filed or expires is not a YYYY-MM-DD date", "write both dates")
    else:
        if pe != pf + dt.timedelta(days=EXPIRY_DAYS):
            probs.add(where, f"expires {pe} is not filed + {EXPIRY_DAYS} days", f"set expires to "
                      f"{pf + dt.timedelta(days=EXPIRY_DAYS)}")
        if filed is not None and pf != filed:
            probs.add(where, f"filed {pf} differs from the file's filed {filed}", "use the run's date")
    for field in ("title", "proposal"):
        if _text(p.get(field)):
            for msg in text_problems(p[field], business):
                probs.add(f"{where}.{field}", msg, "rewrite without it")


def _check_ranks(items, where: str, probs: Problems) -> None:
    ranks = [p.get("rank") for p in items if isinstance(p, dict)]
    if ranks != list(range(1, len(items) + 1)):
        probs.add(where, f"ranks {ranks} are not 1..{len(items)} in order", "list proposals best first, ranked "
                  "1, 2, 3")


def _check_hub(doc: dict, probs: Problems):
    hub = doc.get("hub")
    if not isinstance(hub, str) or not NAME_RE.fullmatch(hub):
        probs.add("hub", f"{hub!r} is not a hub slug", "use the hub's lowercase slug")
        return None
    return hub


def check_role_proposals(doc: dict) -> Problems:
    probs = Problems()
    role = _key(doc.get("role"))
    if role not in PROPOSING_ROLES:
        probs.add("role", f"{role!r} is not a proposing role", f"use one of {list(PROPOSING_ROLES)}")
        return probs
    hub = _check_hub(doc, probs)
    raw_business = doc.get("business")
    if raw_business is not None and not (isinstance(raw_business, str) and NAME_RE.fullmatch(raw_business)):
        probs.add("business", f"{raw_business!r} is not a slug or null", "use the business slug or null")
        raw_business = None
    if hub in BUSINESS_HUBS and raw_business not in (None, BUSINESS_HUBS[hub]):
        probs.add("business", f"{raw_business!r} for business hub {hub}", f"use {BUSINESS_HUBS[hub]}")
    business = business_of(hub, raw_business)
    filed = _date(doc.get("filed"))
    if filed is None:
        probs.add("filed", "not a YYYY-MM-DD date", "write the run's date")
    run = doc.get("run")
    if not _int(run):
        probs.add("run", f"{run!r}", "number the day's runs from 1")
    woke = doc.get("woke_for")
    if not isinstance(woke, dict) or _key(woke.get("kind")) not in WAKE_KINDS[role] or not _text(woke.get("ref")):
        probs.add("woke_for", f"kind must be one of {sorted(WAKE_KINDS[role])} with a ref",
                  "copy what woke the run from the hub's dispatch")
    if not _str_list(doc.get("inputs_read")):
        probs.add("inputs_read", "empty", "list the files and refs read")
    if "gated_classes" in json.dumps(doc.get("proposals")):
        probs.add("proposals", "gated_classes is gone", "use one class per proposal")
    props = doc.get("proposals")
    if not isinstance(props, list):
        probs.add("proposals", "not a list", "write a list (it may be empty)")
        props = []
    if len(props) > MAX_PROPOSALS:
        probs.add("proposals", f"{len(props)} proposals", f"keep the best {MAX_PROPOSALS}")
    if not props and not _text(doc.get("no_proposal_reason")):
        probs.add("no_proposal_reason", "empty while there are no proposals", "say why (no trigger, or which "
                  "input was missing)")
    _check_ranks(props, "proposals", probs)
    ids, by_id = [], {}
    for i, p in enumerate(props):
        check_proposal(p, role, f"proposals[{i}]", probs, filed=filed, business=business)
        if isinstance(p, dict):
            pid = _key(p.get("id"))
            ids.append(pid)
            by_id[pid] = p
            want = f"{role}-{hub}-{doc.get('filed')}-r{run}-{p.get('rank')}"
            if pid != want:
                probs.add(f"proposals[{i}].id", f"{p.get('id')!r}", f"use {want}")
    if len(set(ids)) != len(ids):
        probs.add("proposals", "duplicate ids", "give each proposal its own id")
    escalations = doc.get("escalations", [])
    if not isinstance(escalations, list):
        probs.add("escalations", "not a list", "write a list")
        escalations = []
    esc_by_id = {}
    for i, e in enumerate(escalations):
        w = f"escalations[{i}]"
        if not isinstance(e, dict) or _key(e.get("kind")) not in ESCALATION_KINDS or not _text(e.get("note")) \
                or not _text(e.get("id")):
            probs.add(w, "needs id, kind and note", f"kind from {sorted(ESCALATION_KINDS)}")
            continue
        esc_by_id[e["id"]] = e
        if e["kind"] == "gated-class" and _key(e.get("class")) not in GATED:
            probs.add(w, f"class {e.get('class')!r}", f"name the gated class, one of {sorted(GATED)}")
    drafts = doc.get("drafts", [])
    if not isinstance(drafts, list):
        probs.add("drafts", "not a list", "write a list")
        drafts = []
    if role == "cto" and drafts:
        probs.add("drafts", "the CTO wrote drafts", "leave copy to the growth officer")
    draft_ids = set()
    for i, d in enumerate(drafts):
        w = f"drafts[{i}]"
        if not isinstance(d, dict):
            probs.add(w, "not an object", "write each draft as an object")
            continue
        draft_ids.add(_key(d.get("id")))
        target = _key(d.get("for"))
        if target not in by_id and target not in esc_by_id:
            probs.add(w, f"for {d.get('for')!r} names no proposal or escalation here", "point it at one")
        if _key(d.get("kind")) not in DRAFT_KINDS:
            probs.add(w, f"kind {d.get('kind')!r}", f"use one of {sorted(DRAFT_KINDS)}")
        if _key(d.get("audience")) not in AUDIENCES:
            probs.add(w, f"audience {d.get('audience')!r}", f"use one of {sorted(AUDIENCES)}")
        if d.get("status") != "draft" or d.get("review_flag") is not True:
            probs.add(w, "not marked as a draft for review", "set status 'draft' and review_flag true")
        if not _text(d.get("text")):
            probs.add(w, "empty text", "write the draft or drop it")
        else:
            for msg in text_problems(d["text"], business):
                probs.add(f"{w}.text", msg, "rewrite without it")
        if d.get("audience") == "customer" and d.get("kind") == "reply":
            esc = esc_by_id.get(target)
            if esc is None or esc.get("kind") != "gated-class" or esc.get("class") != "customer-text":
                probs.add(w, "a customer reply outside a customer-text escalation",
                          "sending to a customer is the owner's: attach the draft to a gated-class escalation "
                          "with class customer-text")
    for where, items in (("proposals", props), ("escalations", escalations)):
        for i, p in enumerate(items):
            dids = p.get("draft_ids", []) if isinstance(p, dict) else []
            for did in dids if isinstance(dids, list) else [dids]:
                if _key(did) not in draft_ids:
                    probs.add(f"{where}[{i}].draft_ids", f"{did!r} is not in drafts", "add the draft or drop the id")
    prs = doc.get("prs_opened", [])
    if not isinstance(prs, list):
        probs.add("prs_opened", "not a list", "write a list")
        prs = []
    if role != "cto" and prs:
        probs.add("prs_opened", f"role {role} opened a PR", "only the CTO opens small-fix PRs")
    if len(prs) > 1:
        probs.add("prs_opened", f"{len(prs)} PRs", "one small-fix PR per run at most")
    for i, pr in enumerate(prs):
        check_cto_pr(pr, by_id, f"prs_opened[{i}]", probs)
    return probs


def check_cto_pr(pr, by_id: dict, where: str, probs: Problems) -> None:
    if not isinstance(pr, dict):
        probs.add(where, "not an object", "write the PR as an object")
        return
    owner = by_id.get(_key(pr.get("for")))
    if owner is None:
        probs.add(where, f"for {pr.get('for')!r} names no proposal", "every PR belongs to a proposal")
    elif owner.get("effort") != "small" or owner.get("class") != "other":
        probs.add(where, "a PR for a proposal that is not small or not class other",
                  "close the PR; large, config and gated work waits for the owner's yes")
    m = PR_URL_RE.match(str(pr.get("url", "")))
    if not m or m.group(1) != pr.get("repo") or str(pr.get("number")) != m.group(2):
        probs.add(where, "url, repo and number disagree", "copy them from gh pr create")
    if not SHA_RE.match(str(pr.get("head_sha", ""))):
        probs.add(where, "head_sha is not 40 lowercase hex", "copy headRefOid")
    if not str(pr.get("branch", "")).startswith("cto/"):
        probs.add(where, "branch is not cto/<name>", "open small fixes from a cto/ branch")
    for key, cap in (("files_changed", SMALL_PR_FILES), ("lines_changed", SMALL_PR_LINES)):
        v = pr.get(key)
        if not _int(v) or v > cap:
            probs.add(where, f"{key} {v!r} is not 1..{cap} (not a small fix)", "close the PR and make it a "
                      "proposal instead")
    for key in ("tests_before", "tests_after"):
        if not _text(pr.get(key)):
            probs.add(where, f"{key} missing", "record the test counts before and after")


# -- Opportunities card ---------------------------------------------------------------------------------------
def check_opportunities_card(doc: dict) -> Problems:
    probs = Problems()
    hub = _check_hub(doc, probs)
    business = business_of(hub, doc.get("business"))
    filed = _date(doc.get("filed"))
    if filed is None:
        probs.add("filed", "not a date", "write YYYY-MM-DD")
    elif doc.get("week") != iso_week(filed):
        probs.add("week", f"{doc.get('week')!r} is not the ISO week of {filed}", f"set {iso_week(filed)}")
    if doc.get("push") is not False:
        probs.add("push", "must be false", "the Opportunities card never pushes")
    props = doc.get("proposals")
    if not isinstance(props, list):
        probs.add("proposals", "not a list", "write a list")
        return probs
    if len(props) > MAX_PROPOSALS:
        probs.add("proposals", f"{len(props)} proposals on one card",
                  f"keep the best {MAX_PROPOSALS}, ranked; record the rest in dropped (dropped-by-cap)")
    _check_ranks(props, "proposals", probs)
    ids = [_key(p.get("id")) for p in props if isinstance(p, dict)]
    if len(set(ids)) != len(ids):
        probs.add("proposals", "duplicate ids", "list each proposal once")
    dropped = doc.get("dropped", [])
    if not _str_list(dropped, nonempty=False):
        probs.add("dropped", "not a list of ids", "list the ids the cap left off")
    elif set(dropped) & set(ids):
        probs.add("dropped", "an id is both on the card and dropped", "drop it or post it, not both")
    for i, p in enumerate(props):
        w = f"proposals[{i}]"
        role = _key(p.get("role")) if isinstance(p, dict) else None
        if role not in PROPOSING_ROLES:
            probs.add(w, f"role {role!r}", f"use one of {list(PROPOSING_ROLES)}")
            continue
        check_proposal(p, role, w, probs, business=business)
        pf, pe = _date(p.get("filed")), _date(p.get("expires"))
        if filed and pf and pe:
            if pf > filed:
                probs.add(w, "filed after the card", "only post proposals already filed")
            if pe <= filed:
                probs.add(w, f"expired on {pe}", "expired proposals are not re-posted; drop it")
    return probs


def check_no_repost(cards: list[dict]) -> Problems:
    """A proposal appears on one weekly card only, and a proposal dropped by the cap never comes back (5.4)."""
    probs = Problems()
    seen: dict = {}
    for card in sorted(cards, key=lambda c: str(c.get("filed"))):
        hub, week = _key(card.get("hub")), _key(card.get("week"))
        entries = [p for p in card.get("proposals") or [] if isinstance(p, dict)]
        entries += [{"id": d} for d in card.get("dropped") or []]
        for p in entries:
            trig = p.get("trigger") if isinstance(p.get("trigger"), dict) else {}
            keys = [("id", hub, _key(p.get("id")))]
            if "title" in p:
                keys.append(("idea", hub, _key(p.get("role")), str(p.get("title", "")).strip().lower(),
                             _key(trig.get("ref"))))
            for k in keys:
                if k in seen and seen[k] != week:
                    probs.add(f"{hub} {week}", f"proposal {p.get('id')!r} was already posted or dropped in "
                              f"{seen[k]}", "do not re-post; a new trigger makes a new proposal")
                seen.setdefault(k, week)
    return probs


# -- hit rate --------------------------------------------------------------------------------------------------
def tally(history: list) -> dict:
    """Counts per answer and the decline streak: declines in a row at the end; expiries and cap drops neither count
    toward it nor break it; an acceptance ends it."""
    out = {a: 0 for a in ANSWERS}
    out["decline_streak"] = 0
    for h in history:
        out[h["answer"]] += 1
    for h in reversed(history):
        if h["answer"] == "accepted":
            break
        if h["answer"] == "declined":
            out["decline_streak"] += 1
    return out


def check_hit_rate(doc: dict) -> Problems:
    probs = Problems()
    if _date(doc.get("as_of")) is None:
        probs.add("as_of", "not a date", "write YYYY-MM-DD")
    roles = doc.get("roles")
    if not isinstance(roles, dict):
        probs.add("roles", "not an object", "write {role: {history: [...]}}")
        return probs
    for role, rec in roles.items():
        if role not in PROPOSING_ROLES:
            probs.add(f"roles.{role}", "not a proposing role", f"use {list(PROPOSING_ROLES)}")
            continue
        hist = rec.get("history") if isinstance(rec, dict) else None
        if not isinstance(hist, list):
            probs.add(f"roles.{role}.history", "not a list", "write the answers oldest first")
            continue
        last = None
        for i, h in enumerate(hist):
            w = f"roles.{role}.history[{i}]"
            if not isinstance(h, dict) or _key(h.get("answer")) not in ANSWERS or not _text(h.get("id")):
                probs.add(w, "needs id and answer", f"answer from {list(ANSWERS)}")
                continue
            day = _date(h.get("answered"))
            if day is None or (last is not None and day < last):
                probs.add(w, "answered missing or out of order", "list answers oldest first")
            last = day or last
    return probs


def hit_rate_tallies(doc: dict) -> dict:
    out = {}
    for role, rec in (doc.get("roles") or {}).items():
        if role in PROPOSING_ROLES and isinstance(rec, dict) and isinstance(rec.get("history"), list):
            out[role] = tally([h for h in rec["history"] if isinstance(h, dict) and _key(h.get("answer")) in ANSWERS])
    return out


# -- Monday card -----------------------------------------------------------------------------------------------
def _check_line(ln, i: int, doc: dict, probs: Problems, role_briefs: dict, ids: set) -> None:
    w = f"lines[{i}]"
    if not isinstance(ln, dict):
        probs.add(w, "not an object", "write each line as an object")
        return
    want = f"audit-{doc.get('filed')}-r{doc.get('run')}-{i + 1}"
    lid = _key(ln.get("id"))
    if lid != want:
        probs.add(f"{w}.id", f"{ln.get('id')!r}", f"use {want}")
    if lid in ids:
        probs.add(f"{w}.id", "duplicate", "number lines 1..n")
    ids.add(lid)
    kind = _key(ln.get("kind"))
    if kind not in LINE_KINDS:
        probs.add(w, f"kind {kind!r}", f"use one of {sorted(LINE_KINDS)}")
    cls = _key(ln.get("class"))
    if cls not in CLASSES:
        probs.add(w, f"class {ln.get('class')!r}", f"use one of {sorted(CLASSES)}")
    elif kind in CONFIG_KINDS and cls != "config":
        probs.add(w, f"{kind} line with class {cls}", "set class config (it changes rules, routing or hubs)")
    if ln.get("recommended") != "none":
        probs.add(w, "recommended must be 'none'", "no option is recommended, so no unanswered rule takes one")
    text = ln.get("text")
    if not _text(text) or len(text) > 200:
        probs.add(w, "text missing or over 200 characters", "one short line the owner reads")
    if not _str_list(ln.get("evidence")):
        probs.add(w, "no evidence", "no evidence, no line: name the ledger lines, commits or cards")
    if not _text(ln.get("action_if_approved")):
        probs.add(w, "no action_if_approved", "say what happens on approve and who does it")
    if ln.get("options") != LINE_OPTIONS:
        probs.add(w, f"options must be {LINE_OPTIONS}", "the owner approves or declines each line")
    hub = ln.get("hub")
    if hub is not None and not (isinstance(hub, str) and NAME_RE.fullmatch(hub)):
        probs.add(w, f"hub {hub!r}", "use a hub slug or null")
    if kind in ("pickup-drift", "new-hub", "retire-hub") and hub is None:
        probs.add(w, f"{kind} needs a hub", "name the hub")
    if kind == "carry-over" and (not _text(ln.get("from_hub")) or not _text(ln.get("to_hub"))
                                 or ln.get("from_hub") == ln.get("to_hub")):
        probs.add(w, "carry-over needs two different hubs", "set from_hub and to_hub")
    if kind == "new-hub":
        met = ln.get("criteria_met")
        if not _str_list(met) or len(set(met)) < 2 or not set(met) <= HUB_CRITERIA:
            probs.add(w, "a new hub needs two or more criteria", f"criteria from {sorted(HUB_CRITERIA)}")
        cost = str(ln.get("cost", "")).lower()
        if "session" not in cost or "opportunities" not in cost:
            probs.add(w, "cost must name the live session and the Opportunities card",
                      "state: one more live session against the box's limit and one more weekly "
                      "Opportunities card")
    if kind == "retire-hub" and (not _int(ln.get("idle_days"), 0) or ln.get("idle_days") < RETIRE_DAYS):
        probs.add(w, f"idle_days {ln.get('idle_days')!r}", f"retire only after {RETIRE_DAYS} days without a wake")
    if kind == "role-brief":
        role = _key(ln.get("role"))
        if role not in PROPOSING_ROLES:
            probs.add(w, f"role {role!r}", "a role-brief line is about the growth officer or the CTO, never "
                      "the auditor itself")
        if _key(ln.get("recommend")) not in ("change-brief", "pause"):
            probs.add(w, "recommend", "change-brief or pause")
        if not _int(ln.get("decline_streak"), 0) or ln.get("decline_streak") < PAUSE_STREAK:
            probs.add(w, f"decline_streak {ln.get('decline_streak')!r}",
                      f"a role-brief line needs {PAUSE_STREAK} declines in a row; drop it")
        if isinstance(role, str):
            role_briefs[role] = ln
    if _text(text):
        business = BUSINESS_HUBS.get(hub) if isinstance(hub, str) else None
        for msg in text_problems(text, business):
            probs.add(f"{w}.text", msg, "rewrite without it")


def check_monday_card(doc: dict, hit_rate: dict | None = None) -> Problems:
    probs = Problems()
    filed = _date(doc.get("filed"))
    if filed is None:
        probs.add("filed", "not a date", "write YYYY-MM-DD")
    elif doc.get("week") != iso_week(filed):
        probs.add("week", f"{doc.get('week')!r}", f"set {iso_week(filed)} (Monday, or a late run the same week)")
    if not _int(doc.get("run")):
        probs.add("run", f"{doc.get('run')!r}", "number the day's runs from 1")
    if doc.get("push") is not False:
        probs.add("push", "must be false", "the Monday card never pushes")
    aud = doc.get("auditor")
    if not isinstance(aud, dict) or not _text(aud.get("model")) or _key(aud.get("effort")) not in EFFORT_LEVELS:
        probs.add("auditor", "needs model and effort (not max)", "record what the run used")
    if not _str_list(doc.get("hubs_read")):
        probs.add("hubs_read", "empty", "list the hubs read")
    escs = doc.get("escalations") or []
    for i, e in enumerate(escs if isinstance(escs, list) else [escs]):
        if not isinstance(e, dict) or _key(e.get("verdict")) not in ESCALATION_VERDICTS \
                or not _text(e.get("trigger")) or not _text(e.get("ledger_ref")):
            probs.add(f"escalations[{i}]", "needs hub, ledger_ref, trigger, verdict",
                      f"verdict from {sorted(ESCALATION_VERDICTS)}")
    lines = doc.get("lines")
    if not isinstance(lines, list):
        probs.add("lines", "not a list", "write a list")
        lines = []
    role_briefs: dict = {}
    ids: set = set()
    for i, ln in enumerate(lines):
        _check_line(ln, i, doc, probs, role_briefs, ids)
    card_hr = doc.get("hit_rate")
    if not isinstance(card_hr, dict):
        probs.add("hit_rate", "not an object", "copy the per-role counts from the hit-rate record")
        card_hr = {}
    streaks = {}
    for role, t in card_hr.items():
        s = t.get("decline_streak") if isinstance(t, dict) else None
        if role not in PROPOSING_ROLES or not _int(s, 0):
            probs.add(f"hit_rate.{role}", "needs a proposing role and a decline_streak", "copy it from the record")
            continue
        streaks[role] = s
    if hit_rate is not None:
        for role, t in hit_rate_tallies(hit_rate).items():
            if card_hr.get(role) != t:
                probs.add(f"hit_rate.{role}", f"{card_hr.get(role)} differs from the record {t}",
                          "copy the counts from the hit-rate record")
            streaks[role] = t["decline_streak"]
    for role, s in streaks.items():
        if s >= PAUSE_STREAK and role not in role_briefs:
            probs.add("lines", f"{role} has {s} declines in a row and no role-brief line",
                      "add a role-brief line proposing to change its brief or pause it")
    for role, ln in role_briefs.items():
        if role in streaks and ln.get("decline_streak") != streaks[role]:
            probs.add("lines", f"role-brief for {role} says {ln.get('decline_streak')!r}, the hit rate says "
                      f"{streaks[role]}", "copy the streak from the hit rate (10 in a row needed)")
    return probs


# -- dispatch --------------------------------------------------------------------------------------------------
CHECKS = {ROLE_PROPOSALS: check_role_proposals, OPPORTUNITIES: check_opportunities_card, HIT_RATE: check_hit_rate}


def check(doc, hit_rate: dict | None = None) -> Problems:
    p = Problems()
    if not isinstance(doc, dict):
        p.add("file", "not a JSON object", "write one object")
        return p
    schema = _key(doc.get("schema"))
    fn = (lambda d: check_monday_card(d, hit_rate)) if schema == MONDAY else CHECKS.get(schema)
    if fn is None:
        p.add("schema", f"{schema!r} is unknown", f"use one of {sorted([*CHECKS, MONDAY])}")
        return p
    try:
        return fn(doc)
    except (TypeError, AttributeError, KeyError, ValueError) as e:
        p.add("file", f"unexpected shape ({type(e).__name__}: {e})", "follow the contract in agents/README.md")
        return p


def _no_dupes(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"duplicate key {k!r}")
        out[k] = v
    return out


def load(path: Path):
    """The JSON in ``path``; ValueError with a fix line when it is missing, not JSON, or repeats a key."""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=_no_dupes)
    except OSError as e:
        raise ValueError(f"{path}: cannot read ({e.strerror or e}); fix: check the path") from None
    except (ValueError, UnicodeDecodeError) as e:
        raise ValueError(f"{path}: not valid JSON ({e}); fix: write one JSON object") from None


def monday_cards(folder: Path, hit_rate: dict | None = None) -> tuple[list[dict], Problems]:
    """The Monday card per ISO week among the auditor outputs saved in ``folder`` (the latest filed/run wins; an
    earlier run the same week is superseded, not a problem), and the problems found."""
    probs = Problems()
    best: dict[str, tuple] = {}
    if not Path(folder).is_dir():
        probs.add(str(folder), "not a folder", "pass the folder that holds the saved auditor replies")
        return [], probs
    for path in sorted(Path(folder).glob("*.json")):
        try:
            doc = load(path)
        except ValueError as e:
            probs.append(str(e))
            continue
        if not isinstance(doc, dict) or doc.get("schema") != MONDAY:
            continue
        found = check(doc, hit_rate)
        if found:
            probs.extend(f"{path.name}: {x}" for x in found)
            continue
        key = (doc["filed"], doc["run"])
        prev = best.get(doc["week"])
        if prev is not None and prev[0] == key:
            probs.add(path.name, f"a second card for {doc['week']} with the same filed and run",
                      "number the day's runs")
            continue
        if prev is None or key > prev[0]:
            best[doc["week"]] = (key, doc)
    return [v[1] for _, v in sorted(best.items())], probs
