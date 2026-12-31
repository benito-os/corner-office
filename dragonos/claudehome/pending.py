"""The home-change card (spec G10, box only; Exercise 12).

A box session that edits a laptop-authored file (``boxlinks.LAPTOP_AUTHORED``: the map, a skill, ``plugins.txt``,
``box/*``) or a guarded one (``boxlinks.GUARDED``: ``agents/*``, Hubs build Phase 8) is not reverted silently
and never pushed on its own. Before every box sync cycle (a session's end, the pull before a first turn, Dragon's
10-minute push) ``collect``:

- reads the map's edit from the generated ``projects/CLAUDE.md`` minus the header,
- copies each edited file and its unified diff to ``<dest_root>/<sid>/`` (``change.json`` + ``files/<path>``;
  a later collect for the same session merges in, the newest copy of a path wins),
- restores those paths in the clone's working tree (``git checkout -- <paths>``; a new file is removed; never a
  reset), so pulls stay clean, and regenerates the map.

The session gets one ``home-change`` end card (``card``) listing every file with its diff. The owner's answer
(``answer``: accept and decline per file; a file in neither list is declined) reaches the box as session work,
and ``apply`` commits the accepted files from the box side and pushes; declined copies are dropped. A guarded
file (``agents/*``) is never committed, even when accepted (``GUARDED_REFUSED``); the card's title names agent
definitions when every file is one (``AGENTS_TITLE``).

Harden H5 (S-8, H-R16): what the owner saw is what is committed. ``change.json`` and the card carry ``base`` (the
clone's HEAD at the collect) and per file ``sha256`` (of the pending copy) and ``cut`` (the diff was cut for the
card). A card (``home-change-<sid>-<n>``) is frozen until answered: a collect while it is open puts its edits in
``<sid>/next/``, which becomes card ``<n>+1`` after the answer. ``apply`` commits an accepted file only when its
pending copy still has the card's sha256, the diff recomputed from ``base`` is the delivered (shown) diff, and the
path did not change between ``base`` and HEAD (then it waits for the next card: "it will come back"); any other
refusal discards the copy. Each refusal is a note naming the path.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

from dragonos.claudehome import boxlinks
from dragonos.claudehome.sync import (
    WAITING_LINE,
    ClaudeHome,
    RunGit,
    SyncError,
    SyncResult,
    _first_line,
    _porcelain,
    _remove_file,
    default_run_git,
    scrub_guarded,
)

KIND = "home-change"
TITLE = "Skill change from session {name}: accept?"
AGENTS_TITLE = "Agent definition change from session {name}"   # every file under boxlinks.GUARDED: Decline only
GUARDED_NOTE = "a guarded path; it changes only in the Claude home repo"
GUARDED_REFUSED = "home change refused: {path} is " + GUARDED_NOTE + " (copy discarded)"
CHANGE_FILE = "change.json"
FILES_DIR = "files"
MAX_DIFF = 20_000            # characters of one file's diff on the card (the full copy stays in the pending dir)
DIFF_CUT = "\n... (diff cut: the full file is in the session host's home-pending copy)\n"
BINARY_DIFF = "(binary file changed)\n"
AUTHORED_PATHSPEC = tuple(p.rstrip("/") for p in boxlinks.BOX_HELD)
GUARDED_PATHSPEC = tuple(p.rstrip("/") for p in boxlinks.GUARDED)
NEXT_DIR = "next"            # harden H-R16: edits collected while the card is open (the next card)
COUNTER = ".{sid}.n"         # the last card number given to a session (never reused: serve keeps first-seen cards)
CUT_LINE = "too large to review on the phone: decline, or review on the laptop"
STALE = "changed since the card; it will come back"
OPEN_LINE = "a home-change card is open"   # R-S2: serve's 409 to a PUT adding a second card (the host retries)

# {"sid", "n", "base", "files": [{"path", "diff", "sha256", "cut", "deleted"}]}
HomeChange = dict


def _git(clone: Path, run_git: RunGit, timeout: float, *args: str, check: bool = True):
    try:
        r = run_git(list(args), cwd=clone, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise SyncError(f"git {args[0]} timed out after {timeout} s") from None
    except OSError as e:
        raise SyncError(f"git {args[0]}: {e}") from None
    if check and r.returncode != 0:
        raise SyncError(f"git {args[0]}: {_first_line(r.stderr or r.stdout)}")
    return r


def _read_text(path: Path) -> str | None:
    try:
        data = path.read_bytes()
    except OSError:
        return None
    return data.decode("utf-8", "replace")


def _diff_cut(rel: str, old: str | None, new: str | None) -> tuple[str, bool]:
    """The card's diff of ``rel`` from ``old`` to ``new`` (None: absent) and whether it was cut (a binary file
    counts as cut: there is nothing to review on the phone, Decline only, fix r1)."""
    if (old is not None and "\0" in old) or (new is not None and "\0" in new):
        return BINARY_DIFF, True
    lines = difflib.unified_diff((old or "").splitlines(keepends=True), (new or "").splitlines(keepends=True),
                                 fromfile=f"a/{rel}" if old is not None else "/dev/null",
                                 tofile=f"b/{rel}" if new is not None else "/dev/null")
    text = "".join(line if line.endswith("\n") else line + "\n" for line in lines)
    return (text[:MAX_DIFF] + DIFF_CUT, True) if len(text) > MAX_DIFF else (text, False)


def _sha256(path: Path) -> str:
    """The sha256 of a pending copy; '' when there is none (a deleted file)."""
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


def _show(clone: Path, run_git: RunGit, timeout: float, rev: str, rel: str) -> str | None:
    """``rel`` at ``rev`` (None: absent there, or no ``rev``)."""
    if not rev:
        return None
    r = _git(clone, run_git, timeout, "show", f"{rev}:{rel}", check=False)
    return r.stdout if r.returncode == 0 else None


def _head(clone: Path, run_git: RunGit, timeout: float) -> str:
    r = _git(clone, run_git, timeout, "rev-parse", "HEAD", check=False)
    return r.stdout.strip() if r.returncode == 0 else ""


def file_cut(f: dict) -> bool:
    """A card file that cannot be reviewed on the phone: its ``cut`` flag, a diff ending in the cut line, or a
    binary file's diff (H5, fix r1). The phone's ``homeCard`` uses the same rule."""
    diff = str(f.get("diff") or "")
    return f.get("cut") is True or diff.endswith(DIFF_CUT) or diff == BINARY_DIFF


def is_cut(card_: dict) -> bool:
    """A card any of whose files is cut (``file_cut``): Decline only (H5)."""
    return any(isinstance(f, dict) and file_cut(f) for f in card_.get("files") or [])


def _merge3(clone: Path, run_git: RunGit, timeout: float, current: str, base: str, other: str) -> str | None:
    """``git merge-file -p``: ``other``'s change from ``base`` applied on ``current``; None on a conflict."""
    tmp = clone / ".git" / "dragonos-merge"
    tmp.mkdir(exist_ok=True)
    names = []
    for name, text in (("current", current), ("base", base), ("other", other)):
        (tmp / name).write_bytes(text.encode("utf-8"))
        names.append((tmp / name).as_posix())
    try:
        r = _git(clone, run_git, timeout, "merge-file", "-p", *names, check=False)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return r.stdout if r.returncode == 0 else None


def _map_into_clone(clone: Path, projects: Path, run_git: RunGit, timeout: float) -> str | None:
    """A session's edit of the generated map (it differs from the last generated text, ``boxlinks.map_edited``)
    into the clone's ``map/CLAUDE.md`` (minus the header), so git sees it. The edit is the change from the map it
    was made on; a map pulled since then keeps the laptop's change (three-way merge; on a conflict the session's
    text, so the card shows what accepting it would undo). No edit: the clone's map is never touched (an accepted
    or pulled map is not reverted)."""
    hand = boxlinks.hand_made(clone, projects)
    if hand is not None:   # first install: the owner's own file is the edit (kept; it becomes the base)
        target = clone / boxlinks.MAP_FILE
        edited = boxlinks.map_from_generated(hand, boxlinks.header_of(clone))
        if edited != (_read_text(target) or ""):
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(edited.encode("utf-8"))
        return hand
    live = boxlinks.map_edited(clone, projects)
    if live is None:
        return None
    header = boxlinks.header_of(clone)
    edited = boxlinks.map_from_generated(live, header)
    was = boxlinks.map_from_generated(boxlinks.map_base(clone) or "", header)
    target = clone / boxlinks.MAP_FILE
    head = _read_text(target) or ""
    new = edited if was == head else (_merge3(clone, run_git, timeout, head, was, edited) or edited)
    if new != head:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(new.encode("utf-8"))


def _settle_map(clone: Path, projects: Path, hand: str | None) -> None:
    """After a collect: the map generated again (the edit is in the pending copy), except a first install's own
    file, which stays as it is and becomes the base (the next cycles see no edit until it changes)."""
    if hand is not None and boxlinks.read_text(projects / boxlinks.GENERATED) == hand:
        boxlinks.save_base(clone, hand)
        boxlinks.keep(clone, hand)
    else:
        boxlinks.write_map(clone, projects, force=True)


def _load_set(set_dir: Path) -> HomeChange | None:
    try:
        data = json.loads((Path(set_dir) / CHANGE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("files"), list) or not data["files"]:
        return None
    n = data.get("n")
    return {"sid": str(data.get("sid") or ""), "n": n if isinstance(n, int) and not isinstance(n, bool) and n >= 1
            else 1, "base": str(data.get("base") or ""),
            "files": [f for f in data["files"] if isinstance(f, dict) and isinstance(f.get("path"), str)
                      and f["path"]]}


def load(dest_root: Path, sid: str) -> HomeChange | None:
    """The session's open card's change (``<sid>/change.json``; frozen until answered), or None."""
    change = _load_set(Path(dest_root) / sid)
    if change is not None:
        change["sid"] = sid
    return change


def pending_sids(dest_root: Path) -> list[str]:
    root = Path(dest_root)
    return sorted(p.name for p in root.iterdir() if not p.name.startswith(".") and (p / CHANGE_FILE).is_file()) \
        if root.is_dir() else []


def discard(dest_root: Path, sid: str) -> None:
    """Drop the session's pending copies, the open card's and the next ones (its card counter stays)."""
    shutil.rmtree(Path(dest_root) / sid, ignore_errors=True)


def _write_set(set_dir: Path, change: HomeChange) -> None:
    set_dir.mkdir(parents=True, exist_ok=True)
    tmp = set_dir / (CHANGE_FILE + ".tmp")
    tmp.write_text(json.dumps(change, indent=1), encoding="utf-8")
    os.replace(tmp, set_dir / CHANGE_FILE)


def _bump(dest_root: Path, sid: str, at_least: int = 0) -> int:
    """The session's next card number (H-R16: never one serve has seen for it)."""
    path = Path(dest_root) / COUNTER.format(sid=sid)
    try:
        last = int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        last = 0
    n = max(last, at_least) + 1
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(n), encoding="utf-8")
    return n


def _put(set_dir: Path, sid: str, sources: dict[str, Path | None], clone: Path, run_git: RunGit, timeout: float,
         *, n: int | None = None) -> HomeChange | None:
    """Merge ``sources`` (relpath -> the file to copy; None: deleted) into the pending set at ``set_dir`` (the
    newest copy of a path wins), then every file's diff, sha256 and cut again from the clone's HEAD, which becomes
    the set's ``base``. A file back to HEAD leaves the set; an empty set is removed (None)."""
    existing = _load_set(set_dir)
    entries = {f["path"]: bool(f.get("deleted")) for f in (existing or {}).get("files", [])}
    files_dir = set_dir / FILES_DIR
    for rel, src in sources.items():
        copy = files_dir / rel
        if src is not None:
            copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, copy)
        elif copy.exists():
            copy.unlink()
        entries[rel] = src is None
    head = _head(clone, run_git, timeout)
    out = []
    for rel in sorted(entries):
        copy = files_dir / rel
        new = None if entries[rel] else _read_text(copy)
        old = _show(clone, run_git, timeout, head, rel)
        if old == new:   # back to HEAD (an edit undone): nothing to ask
            if copy.exists():
                copy.unlink()
            continue
        diff, cut = _diff_cut(rel, old, new)
        out.append({"path": rel, "diff": diff, "sha256": _sha256(copy) if new is not None else "", "cut": cut,
                    "deleted": new is None})
    if not out:
        shutil.rmtree(set_dir, ignore_errors=True)
        return None
    change = {"sid": sid, "n": n if n is not None else (existing or {}).get("n"), "base": head, "files": out}
    _write_set(set_dir, change)
    return change


def _finish(dest_root: Path, sid: str, clone: Path, run_git: RunGit, timeout: float) -> HomeChange | None:
    """The open card is answered: its copies go; the edits collected meanwhile (``next/``) become the next card
    (``<n>+1``, diffs from the HEAD now). The new open change, or None."""
    dest_root = Path(dest_root)
    cur, nxt = dest_root / sid, dest_root / sid / NEXT_DIR
    old = _load_set(cur)
    if _load_set(nxt) is None:
        discard(dest_root, sid)
        return None
    tmp = dest_root / f".{sid}.promote"
    shutil.rmtree(tmp, ignore_errors=True)
    os.replace(nxt, tmp)
    shutil.rmtree(cur, ignore_errors=True)
    os.replace(tmp, cur)
    change = _put(cur, sid, {}, clone, run_git, timeout,
                  n=_bump(dest_root, sid, at_least=(old or {}).get("n") or 0))
    if change is not None:
        change["sid"] = sid
    return change


def collect(clone: Path, projects: Path, sid: str, dest_root: Path, *, run_git: RunGit | None = None,
            timeout: float = 30.0) -> HomeChange | None:
    """The laptop-authored edits in the clone (and the map's in ``projects/CLAUDE.md``) for session ``sid``: copied
    with their diffs to ``dest_root/<sid>/``, restored in the clone, the map regenerated. While the session's card
    is open (H-R16) they go to ``<sid>/next/`` instead and the open card's change is returned unchanged. The open
    change, or None when there is none. SyncError on a git failure (the cycle then fails: nothing is committed or
    pushed)."""
    clone, projects, dest_root = Path(clone), Path(projects), Path(dest_root)
    run_git = run_git or default_run_git
    # Hubs build Phase 8: a link or FIFO under agents/ is removed unread (a tracked file it replaced shows as deleted);
    # edits beside it stay to be collected first, and index bits that would hide an edit are cleared
    scrub_guarded(clone, GUARDED_PATHSPEC)
    files = [f for f in _git(clone, run_git, timeout, "ls-files", "-z", "--", *GUARDED_PATHSPEC,
                             check=False).stdout.split("\0") if f]
    for i in range(0, len(files), 200):
        for flag in ("--no-skip-worktree", "--no-assume-unchanged"):
            _git(clone, run_git, timeout, "update-index", flag, "--", *files[i:i + 200], check=False)
    hand = _map_into_clone(clone, projects, run_git, timeout)
    st = _git(clone, run_git, timeout, "status", "--porcelain", "-z", "-uall", "--", *AUTHORED_PATHSPEC)
    paths, deleted = _porcelain(st.stdout)
    rels = sorted({p for p in paths + deleted if boxlinks.is_held(p)})
    current = load(dest_root, sid)
    if not rels:
        _settle_map(clone, projects, hand)
        return current
    # H-R16: an open card is frozen; edits collected while it is open wait in ``next/`` (the next card)
    target = dest_root / sid / NEXT_DIR if current is not None else dest_root / sid
    if current is None:
        shutil.rmtree(target, ignore_errors=True)   # a set without its change.json is a leftover
    tracked = [rel for rel in rels if _show(clone, run_git, timeout, "HEAD", rel) is not None]
    # a new card's number is taken before its change.json is written (fix r1: never a file without its n)
    made = _put(target, sid, {rel: (clone / rel if (clone / rel).is_file() else None) for rel in rels},
                clone, run_git, timeout, n=_bump(dest_root, sid) if current is None else None)
    if tracked:   # from HEAD, index included: a staged edit never survives into the cycle's commit
        _git(clone, run_git, timeout, "checkout", "HEAD", "--", *tracked)
    for rel in rels:
        if rel not in tracked:
            _remove_file(clone / rel, stop=clone)
    _settle_map(clone, projects, hand)
    return current if current is not None else made


def card(change: HomeChange, name: str) -> dict:
    """The session's ``home-change`` end card (one open at a time, ``home-change-<sid>-<n>``; H5: each file's
    diff, sha256 and cut flag, and the ``base`` it was collected on)."""
    guarded = bool(change["files"]) and all(boxlinks.is_guarded(f["path"]) for f in change["files"])
    title = (AGENTS_TITLE if guarded else TITLE).format(name=name)
    out = {"id": f"{KIND}-{change['sid']}-{change.get('n') or 1}", "kind": KIND, "title": title,
           "base": change.get("base") or "",
           "files": [{"path": f["path"], "diff": f.get("diff", ""), "sha256": f.get("sha256") or "",
                      "cut": file_cut(f), **({"guarded": True} if boxlinks.is_guarded(f["path"]) else {})}
                     for f in change["files"]]}
    if guarded:   # Hubs build Phase 8: nothing to accept: the card offers Decline only, with this line
        out["guarded"] = True
        out["note"] = GUARDED_NOTE
    return out


def shown(card_: dict, paths: list[str] | None = None) -> dict:
    """``{path: {"sha256", "diff"}}`` of a card's files (only ``paths`` when given): what the owner saw, carried
    by the accept delivery (H5)."""
    out = {}
    for f in card_.get("files") or []:
        if isinstance(f, dict) and isinstance(f.get("path"), str) and (paths is None or f["path"] in paths):
            out[f["path"]] = {"sha256": str(f.get("sha256") or ""), "diff": str(f.get("diff") or "")}
    return out


def answer(card_: dict, accept, decline) -> dict:
    """The owner's reply to a home-change card, checked: ``{"accept": [...], "decline": [...]}`` where every path
    is one of the card's and none is in both; a card file in neither list is declined. ValueError otherwise."""
    known = [f.get("path") for f in card_.get("files") or [] if isinstance(f, dict)]
    out = {}
    for key, value in (("accept", accept), ("decline", decline)):
        value = [] if value is None else value
        if not isinstance(value, list) or not all(isinstance(p, str) for p in value):
            raise ValueError(f"{key} must be a list of paths")
        unknown = [p for p in value if p not in known]
        if unknown:
            raise ValueError(f"not on the card: {unknown[0]}")
        out[key] = list(dict.fromkeys(value))
    both = set(out["accept"]) & set(out["decline"])
    if both:
        raise ValueError(f"both accepted and declined: {sorted(both)[0]}")
    out["decline"] += [p for p in known if p not in out["accept"] and p not in out["decline"]]
    return out


def _refusal(p: str, f: dict, delivered, copy: Path, again: str) -> str | None:
    """Why the accepted file ``p`` may not be committed as shown (H5, S-8), or None."""
    if file_cut(f):
        return f"home change refused: {p} was too large to review on the phone (copy discarded)"
    if not isinstance(delivered, dict) or not isinstance(delivered.get("sha256"), str) \
            or not isinstance(delivered.get("diff"), str):
        return f"home change refused: {p} is not what the card showed (copy discarded)"
    want = str(f.get("sha256") or "")
    if delivered["sha256"] != want or _sha256(copy) != want:
        return f"home change refused: {p} changed after the card was shown (copy discarded)"
    if again != delivered["diff"]:
        return f"home change refused: {p} is not what the card showed (copy discarded)"
    return None


def apply(change: HomeChange, accept: list[str], home: ClaudeHome, dest_root: Path,
          files: dict | None = None) -> SyncResult:
    """Commit the accepted files of ``change`` (their pending copies) to the Claude home from this host and push
    (the automatic push: nothing before the owner's first push, B-53); then drop the pending copy (the declined
    files with it) and promote the next card's edits (H-R16). A failed commit keeps the copy (the card stays) and
    returns the failure. ``files`` (H5, S-8): the delivery's ``{path: {sha256, diff}}`` as the owner saw them; an
    accepted file is committed only when its copy's sha256 and the diff recomputed from ``base`` match them, and
    not when the path moved between ``base`` and HEAD (it goes to the next card). ``notes``: one per refusal."""
    sid = change["sid"]
    dest_root = Path(dest_root)
    clone, run_git, timeout = home.clone, home.run_git, home.timeout
    by_path = {f["path"]: f for f in change["files"]}
    take = [p for p in dict.fromkeys(accept) if p in by_path]
    if not take:
        if boxlinks.MAP_FILE in by_path:
            boxlinks.unkeep(home.clone)   # declined: the generated map replaces a kept first-install file
        _finish(dest_root, sid, clone, run_git, timeout)
        return SyncResult(ok=True, action="push", skipped=True)
    if not home.armed():
        return SyncResult(ok=False, action="push", error=WAITING_LINE)
    src = dest_root / sid / FILES_DIR
    base, head = str(change.get("base") or ""), home.head()
    delivered = files if isinstance(files, dict) else {}
    notes: list[str] = []
    ok: list[str] = []
    stale: list[str] = []
    try:
        for p in take:
            f = by_path[p]
            if boxlinks.is_guarded(p):   # Hubs build Phase 8: agents/ flows from the repo only; never committed here
                notes.append(GUARDED_REFUSED.format(path=p))
                continue
            at_base = _show(clone, run_git, timeout, base, p)
            new = None if f.get("deleted") else _read_text(src / p)
            why = _refusal(p, f, delivered.get(p), src / p, _diff_cut(p, at_base, new)[0])
            if why is not None:
                notes.append(why)
            elif at_base != _show(clone, run_git, timeout, head, p):
                stale.append(p)   # H-R16: a pull moved the path since the card; it comes back on the next one
                notes.append(f"home change: {p} {STALE}")
            else:
                ok.append(p)
        if ok:
            home.commit_files({p: None if by_path[p].get("deleted") else src / p for p in ok},
                              f"{home.host}: home change from session {sid}")
        if stale:
            waiting = {x["path"] for x in (_load_set(dest_root / sid / NEXT_DIR) or {}).get("files", [])}
            _put(dest_root / sid / NEXT_DIR, sid,   # a newer edit of the path collected meanwhile wins
                 {p: None if by_path[p].get("deleted") else src / p for p in stale if p not in waiting},
                 clone, run_git, timeout)
    except (SyncError, OSError) as e:
        return SyncResult(ok=False, action="push", error=_first_line(str(e)), notes=notes)
    if boxlinks.MAP_FILE in by_path:
        boxlinks.unkeep(home.clone)   # answered: the map is generated again (from the accepted text, or not)
    _finish(dest_root, sid, clone, run_git, timeout)
    if not ok:
        return SyncResult(ok=True, action="push", skipped=True, notes=notes)
    res = home.push(f"home change from session {sid}", auto=True)
    res.notes, res.applied = notes + res.notes, ok
    return res
