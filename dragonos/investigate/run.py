"""One ``dragonos investigate`` pass, its model run and its card writes.

Order: off -> one line, exit 0. Lock (busy -> exit 0). Remove the flag. Reap runs that died (``running`` past the
time cap: the card says so). Then the queued alerts, oldest first, at most ``PER_PASS``: the daily cap (refused runs
say so on the card), the run, the finding or the failure. Every start, finish and failure is a row in
``<state>/investigations.jsonl`` and a store ledger line on the alert.

The model run (``sdk_model``) is one Agent SDK session: model ``investigate.model``, ``max_turns``, a wall clock of
``timeout_s``, no built-in tools (``tools=[]``), no settings, no MCP config but the in-process ``diag`` server whose
tools are ``tools.SPECS``, ``permission_mode="dontAsk"`` with exactly those tools allowed. The subscription token
comes from the unit's environment (``/etc/dragonos/waker-claude.env``); tool subprocesses never see it.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from importlib.resources import files
from pathlib import Path
from typing import Callable

from dragonos import alerts, clock
from dragonos.config import Config, investigate_state_dir
from dragonos.store.items import Item, Option
from dragonos.store.store import Conflict, Store
from dragonos.waker.cards import clip
from dragonos.waker.state import Busy, Lock, append_row, counts, iso, parse_iso, read_rows

from dragonos.investigate import BY, FLAG_NAME, LOG_NAME, SERVER
from dragonos.investigate.tools import SPECS, TOOL_NAMES, Tools, call, json_schema, scrub

PER_PASS = 3
REAP_MARGIN_S = 120
LIMIT_RE = re.compile(r"(?i)usage limit|rate[ _-]?limit|credit balance|out of (extra )?(usage|credits?)|"
                      r"billing|quota|limit reached|insufficient[ _]credit|hit your limit")
FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*\})\s*```", re.S)
BUILTINS = ("Bash", "Read", "Write", "Edit", "MultiEdit", "NotebookEdit", "Glob", "Grep", "WebFetch", "WebSearch",
            "Task", "Agent", "TodoWrite", "BashOutput", "KillShell", "Skill", "SlashCommand", "ExitPlanMode")
CONFIDENCE = ("low", "medium", "high")
FINDING_CLASS = "alert-fix"   # not on cards.VOICE_OK: a finding card is card-only
# "fix" text that is not a fix (for example: "Nothing is needed now. ..."): no Apply fix option
NO_FIX_RE = re.compile(r"(?i)(null|none|n/?a|nothing|no (fix|change|action)|not needed)\b")


# -- the finding ---------------------------------------------------------------------------------------------------

class BadFinding(ValueError):
    pass


def _text(data: dict, key: str, n: int, *, required: bool = True) -> str:
    val = data.get(key)
    if val is None and not required:
        return ""
    if not isinstance(val, str) or (required and not val.strip()):
        raise BadFinding(f"{key}: a string")
    return clip(" ".join(scrub(val).split()), n)


def parse_finding(result: str) -> dict:
    """The model's JSON finding, checked and redacted; ``BadFinding`` when it is not that shape."""
    text = (result or "").strip()
    m = FENCE_RE.search(text)
    if m:
        text = m.group(1)
    else:
        start, end = text.find("{"), text.rfind("}")
        if start != -1 and end > start:
            text = text[start:end + 1]
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        raise BadFinding("not JSON") from None
    if not isinstance(data, dict):
        raise BadFinding("not an object")
    evidence = data.get("evidence") or []
    if not isinstance(evidence, list):
        raise BadFinding("evidence: a list")
    fix = data.get("fix")
    if fix is not None and not isinstance(fix, str):
        raise BadFinding("fix: a string or null")
    fix = clip(" ".join(scrub(fix).split()), 160) if isinstance(fix, str) and fix.strip() \
        and not NO_FIX_RE.match(fix.strip()) else None
    conf = data.get("confidence")
    return {"what_broke": _text(data, "what_broke", 300), "impact": _text(data, "impact", 300),
            "likely_cause": _text(data, "likely_cause", 500),
            "evidence": [clip(scrub(e).strip(), 300) for e in evidence if isinstance(e, str) and e.strip()][:6],
            "fix": fix, "confidence": conf if conf in CONFIDENCE else "low"}


def finding_body(f: dict, alert_body: str, when: datetime) -> str:
    lines = [f"Finding ({f['confidence']} confidence; read-only investigation on the box, "
             f"{when.astimezone(timezone.utc):%Y-%m-%d %H:%M} UTC)", "",
             f"What broke: {f['what_broke']}", "", f"Impact: {f['impact']}", "",
             f"Likely cause: {f['likely_cause']}"]
    if f["evidence"]:
        lines += ["", "Evidence:", *(f"    {e}" for e in f["evidence"])]
    lines += ["", f"Fix: {f['fix']}" if f["fix"] else "Fix: no concrete fix is clear from the box."]
    lines += ["", "Nothing was changed. Apply fix and Hand to laptop start a laptop session with this finding; "
                  "it works on a branch and opens a PR at most."]
    if alert_body.strip():
        lines += ["", "---", "The alert as filed:", "", alert_body.strip()]
    return "\n".join(lines)


def finding_options(f: dict, has_project: bool) -> list[Option]:
    """Apply fix (when a fix exists) and Hand to laptop (both need a project), Ignore; without a project Investigate
    again replaces them. The first is recommended."""
    out: list[Option] = []
    if has_project and f.get("fix"):
        out.append(Option(alerts.APPLY, clip(f"Apply fix: {f['fix']}", 60)))
    if has_project:
        out.append(Option(alerts.HAND, "Hand to laptop session"))
    else:
        out.append(Option(alerts.INVESTIGATE, "Investigate again"))
    out.append(alerts.ignore_option())
    out[0].recommended = True
    return out


# -- the model run -------------------------------------------------------------------------------------------------

@dataclass
class ModelResult:
    ok: bool
    text: str = ""
    error: str = ""
    limit: str = ""
    turns: int = 0
    usage: dict = field(default_factory=dict)
    cost: float | None = None


Model = Callable[[str, str, Tools, Config, Path], ModelResult]   # (system, prompt, tools, cfg, cwd)


def prompt_text(cfg: Config) -> str:
    return files("dragonos.investigate").joinpath("prompts", "investigate.md").read_text(encoding="utf-8")


def sdk_model(system: str, prompt: str, tools: Tools, cfg: Config, cwd: Path) -> ModelResult:
    """One Agent SDK session with the ``diag`` tools only, under the wall clock ``investigate.timeout_s``."""
    import asyncio

    from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions, ClaudeSDKClient, ResultMessage, TextBlock,
                                  create_sdk_mcp_server, tool)

    from dragonos.lanes.sdkopts import StderrRing

    inv = cfg.investigate

    def handler(name: str):
        async def run(args: dict) -> dict:
            text = await asyncio.to_thread(call, tools, name, args)
            return {"content": [{"type": "text", "text": text}]}
        return run

    server = create_sdk_mcp_server(SERVER, "1.0.0", [tool(n, SPECS[n][0], json_schema(n))(handler(n))
                                                     for n in TOOL_NAMES])
    ring = StderrRing()
    options = ClaudeAgentOptions(
        model=inv.model, system_prompt=system, max_turns=inv.max_turns, cwd=str(cwd), cli_path=cfg.claude_cli,
        tools=[], allowed_tools=[f"mcp__{SERVER}__{n}" for n in TOOL_NAMES], disallowed_tools=list(BUILTINS),
        mcp_servers={SERVER: server}, strict_mcp_config=True, setting_sources=[], permission_mode="dontAsk",
        env={"ENABLE_CLAUDEAI_MCP_SERVERS": "false", "DISABLE_AUTOUPDATER": "1"}, stderr=ring)

    async def session() -> ModelResult:
        texts: list[str] = []
        async with ClaudeSDKClient(options) as client:
            await client.query(prompt)
            async for msg in client.receive_response():
                if isinstance(msg, AssistantMessage):
                    texts.extend(b.text for b in msg.content if isinstance(b, TextBlock))
                elif isinstance(msg, ResultMessage):
                    text = msg.result or (texts[-1] if texts else "")
                    usage = msg.usage if isinstance(msg.usage, dict) else {}
                    if msg.is_error:
                        why = " ".join([str(msg.subtype or ""), *(msg.errors or []), text]).strip()
                        lim = why if LIMIT_RE.search(why) else ""
                        return ModelResult(False, text, clip(why or "run failed", 200), lim, msg.num_turns, usage,
                                           msg.total_cost_usd)
                    return ModelResult(True, text, turns=msg.num_turns, usage=usage, cost=msg.total_cost_usd)
        return ModelResult(False, texts[-1] if texts else "", "the run ended without a result")

    try:
        return asyncio.run(asyncio.wait_for(session(), timeout=inv.timeout_s))
    except (asyncio.TimeoutError, TimeoutError):
        return ModelResult(False, error=f"timed out after {inv.timeout_s} s")
    except Exception as e:  # noqa: BLE001 - any SDK or CLI failure is a failed investigation, said on the card
        tail = " | ".join(ring.tail(3))
        why = clip(scrub(f"{type(e).__name__}: {e}" + (f" ({tail})" if tail else "")), 200)
        return ModelResult(False, error=why, limit=why if LIMIT_RE.search(why) else "")


def build_prompt(item: Item, inv: dict, tools: Tools) -> str:
    extra = item.extra if isinstance(item.extra, dict) else {}
    routine = extra.get("routine")
    lines = ["## The alert", "", f"Id: {item.id}", f"Title: {scrub(inv.get('alert_title') or item.title)}",
             f"Source: {item.source}", f"Project: {item.project or '(none)'}", f"Filed: {item.created}",
             f"Key: {extra.get('routine_key') or extra.get('waker_key') or '-'}", "", "Body:", "",
             clip(scrub(inv.get("alert_body") or ""), 4000) or "(empty)", ""]
    members = extra.get("alert_members")
    if isinstance(members, dict) and members:
        lines += ["Grouped alerts on this card: " + ", ".join(sorted(str(k) for k in members)), ""]
    upd = extra.get("alert_update")
    if isinstance(upd, dict) and upd.get("body"):
        lines += ["Newer text the routine sent since:", "", clip(scrub(str(upd.get("body"))), 1500), ""]
    lines += ["## Hints", ""]
    if isinstance(routine, str) and routine:
        lines.append(f"- The routine: {routine} (unit dragonos-routine@{routine}.service, timer .timer).")
    names = tools.health_names()
    lines.append("- Health URLs you may GET by name: " + (", ".join(names) if names else "none configured") + ".")
    others = tools.routine_names()
    lines.append("- Box routines (check the ones whose name shares the project or the job this alert is about; a "
                 "stale or never-ran check is usually fed by one of them): "
                 + (", ".join(others) if others else "list them with systemctl list-timers") + ".")
    return "\n".join(lines)


# -- one pass ------------------------------------------------------------------------------------------------------

def _local_date(cfg: Config, now: datetime) -> str:
    zone = clock.zone(cfg.timezone)
    return (now.astimezone(zone) if zone is not None else now.astimezone()).date().isoformat()


def _drop_flag(sd: Path) -> None:
    if sd.is_dir():
        try:
            (sd / FLAG_NAME).unlink(missing_ok=True)
        except OSError:
            pass


def _inv(item: Item) -> dict:
    v = item.extra.get(alerts.INVESTIGATION) if isinstance(item.extra, dict) else None
    return dict(v) if isinstance(v, dict) else {}


def investigate(cfg: Config, *, model: Model = sdk_model, exec_=None, fetch=None, now: datetime | None = None,
                out=print) -> int:
    inv_cfg = cfg.investigate
    sd = Path(investigate_state_dir(inv_cfg))
    if not inv_cfg.enabled:
        _drop_flag(sd)
        out("investigate: off (investigate.enabled is false); nothing done")
        return 0
    db = Path(cfg.store) / "store.db"
    if not db.is_file():
        _drop_flag(sd)
        out(f"investigate: no store at {db}; nothing done")
        return 1
    sd.mkdir(parents=True, exist_ok=True)
    try:
        with Lock(sd / "investigate.lock"):
            _drop_flag(sd)
            store = Store(Path(cfg.store))
            try:
                return _pass(cfg, sd, store, model, exec_, fetch, now, out)
            finally:
                store.close()
    except Busy:
        _drop_flag(sd)   # the running pass takes every queued request in turn
        out("investigate: another pass is running; skipped")
        return 0


def _pass(cfg: Config, sd: Path, store: Store, model: Model, exec_, fetch, now: datetime | None, out) -> int:
    inv_cfg = cfg.investigate
    t0 = now or datetime.now(timezone.utc)
    reap_after = timedelta(seconds=inv_cfg.timeout_s + REAP_MARGIN_S)
    queued: list[Item] = []
    for it in store.items_with_extra(alerts.INVESTIGATION):
        inv = _inv(it)
        if it.state != "in-progress":
            continue
        if inv.get("state") == "running" and t0 - (parse_iso(inv.get("started")) or t0) > reap_after:
            _fail(cfg, sd, store, it, "the run did not finish (interrupted)", t0, counted=False)
            out(f"investigate: {it.id} reaped (interrupted)")
        elif inv.get("state") == "queued":
            queued.append(it)
    queued.sort(key=lambda it: _inv(it).get("requested") or "")
    if not queued:
        out("investigate: nothing queued")
        return 0
    kwargs = {k: v for k, v in (("exec_", exec_), ("fetch", fetch)) if v is not None}
    for it in queued[:PER_PASS]:
        when = now or datetime.now(timezone.utc)
        local = _local_date(cfg, when)
        _, today = counts([r for r in read_rows(sd / LOG_NAME) if r.get("event") == "start"], when, local)
        if today >= inv_cfg.max_per_day:
            _fail(cfg, sd, store, it, f"the daily cap of {inv_cfg.max_per_day} investigations is reached; "
                                      "Investigate again tomorrow", when, counted=False)
            out(f"investigate: {it.id} refused (daily cap)")
            continue
        out(_one(cfg, sd, store, it, model, Tools(cfg, store, **kwargs), when, local, now))
    if len(queued) > PER_PASS:
        (sd / FLAG_NAME).touch()   # the rest: the path unit starts the next pass
    return 0


def _row(sd: Path, when: datetime, local: str, item_id: str, event: str, **kw) -> None:
    append_row(sd / LOG_NAME, {"ts": iso(when), "local_date": local, "item": item_id, "event": event, **kw}, when)


def _one(cfg: Config, sd: Path, store: Store, item: Item, model: Model, tools: Tools, when: datetime,
         local: str, now: datetime | None = None) -> str:
    it = store.get(item.id)
    inv = _inv(it)
    if it.state != "in-progress" or inv.get("state") != "queued":
        return f"investigate: {item.id} changed meanwhile; skipped"
    inv.update(state="running", started=iso(when))
    it.extra = {**it.extra, alerts.INVESTIGATION: inv}
    it.body = (f"Investigating… (started {when:%H:%M} UTC). A read-only Claude run on the box reads the logs; "
               f"the finding lands here within about {max(1, cfg.investigate.timeout_s // 60)} minutes.\n\n"
               f"{inv.get('alert_body') or ''}").rstrip()
    store.save(it)
    store.ledger(item.id, by=BY, note=f"investigate: start ({cfg.investigate.model})")
    _row(sd, when, local, item.id, "start", model=cfg.investigate.model)
    cwd = sd / "cwd"
    cwd.mkdir(parents=True, exist_ok=True)
    res = model(prompt_text(cfg), build_prompt(it, inv, tools), tools, cfg, cwd)
    done = max(when, now or datetime.now(timezone.utc))   # an injected clock stays injected (the log prunes by it)
    if not res.ok:
        reason = f"usage limit: {res.limit}" if res.limit else (res.error or "the run failed")
        _fail(cfg, sd, store, store.get(item.id), reason, done, tools=tools.calls, res=res)
        return f"investigate: {item.id} failed ({clip(reason, 120)})"
    try:
        finding = parse_finding(res.text)
    except BadFinding as e:
        _fail(cfg, sd, store, store.get(item.id), f"the answer was unreadable ({e})", done, tools=tools.calls,
              res=res)
        return f"investigate: {item.id} failed (unreadable: {e})"
    _finish(cfg, sd, store, store.get(item.id), finding, done, tools.calls, res)
    return f"investigate: {item.id} finding: {clip(finding['what_broke'], 120)}"


def _write_back(store: Store, it: Item, inv: dict, body: str, options: list[Option], note: str, *,
                proposed: str | None = None) -> None:
    """``proposed`` set: the card is a finding whose options start a laptop lane, so it becomes card-only
    (``klass`` FINDING_CLASS, not on VOICE_OK): the confirm step shows and binds that text, and no swipe, bulk answer,
    one-tap button or TV answer can start a lane (review 0.15.0 I-1). None: back to a plain alert."""
    extra = {k: v for k, v in it.extra.items() if k != "proposed"}
    if proposed:
        extra["proposed"] = proposed
    it.extra = {**extra, alerts.INVESTIGATION: inv}
    it.klass = FINDING_CLASS if proposed else (None if it.klass == FINDING_CLASS else it.klass)
    it.body, it.options = body, options
    store.save(it)
    try:
        store.transition(it.id, "needs-owner", by=BY, note=note, expect_state="in-progress")
    except (Conflict, KeyError):
        pass   # the owner or a producer moved it meanwhile; the text stands


def _finish(cfg: Config, sd: Path, store: Store, it: Item, finding: dict, when: datetime, calls: list[str],
            res: ModelResult) -> None:
    inv = _inv(it)
    inv.update(state="done", finished=iso(when), finding=finding, tools=calls[-30:], model=cfg.investigate.model)
    inv.pop("error", None)
    body = finding_body(finding, inv.get("alert_body") or "", when)
    action = (f"start a laptop session (branch, tests, PR; no deploy) to fix: {finding['fix']}" if finding["fix"]
              else f"start a laptop session to look into: {finding['what_broke']}")
    _write_back(store, it, inv, body, finding_options(finding, bool(it.project)),
                f"investigate: finding ({finding['confidence']}): {clip(finding['what_broke'], 150)}",
                proposed=action if it.project else None)
    _row(sd, when, _local_date(cfg, when), it.id, "finish", turns=res.turns, usage=res.usage,
         total_cost_usd=res.cost, tools=len(calls), fix=bool(finding["fix"]))


def _fail(cfg: Config, sd: Path, store: Store, it: Item, reason: str, when: datetime, *, counted: bool = True,
          tools: list[str] | None = None, res: ModelResult | None = None) -> None:
    """The card says "Investigation failed: <reason>" above the alert as filed and keeps Investigate and Ignore."""
    inv = _inv(it)
    reason = clip(" ".join(scrub(reason).split()), 300)
    inv.update(state="failed", finished=iso(when), error=reason)
    inv.pop("finding", None)   # a failed re-run leaves no stale finding to hand off
    body = f"Investigation failed: {reason}\n\n{inv.get('alert_body') or ''}".rstrip()
    _write_back(store, it, inv, body, [alerts.investigate_option(), alerts.ignore_option()],
                f"investigate: failed: {clip(reason, 150)}")
    _row(sd, when, _local_date(cfg, when), it.id, "fail", reason=reason, counted=counted,
         tools=len(tools or []), turns=res.turns if res else 0, usage=res.usage if res else {},
         total_cost_usd=res.cost if res else None)


def status(cfg: Config, now: datetime | None = None, out=print) -> int:
    inv = cfg.investigate
    now = now or datetime.now(timezone.utc)
    sd = Path(investigate_state_dir(inv))
    rows = read_rows(sd / LOG_NAME)
    _, today = counts([r for r in rows if r.get("event") == "start"], now, _local_date(cfg, now))
    out(f"enabled: {'yes' if inv.enabled else 'no'} (model {inv.model}, {inv.timeout_s} s, {inv.max_turns} turns)")
    out(f"state dir: {sd}")
    out(f"investigations today: {today}/{inv.max_per_day}")
    last = rows[-1] if rows else None
    out("last: " + (f"{last.get('ts')} {last.get('item')} {last.get('event')}" if last else "never"))
    return 0
