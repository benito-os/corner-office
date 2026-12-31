"""One ``dragonos wake`` pass, and ``dragonos waker status``.

Order: off -> one line, exit 0. Lock (busy -> exit 0). Remove the wake flag. Paused -> resume when the owner
answered the pause card "resume" (or closed it), else exit. Scan; first run = baseline only. Nothing new and no
morning pass -> save the check time, exit. Caps -> one card a day, cursor kept. Then one triage, its actions, the
ledger line, and the cursor moves on over the page that triage saw (at most ``precheck.MAX_CHANGES``; the rest is
the next wake's page).

A triage that fails (exit code, timeout, missing or expired token, unreadable answer) keeps the cursor (v0.14.3):
the same changes go to the next wake. After ``HOLD_FAILS`` failures in a row the card says so and the waker holds:
no run while the page of changes is the same and the last failure is under ``HOLD_MINUTES`` old (``--force``
skips the hold). Every run counts against the caps.
"""
from __future__ import annotations

import hashlib
import json
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dragonos import clock
from dragonos.config import Config, waker_state_dir
from dragonos.notices import decisions
from dragonos.store.items import Option
from dragonos.store.store import Store

from dragonos.waker import FLAG_NAME, cards, ledger, precheck, proactive, project_work, work
from dragonos.waker.state import (CURSOR, PAUSED, WAKES, Busy, Lock, Runner, append_row, counts, iso,
                                  minimal_env, parse_iso, read_json, read_rows, run, write_json)
from dragonos.waker.triage import (LIMIT_RE, BadTriage, build_prompt, parse_answer, parse_envelope, prompt_text,
                                   triage_argv)

PAUSE_KEY = "paused"
RESUME = "resume"
FAIL_KEY = "unreadable"   # the failure card's key (kept from 0.14.0, so a live card is rewritten, not doubled)
HOLD_FAILS = 3            # failures in a row before the hold
HOLD_MINUTES = 60         # the hold's cooldown
FAIL_FIELDS = ("fail_count", "fail_at", "fail_sig")
CAP_KEY = "cap"


def _signature(s: precheck.Scan) -> str:
    """The page's changes, for the hold: an owner answer, a new item or a due job changes it; the waker's own
    ledger commit (a ``ledger`` change's head), the wake flag and ``--force`` do not."""
    page = [{k: v for k, v in c.items() if k != "head"} for c in s.changes if c.get("why") not in ("flag", "forced")]
    return hashlib.sha256(json.dumps(page, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]


def _holding(cursor: dict, sig: str, now: datetime) -> datetime | None:
    """The retry time while the hold applies, else None."""
    if int(cursor.get("fail_count") or 0) < HOLD_FAILS:
        return None
    since = parse_iso(cursor.get("fail_at"))
    if since is None or cursor.get("fail_sig") != sig:
        return None
    until = since + timedelta(minutes=HOLD_MINUTES)
    return until if now < until else None


def _local(now: datetime, tz: str) -> datetime:
    zone = clock.zone(tz)
    return now.astimezone(zone) if zone is not None else now.astimezone()


def _morning_due(cfg: Config, now: datetime, cursor: dict) -> bool:
    m = cfg.waker.morning
    if not m:
        return False
    loc = _local(now, cfg.timezone)
    hh, mm = (int(x) for x in m.split(":"))
    return loc.replace(hour=hh, minute=mm, second=0, microsecond=0) <= loc \
        and cursor.get("morning_date") != loc.date().isoformat()


def _pause_cleared(cfg: Config, sd: Path, paused: dict) -> bool:
    """The owner answered the pause card "resume", or closed it without an answer."""
    card = paused.get("card")
    if not card:
        return False
    try:
        with closing(precheck.connect_ro(Path(cfg.store) / "store.db")) as conn:
            row = conn.execute("SELECT state, answer FROM items WHERE id = ?", (card,)).fetchone()
    except Exception:  # noqa: BLE001 - an unreadable store keeps the pause
        return False
    if row is None or row["state"] not in ("done", "dropped"):
        return False
    try:
        answer = json.loads(row["answer"]) if row["answer"] else None
    except ValueError:
        answer = None
    return answer is None or (isinstance(answer, dict) and answer.get("option_id") == RESUME)


def pause(store: Store, sd: Path, reason: str, now: datetime) -> str:
    item = cards.upsert(store, PAUSE_KEY, title=f"Dragon waker paused: {cards.clip(reason, 120)}",
                        body=f"A run hit a usage, rate, credit or quota limit at {iso(now)}:\n\n{reason}\n\n"
                             "Every wake skips until you answer Resume (or run `dragonos waker resume`).",
                        kind="ask", options=[Option(RESUME, "Resume", recommended=True),
                                             Option("keep-paused", "Keep paused")], major=True)
    write_json(sd / PAUSED, {"reason": reason, "ts": iso(now), "card": item.id})
    return item.id


def _store(cfg: Config) -> Store:
    store = Store(Path(cfg.store))
    return store


def _drop_flag(sd: Path) -> None:
    """Remove the wake flag (only when the state dir exists; never creates anything), so the path unit's
    ``PathExists`` does not retrigger on an exit that did not consume it."""
    if sd.is_dir():
        try:
            (sd / FLAG_NAME).unlink(missing_ok=True)
        except OSError:
            pass


def wake(cfg: Config, *, force: bool = False, dry_run: bool = False, runner: Runner = run,
         now: datetime | None = None, out=print) -> int:
    w = cfg.waker
    sd = waker_state_dir(w)
    if not w.enabled:
        if not dry_run:
            _drop_flag(sd)
        out("waker: off (waker.enabled is false); nothing done")
        return 0
    now = now or datetime.now(timezone.utc)
    local_date = _local(now, cfg.timezone).date().isoformat()
    db = Path(cfg.store) / "store.db"
    if not db.is_file():
        if not dry_run:
            _drop_flag(sd)
        out(f"waker: no store at {db}; nothing done")
        return 1
    if dry_run:
        return _dry_run(cfg, sd, db, now, force, out)
    sd.mkdir(parents=True, exist_ok=True)
    try:
        with Lock(sd / "wake.lock"):
            rc = _wake(cfg, sd, db, now, local_date, force, runner, out)
            _drain(cfg, sd, now, local_date, runner, out)
            return rc
    except Busy:
        _drop_flag(sd)   # the running wake reads every owner answer from the store anyway
        out("waker: another wake is running; skipped")
        return 0


def _dry_run(cfg: Config, sd: Path, db: Path, now: datetime, force: bool, out) -> int:
    paused = read_json(sd / PAUSED)
    cursor = read_json(sd / CURSOR)
    if paused:
        out(f"waker (dry run): paused ({paused.get('reason', '?')}); "
            f"{'would resume' if _pause_cleared(cfg, sd, paused) else 'would skip'}")
    if cursor is None:
        out("waker (dry run): no cursor; would write the baseline, no model")
        return 0
    s = precheck.scan(db, cursor, ledger_dir=cfg.waker.ledger_dir, now=now)
    if (sd / FLAG_NAME).exists():
        s.add("flag", {})
    if _morning_due(cfg, now, cursor):
        s.add("morning", {})
    if force:
        s.add("forced", {})
    hour, day = counts(read_rows(sd / WAKES), now, _local(now, cfg.timezone).date().isoformat())
    if cfg.waker.work.projects:
        store = _store(cfg)
        try:
            jobs = [j for j in (project_work.match(cfg, store, c, now) for c in s.changes) if j is not None]
        finally:
            store.close()
        out(f"waker (dry run): project work runs: {project_work.pending(sd)} queued"
            + (f"; would queue {', '.join(j.item for j in jobs)}" if jobs else ""))
    if cfg.waker.proactive.enabled:   # v0.18.0: what the proactive rules would do; nothing is written
        store = _store(cfg)
        try:
            for line in proactive.describe(proactive.plan(cfg, sd, db, store, cursor, now), cfg):
                out(line)
        except Exception as e:  # noqa: BLE001 - a dry run never throws
            out(f"waker (dry run): proactive rules failed: {type(e).__name__}: {cards.clip(str(e), 200)}")
        finally:
            store.close()
    if not s.reasons:
        out("waker (dry run): nothing new; no model")
    else:
        capped = hour >= cfg.waker.max_per_hour or day >= cfg.waker.max_per_day
        out(f"waker (dry run): would {'NOT wake (cap)' if capped else 'wake'}: {', '.join(s.reasons)}; "
            f"{len(s.changes)} change(s); wakes hour {hour}/{cfg.waker.max_per_hour} day {day}/{cfg.waker.max_per_day}")
        for c in s.changes:
            out("  " + json.dumps(c, ensure_ascii=False))
    return 0


def _wake(cfg: Config, sd: Path, db: Path, now: datetime, local_date: str, force: bool, runner: Runner,
          out) -> int:
    w = cfg.waker
    flag = sd / FLAG_NAME
    flagged = flag.exists()
    if flagged:
        try:
            flag.unlink()
        except OSError:
            pass
    paused = read_json(sd / PAUSED)
    if paused:
        if not _pause_cleared(cfg, sd, paused):
            out(f"waker: paused ({paused.get('reason', '?')}); skipped")
            return 0
        (sd / PAUSED).unlink(missing_ok=True)
        out("waker: pause cleared by the owner")
    if w.ledger_push:
        ledger.pull(w.ledger_dir)
    cursor = read_json(sd / CURSOR)
    if cursor is None:
        lseq, eseq = precheck.heads(db)
        loc = _local(now, cfg.timezone)
        write_json(sd / CURSOR, {"ledger_seq": lseq, "event_seq": eseq, "last_check": iso(now),
                                 "ledger_head": precheck.git_head(w.ledger_dir),
                                 "morning_date": loc.date().isoformat() if _morning_due(cfg, now, {}) else ""})
        out(f"waker: baseline written (ledger seq {lseq}, event seq {eseq}); no model")
        return 0
    s = precheck.scan(db, cursor, ledger_dir=w.ledger_dir, now=now)
    if w.work.projects:   # v0.17.0: answer-triggered project runs, queued in code (no model); drained after
        store = _store(cfg)
        try:
            queued = project_work.enqueue(cfg, sd, store, s.changes, now)
        finally:
            store.close()
        if queued:
            out(f"waker: project work queued for {', '.join(queued)}")
    if w.proactive.enabled:   # v0.18.0: stale check, unanswered cards, hub events; no model
        _proactive(cfg, sd, db, s, cursor, now, out)
    if flagged:
        s.add("flag", {})
    morning = _morning_due(cfg, now, cursor)
    if morning:
        s.add("morning", {})
    if force:
        s.add("forced", {})
    if not s.reasons:
        cursor.update(last_check=iso(now), ledger_seq=s.ledger_seq, event_seq=s.event_seq,
                      ledger_head=s.ledger_head or cursor.get("ledger_head", ""))
        write_json(sd / CURSOR, cursor)
        out("waker: nothing new")
        return 0
    if not force:
        until = _holding(cursor, _signature(s), now)
        if until is not None:
            cursor["last_check"] = iso(now)
            write_json(sd / CURSOR, cursor)
            out(f"waker: holding after {cursor.get('fail_count')} failed triage runs in a row; the same changes "
                f"retry at {iso(until)} or on a new change")
            return 0
    hour, day = counts(read_rows(sd / WAKES), now, local_date)
    if hour >= w.max_per_hour or day >= w.max_per_day:
        store = _store(cfg)
        try:
            # one cap card, rewritten in place (it was one per local date, never closed)
            cid = cards.upsert(store, CAP_KEY, title="Dragon waker hit its wake cap",
                               body=f"{hour} wakes this hour (cap {w.max_per_hour}), {day} today (cap "
                                    f"{w.max_per_day}). Changes wait for the next allowed wake: "
                                    f"{', '.join(s.reasons)}.").id
        finally:
            store.close()
        out(f"waker: over the cap (hour {hour}/{w.max_per_hour}, day {day}/{w.max_per_day}); card {cid}")
        return 0
    return _triage(cfg, sd, now, local_date, s, cursor, morning, runner, out)


def _proactive(cfg: Config, sd: Path, db: Path, s: precheck.Scan, cursor: dict, now: datetime, out) -> None:
    """The proactive rules (``dragonos.waker.proactive``) for this pass: their lines go to the output and the ledger
    clone. The proactive ledger commit is the waker's own, so it is not news to the next scan (unless an owner edit
    of the ledger is still undigested). A failure is reported and never stops the wake; the rules keep their own
    cursor (``proactive.json``), so a failed pass loses no hub event: the next pass reads the same page."""
    w = cfg.waker
    store = _store(cfg)
    try:
        lines = proactive.run(cfg, sd, db, store, cursor, now)
    except Exception as e:  # noqa: BLE001 - the triage and the caps still run
        out(f"waker: proactive rules failed: {type(e).__name__}: {cards.clip(str(e), 200)}")
        return
    finally:
        store.close()
    for line in lines:
        out(f"waker: proactive: {line}")
    if not lines or not ledger.usable(w.ledger_dir):
        return
    for line in lines:
        ledger.append(w.ledger_dir, f"- {iso(now)} proactive: {ledger.sanitize(line, 300)}")
    root = Path(w.ledger_dir)
    head = ledger.commit(root, [root / "LEDGER.md"], "proactive " + iso(now), push=w.ledger_push)
    if head and "ledger" not in s.reasons:
        s.ledger_head = head
        cursor["ledger_head"] = head
        write_json(sd / CURSOR, cursor)


def _triage(cfg: Config, sd: Path, now: datetime, local_date: str, s: precheck.Scan, cursor: dict,
            morning: bool, runner: Runner, out) -> int:
    w = cfg.waker
    lines = ledger.tail(w.ledger_dir)
    prompt = build_prompt(prompt_text("triage.md", w.prompt_dir), s.changes, s.reasons, lines,
                          ledger.now_md(w.ledger_dir))
    cwd = w.ledger_dir if ledger.usable(w.ledger_dir) else sd
    proc = runner(triage_argv(cfg.claude_cli or "claude", w.triage_model), input=prompt, cwd=cwd,
                  env=minimal_env(), timeout=w.triage_timeout_s)
    env = parse_envelope(proc.returncode, proc.stdout, proc.stderr)
    row = {"ts": iso(now), "local_date": local_date, "reasons": s.reasons, "model": w.triage_model,
           "rc": proc.returncode, "usage": env.usage, "total_cost_usd": env.cost}
    store = _store(cfg)
    try:
        def own_head(head: str) -> None:
            """The waker's own ledger commit is not news; an owner edit this triage did not digest still is."""
            if "ledger" not in s.reasons:
                cursor["ledger_head"] = head or s.ledger_head or cursor.get("ledger_head", "")

        def paused_by(limit: str) -> int:
            append_row(sd / WAKES, {**row, "outcome": "limit"}, now)
            cid = pause(store, sd, limit, now)
            head = _ledger_write(cfg, sd, store, now, [f"- {iso(now)} wake {','.join(s.reasons)}: PAUSED "
                                                       f"{ledger.sanitize(limit, 200)} | card {cid}"], [])
            own_head(head)   # cursor kept: the same changes go to the first wake after resume
            cursor["last_check"] = iso(now)
            write_json(sd / CURSOR, cursor)
            out(f"waker: paused ({limit}); card {cid}")
            return 0

        if env.limit:
            return paused_by(env.limit)
        done: list[str] = []
        summary, now_text = "", None
        try:
            if not env.ok:
                raise BadTriage(env.error or "run failed")
            answer = parse_answer(env.result)
            summary, now_text = answer["summary"], answer["now"]
        except BadTriage as e:
            if env.ok and LIMIT_RE.search(env.result or ""):   # a limit message with exit 0 and no is_error
                return paused_by(cards.clip(" ".join(env.result.split()), 200))
            return _failed(cfg, sd, store, now, s, cursor, row, env.ok, str(e),
                           env.result or proc.stderr or proc.stdout, own_head, out)
        append_row(sd / WAKES, {**row, "outcome": "ok"}, now)
        done.extend(cards.close_finished_pr_cards(store))   # live cards whose PR merged or closed since
        done.extend(cards.close_resolved_cards(store))      # v0.14.5: live cards whose items all closed since
        jobs: list[Path] = []
        for a in answer["actions"]:
            if a["type"] == "work" and (sd / PAUSED).exists():   # an earlier work run hit a usage/credit stop
                done.append(f"work {a['item']}: skipped (paused)")
                continue
            done.append(_act(cfg, store, runner, sd, a, now, local_date, jobs, out))
        more = " (more changes: next wake)" if s.more else ""
        line = (f"- {iso(now)} wake {','.join(s.reasons)}: {ledger.sanitize(summary, 300)}"
                f" | {ledger.sanitize('; '.join(done) or 'nothing', 600)}{more}")
        cursor.update(last_check=iso(now), ledger_seq=s.ledger_seq, event_seq=s.event_seq,
                      last_wake=iso(now))
        for k in FAIL_FIELDS:
            cursor.pop(k, None)
        cursor["wake_after_fired"] = (list(cursor.get("wake_after_fired") or []) + s.wake_after_fired)[-200:]
        if morning:
            cursor["morning_date"] = local_date
        head = _ledger_write(cfg, sd, store, now, [line], jobs, now_text=now_text)
        cursor["ledger_head"] = head or s.ledger_head or cursor.get("ledger_head", "")
        write_json(sd / CURSOR, cursor)
        out(f"waker: woke ({', '.join(s.reasons)}): {summary}{more}")
        return 0
    finally:
        store.close()


def _failed(cfg: Config, sd: Path, store: Store, now: datetime, s: precheck.Scan, cursor: dict, row: dict,
            ran: bool, error: str, text: str, own_head, out) -> int:
    """A triage that failed or answered unreadably: the cursor stays on this page, the failure is counted, one
    card (rewritten, not doubled) says what happened and, from ``HOLD_FAILS`` in a row, that the waker holds."""
    outcome = "unreadable" if ran else "failed"
    append_row(sd / WAKES, {**row, "outcome": outcome}, now)
    fails = int(cursor.get("fail_count") or 0) + 1
    what = "triage output unreadable" if ran else "triage run failed"
    body = (f"{error}.\n\nExcerpt:\n\n{cards.clip(text, 500)}\n\n"   # upsert redacts paths, tokens
            "The cursor did not move: the same changes go to the next wake.")
    if fails >= HOLD_FAILS:
        until = now + timedelta(minutes=HOLD_MINUTES)
        body += (f"\n\nHolding: {HOLD_FAILS} or more runs failed in a row, so the same changes are not retried "
                 f"before {iso(until)} unless something new arrives (`dragonos wake --force` retries now). "
                 "A missing or expired token is fixed with `claude setup-token` into the waker's env file.")
    cid = cards.upsert(store, FAIL_KEY, title=f"Dragon waker: {what}", body=body).id
    head = _ledger_write(cfg, sd, store, now, [f"- {iso(now)} wake {','.join(s.reasons)}: {what} "
                                               f"({ledger.sanitize(error, 200)}) | card {cid}; changes kept"], [])
    own_head(head)
    cursor.update(last_check=iso(now), fail_count=fails, fail_at=iso(now), fail_sig=_signature(s))
    write_json(sd / CURSOR, cursor)
    out(f"waker: {what} ({cards.clip(error, 200)}); card {cid}; cursor kept ({fails} in a row)")
    return 0


def _act(cfg: Config, store: Store, runner: Runner, sd: Path, a: dict, now: datetime, local_date: str,
         jobs: list[Path], out) -> str:
    if a["type"] == "card":
        key = "t:" + hashlib.sha256(a["title"].encode("utf-8")).hexdigest()[:16]
        stale = cards.finished_pr(store, a["title"], a["body"], a["project"])
        if stale is not None:   # a merged/closed PR: a card (and its "yes") would start work on a finished PR
            return (f"card refused: {stale.id} is already {stale.state} "
                    f"({cards.clip(a['title'], 80)})")
        refs = cards.clean_refs(store, a.get("refs"))
        if not refs and cards.summary_shaped(a["kind"], a["options"]):
            # review 0.14.5: ids are read from the text only for an acknowledge-only flag (a summary of alerts); a
            # decision card that cites a closed item as context is never refused or auto-closed on that mention
            refs = cards.parse_refs(store, f"{a['title']}\n{a['body']}")
        if cards.all_finished(store, refs):   # v0.14.5: a summary of alerts that have all closed is stale
            return f"card refused: {', '.join(refs)} already closed ({cards.clip(a['title'], 80)})"
        # a card about questions already waiting on the owner (a queue line, a ready PR) is a copy; the
        # ids in the text count here even for a decision card (enforced in code, the prompt says so too)
        waiting = cards.waiting_copy(store, refs or cards.parse_refs(store, f"{a['title']}\n{a['body']}"))
        if waiting:
            return f"card refused: {', '.join(waiting)} already waits on the owner ({cards.clip(a['title'], 80)})"
        key = cards.key_for_refs(store, refs) or key   # a reworded card about the same items rewrites the live one
        opts = [Option(o["id"], o["label"], recommended=o["recommended"]) for o in a["options"]] or None
        item = cards.upsert(store, key, title=a["title"], body=a["body"], kind=a["kind"], options=opts,
                            project=a["project"], major=a["major"], refs=refs)
        return f"card {item.id} {cards.clip(a['title'], 80)}"
    if a["type"] == "note":
        return f"note: {a['text']}"
    if a["item"] in project_work.queued_items(sd):   # v0.17.0: the project rule owns this item's work
        return f"work {a['item']}: skipped (a project work run is queued or ran for it)"
    try:
        target = store.get(a["item"])
    except KeyError:
        target = None
    if target is not None and target.source == cards.SOURCE:
        stale = cards.finished_pr(store, target.title, target.body, target.project)
        if stale is not None:   # the card's PR merged or closed: no work run on a finished PR
            return f"work {a['item']}: refused, {stale.id} is already {stale.state}"
    if ledger.usable(cfg.waker.ledger_dir):
        jobs.append(ledger.write_job(cfg.waker.ledger_dir, a["item"], a["plan"], a["note"], iso(now)))
    res = work.launch(cfg, store, runner, sd, item_id=a["item"], plan=a["plan"], note=a["note"], now=now,
                      local_date=local_date)
    if res.limit:
        cid = pause(store, sd, res.limit, now)
        return f"{res.line} | paused, card {cid}"
    return res.line


def _drain(cfg: Config, sd: Path, now: datetime, local_date: str, runner: Runner, out) -> None:
    """v0.17.0: run at most one queued project job after the wake (never while paused); its line goes to the
    ledger, a usage stop pauses the waker."""
    if not cfg.waker.work.projects or (sd / PAUSED).exists() or not project_work.pending(sd):
        return
    store = _store(cfg)
    try:
        res = project_work.drain(cfg, store, runner, sd, now, local_date)
        if res is None:
            return
        line = res.line
        if res.limit:
            line += f" | paused, card {pause(store, sd, res.limit, now)}"
        _ledger_write(cfg, sd, store, now, [f"- {iso(now)} {ledger.sanitize(line, 600)}"], [])
        out(f"waker: {line}")
    finally:
        store.close()


def run_project(cfg: Config, item_id: str, *, now_run: bool = False, runner: Runner = run,
                now: datetime | None = None, out=print) -> int:
    """``dragonos waker run-project <item> [--now]`` (v0.17.0): queue a project run for an answered item again (or
    for the first time). By default it touches the wake flag, so the waker unit (which holds the model token) runs it
    within seconds; ``--now`` drains it in this process, under the wake lock (the token must be in the environment).
    The item must match a ``waker.work.projects`` rule."""
    now = now or datetime.now(timezone.utc)
    sd = waker_state_dir(cfg.waker)
    store = _store(cfg)
    try:
        job = project_work.match(cfg, store, {"why": "owner", "item": item_id}, now)
        if job is None:
            out(f"waker: {item_id} matches no waker.work.projects rule (project or source, state done, answer "
                "option); nothing queued")
            return 1
        job.key = f"{job.key}@manual-{iso(now)}"
        project_work.push(sd, job)
    finally:
        store.close()
    sd.mkdir(parents=True, exist_ok=True)
    if not now_run:
        (sd / FLAG_NAME).touch()
        out(f"waker: project work queued for {item_id}; the next wake runs it (wake flag touched)")
        return 0
    local_date = _local(now, cfg.timezone).date().isoformat()
    try:
        with Lock(sd / "wake.lock"):
            _drain(cfg, sd, now, local_date, runner, out)
    except Busy:
        out("waker: a wake is running; the job stays queued for the next wake")
    return 0


def _oldest_text(item) -> str:
    """``<id>: <title>`` for NOW.md; a mail item (Hubs build Phase 7b: untrusted mail text) or a hub card (Phase 9) by
    its id alone."""
    return item.id if item.source in precheck.UNTRUSTED else f"{item.id}: {item.title}"


def _ledger_write(cfg: Config, sd: Path, store: Store, now: datetime, lines: list[str], jobs: list[Path], *,
                  now_text: str | None = None) -> str:
    w = cfg.waker
    if not ledger.usable(w.ledger_dir):
        return ""
    for ln in lines:
        ledger.append(w.ledger_dir, ln)
    waiting = decisions(store.list_items(state="needs-owner"))   # v0.14.5: notices never count
    oldest = min(waiting, key=lambda it: it.updated) if waiting else None
    paused = read_json(sd / PAUSED)
    hour, day = counts(read_rows(sd / WAKES), now, _local(now, cfg.timezone).date().isoformat())
    fields = {
        "Doing": "-",
        "Waiting on you": f"{len(waiting)}" + (f" (oldest {_oldest_text(oldest)})" if oldest else ""),
        "Last woke": iso(now),
        "Next check": iso(now + timedelta(minutes=5)),
        "Health": f"paused: {paused.get('reason') if paused else 'no'} · wakes hour {hour}/{w.max_per_hour}"
                  f" day {day}/{w.max_per_day}",
        "Now": now_text or "",
    }
    why = [ln for ln in ledger.tail(w.ledger_dir, 50) if ln.startswith("- ")]
    ledger.write_now(w.ledger_dir, fields, why)
    root = Path(w.ledger_dir)
    return ledger.commit(root, [root / "LEDGER.md", root / "NOW.md", *jobs], "wake " + iso(now),
                         push=w.ledger_push)


def resume(cfg: Config, out=print) -> int:
    sd = waker_state_dir(cfg.waker)
    if not (sd / PAUSED).exists():
        out("waker: not paused")
        return 0
    (sd / PAUSED).unlink(missing_ok=True)
    out("waker: pause cleared")
    return 0


def status(cfg: Config, now: datetime | None = None, out=print) -> int:
    w = cfg.waker
    now = now or datetime.now(timezone.utc)
    sd = waker_state_dir(w)
    cursor = read_json(sd / CURSOR) or {}
    paused = read_json(sd / PAUSED)
    rows = read_rows(sd / WAKES)
    hour, day = counts(rows, now, _local(now, cfg.timezone).date().isoformat())
    out(f"enabled: {'yes' if w.enabled else 'no'} (work runs: {'on' if w.work.enabled else 'off'})")
    if w.work.projects:
        out("project work runs: " + "; ".join(f"{slug} on {', '.join(pw.on_answers)}"
                                             for slug, pw in w.work.projects.items())
            + f" ({project_work.pending(sd)} queued)")
    if w.proactive.enabled or cfg.hubs.map:
        for line in proactive.status_lines(cfg, sd, now):
            out(line)
    out(f"state dir: {sd}")
    out(f"paused: {paused.get('reason') + ' (card ' + str(paused.get('card')) + ')' if paused else 'no'}")
    out("cursor: " + (f"ledger seq {cursor.get('ledger_seq')}, event seq {cursor.get('event_seq')}, "
                      f"last check {cursor.get('last_check')}" if cursor else "none (next wake writes the baseline)"))
    out(f"wakes: {hour}/{w.max_per_hour} this hour, {day}/{w.max_per_day} today")
    last = rows[-1] if rows else None
    out("last wake: " + (f"{last.get('ts')} ({', '.join(last.get('reasons') or [])}) {last.get('outcome', '')}"
                         if last else "never"))
    return 0
