"""The pinned Dragon session's store routes (v0.13.0 Task 10, spec G8), composed into ``DeskHandler`` as a mixin:
``POST /api/dragon/<tool>`` and the nonce of Dragon's owner message in a box host's work reply.

An owner message to Dragon opens a turn window (``lanes.dragon.DragonTurns``, memory only; ``session_routes.
_owner_send``) whose nonce rides with the delivery; a store call is accepted only from the Dragon host's token
(harden H3: a box host token with the ``dragon`` flag, holding the poll lease), for Dragon's sid, inside that window
and with its nonce. Every call is ledgered. Moved out of ``session_routes`` (pure move).
"""
from __future__ import annotations

import datetime as _dt
import json
import logging

from dragonos.cards import card_only, confirm_text, payload_digest, payload_text
from dragonos.desk.answers import AnswerError, answer_item
from dragonos.desk.bridge_v1 import LAPTOP_SOURCE
from dragonos.desk.plumbing import _Reply
from dragonos.desk.session_routes import MAX_SEND
from dragonos.lanes.dragon import (
    COMMON_WORDS,
    DRAGON_HOST,
    DRAGON_ID_PREFIX,
    DRAGON_VIA,
    LEASE_HEADER,
    LEASE_REFUSED,
    NAME_THE_CARD,
    NEEDS_CONFIRM,
    NO_TURN,
    NONCE_HEADER,
    STORE_TOOL_NAMES,
    Turn,
    find_dragon,
    folder_named,
    ledger_line,
    mode_named,
    name_is_ref,
    owner_answers,
    owner_says,
)
from dragonos.lanes.records import Session
from dragonos.maillinks import is_mail_source
from dragonos.lanes.session_cards import (
    card_json,
    option_key,
    session_card_only,
    session_confirm_text,
    session_payload,
)
from dragonos.store.projects import host_dir

log = logging.getLogger("dragonos.desk")

DRAGON_TOOLS = STORE_TOOL_NAMES   # POST /api/dragon/<one of these> (Task 10)
# Harden H3: the body field a Dragon call's ledger line names (answer_card: its ref and option).
DRAGON_REF_FIELD = {"file_task": "title", "note": "id", "start_session": "name", "open_session_on_item": "id",
                    "attach_session": "target"}
# Harden H3 owner text rules (S-5, S-10): the refusals Dragon reports.
SAY_THE_OPTION = "say the option"
SAY_LAPTOP = "the owner did not say laptop"
NAME_THE_FOLDER = "the owner did not name the folder"
NAME_THE_ITEM = "the owner did not name the item"
LAPTOP = "laptop"


class DragonRoutesMixin:
    """Dragon's store routes; it uses ``SessionRoutesMixin``'s helpers (``_session_start``, ``_owner_send``,
    ``_session_answer``, ``_session_append``, ``_thread_session``, ``_session_local``, ``_surface``, ``_attach``)."""

    # -- the pinned Dragon's store routes (Task 10, spec G8) ---------------------------------------------
    def _dragon_work(self, work: list[dict], lease: str | None) -> list[dict]:
        """The Dragon host's poll of Dragon's work (harden H3): an owner message of Dragon carries its open turn's
        nonce (``nonce``, from serve's memory; never written), only while ``lease`` holds the poll lease."""
        if not self.dragon_lease.check(lease):
            return work
        for w in work:
            entry = w.get("entry") if isinstance(w.get("entry"), dict) else {}
            if w.get("action") == "session_deliver" and entry.get("type") == "send":
                nonce = self.dragon_turns.nonce_for(w.get("sid"), entry.get("id") or "")
                if nonce:
                    w["nonce"] = nonce
        if work:
            self.dragon_lease.starting(lease)   # M-4: a slow Dragon start never opens the lease's window
        return work

    def _dragon_call(self, tool: str) -> None:
        """``POST /api/dragon/<tool> {sid, ...}`` with ``X-Dragon-Nonce`` and ``X-Host-Lease``: one Dragon store
        tool. 403 ``no open owner turn`` unless the caller is the Dragon host's token (kind ``host`` role ``box``,
        the ``dragon`` flag), the sid is Dragon's, an owner turn of Dragon is open and the nonce is that turn's;
        403 ``lease`` from a Dragon token without the poll lease (harden H3). Every call from the Dragon host's
        token, refused or not, writes one ledger line ``dragon: <tool> <ref or title> (<status>)``; a call from any
        other caller is refused before the body is read and only logged (final review M-3: no ledger noise)."""
        if not self._dragon_principal():
            p = self.principal
            log.info("dragon: %s refused: the caller (%s) is not the Dragon host", tool,
                     getattr(p, "name", None) or "no token")
            raise _Reply(403, {"error": NO_TURN})
        body: dict = {}
        try:
            body = self._read_json()
            dragon, turn = self._dragon_turn(body)
            out = getattr(self, f"_dragon_{tool}")(dragon, turn, body)
        except _Reply as e:
            error = e.body.get("error") if isinstance(e.body, dict) else None
            self._dragon_ledger(ledger_line(tool, self._dragon_ref(tool, body), f"{e.status} {error or ''}".strip()))
            raise
        except Exception as e:
            self._dragon_ledger(ledger_line(tool, self._dragon_ref(tool, body), f"500 {type(e).__name__}"))
            raise
        status = out.get("status") if isinstance(out, dict) and isinstance(out.get("status"), str) else "ok"
        self._dragon_ledger(ledger_line(tool, self._dragon_ref(tool, body), status))
        self._json(200, out)

    @staticmethod
    def _dragon_ref(tool: str, body: dict) -> str:
        """The ledger line's ref or title of a Dragon call: the field that names what it acts on."""
        def text(key: str) -> str:
            value = body.get(key) if isinstance(body, dict) else None
            return value if isinstance(value, str) else ""
        if tool == "answer_card":
            return f"{text('ref')} {text('option')}".strip()
        return text(DRAGON_REF_FIELD.get(tool, "id"))

    def _dragon_turn(self, body: dict) -> tuple[Session, Turn]:
        refused = _Reply(403, {"error": NO_TURN})
        if not self._dragon_principal():   # harden H3: the Dragon host's token only (never the sessions uid's)
            raise refused
        if not self.dragon_lease.check(self.headers.get(LEASE_HEADER)):
            raise _Reply(403, {"error": LEASE_REFUSED})
        dragon = find_dragon(self.session_records)
        sid = body.get("sid")
        if dragon is None or not isinstance(sid, str) or sid != dragon.sid or dragon.host != DRAGON_HOST:
            raise refused
        turn = self.dragon_turns.check(sid, self.headers.get(NONCE_HEADER))
        if turn is None:
            raise refused
        return dragon, turn

    def _dragon_note_line(self, sid: str, text: str) -> None:
        self._session_append(sid, {"kind": "note", "text": text})

    def _dragon_store_tools(self) -> dict:
        from dragonos.orchestrator.tools import Changes, plain_handlers   # it imports the desk server
        # Ledgered by the owner (who asked for it in this turn), named dragon: "filed by dragon", as an answer's
        # "dragon: <option>" (the store's ledger actors stay owner, dragonos, orchestrator, adapter:<name>).
        return plain_handlers(self.store, self._session_lanes(), self.cfg, Changes(), by="owner",
                              source=DRAGON_VIA, id_prefix=DRAGON_ID_PREFIX, name=DRAGON_VIA)

    def _dragon_store_write(self, name: str, args: dict) -> dict:
        from dragonos.orchestrator.tools import _Refuse
        with self.lock:
            try:
                return json.loads(self._dragon_store_tools()[name](args))
            except _Refuse as e:
                raise _Reply(400, {"error": str(e)}) from None

    def _dragon_file_task(self, dragon: Session, turn: Turn, body: dict) -> dict:
        """``{title, project, kind?, body?, options?}``: the orchestrator's ``file_item`` rules (a live item of the
        same title in the project is returned), source ``dragon``, ledgered ``filed by dragon``; kind ``task`` by
        default."""
        args = {k: body[k] for k in ("kind", "title", "project", "body", "options") if body.get(k) is not None}
        args.setdefault("kind", "task")
        args.setdefault("body", "")
        out = self._dragon_store_write("file_item", args)
        return {"id": out.get("id"), "created": out.get("created")}

    def _dragon_note(self, dragon: Session, turn: Turn, body: dict) -> dict:
        """``{id, text}``: a dated ``[dragon <date>]`` note on the item (the orchestrator's ``note`` rules)."""
        out = self._dragon_store_write("note", {"id": body.get("id"), "text": body.get("text")})
        return {"id": out.get("id"), "noted": True}

    def _dragon_start_session(self, dragon: Session, turn: Turn, body: dict) -> dict:
        """``{host, folder, name, mode?, first_message, new_folder?}``: a new session whose first message is an
        owner turn of that session (G8). ``auto`` or ``bypass`` holds only when the open turn's owner text names
        it as a phrase (``mode_named``, S-11); otherwise the session runs in ``ask``. A laptop start needs the
        owner's ``laptop`` and a folder the owner named (``_dragon_laptop_folder``, S-5); 403 with the reason otherwise."""
        first = body.get("first_message")
        if not isinstance(first, str) or not 1 <= len(first.strip()) <= MAX_SEND:
            raise _Reply(400, {"error": f"first_message must be 1-{MAX_SEND} characters"})
        spec = {k: body[k] for k in ("host", "folder", "name", "new_folder") if k in body}
        # G8: the mode the owner named in this turn, else ask; the model never picks auto or bypass itself.
        mode = body.get("mode") or "ask"
        spec["mode"] = "ask" if mode in ("auto", "bypass") and not mode_named(turn.text, mode) else mode
        if spec.get("host") == LAPTOP and isinstance(spec.get("folder"), str):
            spec["folder"] = self._dragon_laptop_folder(turn.text, spec["folder"].strip(),
                                                        spec.get("new_folder") is True)
        rec = self._session_start(spec)
        sent = self._owner_send(rec, first.strip(), DRAGON_VIA, self._session_local(rec.host))
        return {"sid": rec.sid, "state": self._thread_session(rec.sid).state, "mode": rec.mode,
                "queued": sent.get("queued", False)}

    def _dragon_laptop_folder(self, text: str, folder: str, new_folder: bool) -> str:
        """S-5: the folder a Dragon laptop start sends. The owner said ``laptop`` (not negated), and ``folder`` is
        a store project's slug the owner's text names (its laptop path goes; none: 403) or a folder (or a new folder's
        name) written verbatim in the owner's text. 403 with the reason otherwise; the laptop host still bounds every
        folder inside ``sessions.laptop_root``."""
        if not owner_says(text, LAPTOP):
            raise _Reply(403, {"error": SAY_LAPTOP})
        project = None
        if not new_folder:
            try:
                project = self.store.get_project(folder)
            except (KeyError, ValueError):
                project = None
        if project is not None:
            if not owner_says(text, project.slug):   # fix r1: not negated ("..., not my-repo")
                raise _Reply(403, {"error": NAME_THE_FOLDER})
            path = host_dir(project, LAPTOP)
            if path is None:
                raise _Reply(403, {"error": f"project {project.slug} has no laptop folder"})
            return path.as_posix()
        if not folder_named(text, folder):
            raise _Reply(403, {"error": NAME_THE_FOLDER})
        return folder

    def _dragon_open_session_on_item(self, dragon: Session, turn: Turn, body: dict) -> dict:
        """``{id, first_line?}``: Open a session on this (G9): the runner's ``session_open_on_item``,
        ``{"sid" | "item_id", "started"}``; 404 an unknown item, 409 when lanes are off or the start is refused."""
        item_id, first = body.get("id"), body.get("first_line", "")
        if not isinstance(item_id, str) or not item_id.strip() or not isinstance(first, str):
            raise _Reply(400, {"error": "id is required; first_line must be text"})
        if len(first) > MAX_SEND:
            raise _Reply(400, {"error": f"first_line must be at most {MAX_SEND} characters"})
        if self.runner is None:
            raise _Reply(409, {"error": "lanes are not running"})
        item_id = item_id.strip()
        # Hook v3 minors: the owner's text names the item (not negated), and a laptop-hosted one needs "laptop".
        if not owner_says(turn.text, item_id):
            raise _Reply(403, {"error": NAME_THE_ITEM})
        if self._dragon_item_host(item_id) == LAPTOP and not owner_says(turn.text, LAPTOP):
            raise _Reply(403, {"error": SAY_LAPTOP})
        return self._host_call(lambda: self.runner.session_open_on_item(item_id, first.strip()))

    def _dragon_item_host(self, item_id: str) -> str | None:
        """The host an item's session would run on: a live lane's host, else where it would be placed."""
        lane = self.runner.lanes.get(item_id)
        if lane is not None and lane.state != "stopped" and lane.host:
            return lane.host
        placed = self.runner.placement(item_id)
        return placed.role if placed is not None else None

    def _dragon_attach_session(self, dragon: Session, turn: Turn, body: dict) -> dict:
        """``{target}``: Make it a task (G9) on a free session (a sid): the runner's ``session_attach``,
        ``{sid, item_id, state}``; 409 for Dragon itself, a closed session, or no lanes."""
        target = body.get("target")
        if not isinstance(target, str) or not target.strip():
            raise _Reply(400, {"error": "target is required"})
        rec = self._thread_session(target.strip())
        return self._attach(rec, self._session_local(rec.host))

    # -- answer_card -----------------------------------------------------------------------------------------
    def _dragon_cards(self) -> list[tuple[str, str, object]]:
        """The open cards Dragon may answer: ``(ref, kind, thing)``, an item waiting on the owner (never a
        laptop question: the owner's alone) and a session's open card (never Dragon's own)."""
        cards: list[tuple[str, str, object]] = []
        for item in self.store.list_items(state="needs-owner"):
            # never a mail item either (Hubs build Phase 7b): untrusted mail text, and a gmail question is read-only
            if item.source != LAPTOP_SOURCE and not is_mail_source(item.source):
                cards.append((item.id, "item", item))
        for rec in self.session_records.list():
            if rec.pending is not None and not rec.pinned and rec.host != LAPTOP:   # a laptop card is the owner's alone
                cards.append((rec.sid, "session", rec))
        return cards

    @staticmethod
    def _common_words(cards) -> frozenset[str]:
        """H-R10: ``COMMON_WORDS`` plus the open cards' option ids and labels (any case)."""
        words = set(COMMON_WORDS)
        for _ref, kind, thing in cards:
            if kind == "item":
                words.update(w.strip().casefold() for o in thing.options for w in (o.id, o.label)
                             if isinstance(w, str))
            elif thing.pending is not None and thing.pending.kind == "question":
                for q in thing.pending.questions or []:
                    for o in (q.get("options") or []) if isinstance(q, dict) else []:
                        if isinstance(o, dict) and isinstance(o.get("label"), str):
                            words.add(o["label"].strip().casefold())
        return frozenset(words)

    @staticmethod
    def _card_refs(card_ref: str, kind: str, thing, common: frozenset[str]) -> list[str]:
        """The refs a card answers to: its id or sid always, a session's name only when it counts (H-R10)."""
        name = thing.name if kind == "session" else None
        return [card_ref] + ([name.strip()] if name_is_ref(name, common) else [])

    def _dragon_card(self, cards, ref: str, text: str):
        """The open card ``ref`` names (an item id, a sid, or a session name that counts as a ref), when the
        owner's ``text`` names that card by one of its refs; None otherwise."""
        key = ref.strip().casefold()
        common = self._common_words(cards)
        for card_ref, kind, thing in cards:
            refs = self._card_refs(card_ref, kind, thing, common)
            if any(r.casefold() == key for r in refs):
                # fix r1 (S-10): the ref is said, not negated ("allow S-7, not S-8" never names S-8)
                return (kind, thing) if any(owner_says(text, r) for r in refs) else None
        return None

    @staticmethod
    def _option_said(text: str, words, answer: tuple) -> None:
        """S-10 / R-S3: the owner answered the card with the chosen option (its id or a label) in one grammar,
        ``owner_answers``: the option next to one of the card's refs, in a clean clause; 409 ``say the option``.
        ``answer``: (the card's refs, the other open cards' refs, the card's other options, every open card's
        option words)."""
        refs, others, opposites, known = answer
        words = [w for w in words if isinstance(w, str) and w.strip()]
        if not any(owner_answers(text, r, w, refs=refs, others=others, opposites=opposites, words=known)
                   for r in refs for w in words):
            raise _Reply(409, {"error": SAY_THE_OPTION})

    def _answer_context(self, cards, kind: str, thing) -> tuple[list[str], list[str], frozenset[str]]:
        """(the card's refs, the other open cards' refs, the open cards' option words) for ``owner_answers``."""
        common = self._common_words(cards)
        mine = self._card_refs(thing.id if kind == "item" else thing.sid, kind, thing, common)
        others = [r for card_ref, k, t in cards if t is not thing for r in self._card_refs(card_ref, k, t, common)]
        return mine, others, common

    def _dragon_answer_card(self, dragon: Session, turn: Turn, body: dict) -> dict:
        """``{ref, option, text?}``: ``ref`` (an item id, a sid or a session name of 5+ characters that is not a
        common word, H-R10) must name an open card that the open turn's owner text names (whole word, any case),
        else 409 ``name the card`` with the open refs; ``option`` is one of the card's option ids or labels, and
        the owner's text must say it (its id or label, not negated; S-10), else 409 ``say the option``. A
        card-only card is never answered here: ``needs your confirm`` and a ``card`` frame in Dragon's thread
        with the confirm payload and digest."""
        ref, option, text = body.get("ref"), body.get("option"), body.get("text", "")
        if not isinstance(ref, str) or not ref.strip() or not isinstance(option, str) or not option.strip():
            raise _Reply(400, {"error": "ref and option are required"})
        if not isinstance(text, str):
            raise _Reply(400, {"error": "text must be a string"})
        cards = self._dragon_cards()
        found = self._dragon_card(cards, ref, turn.text)
        if found is None:
            raise _Reply(409, {"error": NAME_THE_CARD, "open": [c[0] for c in cards]})
        kind, thing = found
        context = self._answer_context(cards, kind, thing)
        if kind == "item":
            return self._dragon_answer_item(dragon, turn, thing, option.strip(), text, context)
        return self._dragon_answer_session(dragon, turn, thing, option.strip(), text, context)

    def _dragon_confirm_frame(self, dragon: Session, frame: dict) -> dict:
        """The confirm sheet in Dragon's thread (a ``card`` frame with ``confirm: true``, H4: serve's own, a key
        the stream route strips from every host frame) and its transcript line."""
        self.threads.on_frame(dragon.sid, {"type": "card", **frame, "confirm": True})
        self._dragon_note_line(dragon.sid, f"{NEEDS_CONFIRM}: {frame['ref']} · {frame['option']}")
        return {"status": NEEDS_CONFIRM, "ref": frame["ref"], "option": frame["option"]}

    def _dragon_answer_item(self, dragon: Session, turn: Turn, item, option: str, text: str, context) -> dict:
        option_id = next((o.id for o in item.options if o.id == option), None) or next(
            (o.id for o in item.options if o.label.strip().casefold() == option.casefold()), None)
        if option_id is None:
            raise _Reply(400, {"error": "unknown option", "options": [o.id for o in item.options]})
        chosen = next(o for o in item.options if o.id == option_id)
        mine, others, known = context
        opposites = [w for o in item.options if o.id != option_id for w in (o.id, o.label)]
        self._option_said(turn.text, (chosen.id, chosen.label), (mine, others, opposites, known))
        if card_only(item):
            text_to_confirm = confirm_text(item, option_id, now=_dt.datetime.now(_dt.timezone.utc))
            return self._dragon_confirm_frame(dragon, {
                "ref": item.id, "item_id": item.id, "option": option_id, "updated": item.updated,
                "payload": payload_text(item, option_id), "confirm_text": text_to_confirm,
                "digest": payload_digest(text_to_confirm)})
        with self.lock:
            try:
                reply = answer_item(self.store, self.runner, item.id, option_id, text, DRAGON_VIA,
                                    expect_updated=item.updated, hooks=self.answer_hooks)
            except AnswerError as e:
                raise _Reply(e.status, e.body) from None
        return {"ref": item.id, "option": option_id, "state": reply.get("state")}

    @staticmethod
    def _session_option(prompt, option: str) -> tuple[dict | None, str | None]:
        """(answers, decision) of ``option`` on a session card: ``allow``/``deny`` on a permission, a label of
        the one question's options on a question; 400 with the options otherwise."""
        key = option.casefold()
        if prompt.kind == "permission":
            if key in ("allow", "deny"):
                return None, key
            raise _Reply(400, {"error": "unknown option", "options": ["allow", "deny"]})
        if len(prompt.questions) != 1:
            raise _Reply(409, {"error": "a card with several questions is answered on the phone"})
        question = prompt.questions[0] if isinstance(prompt.questions[0], dict) else {}
        labels = [o.get("label") for o in question.get("options") or []
                  if isinstance(o, dict) and isinstance(o.get("label"), str)]
        label = next((lb for lb in labels if lb.strip().casefold() == key), None)
        if label is None:
            raise _Reply(400, {"error": "unknown option", "options": labels})
        return {str(question.get("question", "")): label}, None

    def _dragon_answer_session(self, dragon: Session, turn: Turn, rec: Session, option: str, text: str,
                               context) -> dict:
        prompt = rec.pending
        answers, decision = self._session_option(prompt, option)
        said = [decision] if decision else list((answers or {}).values())
        mine, others, known = context
        if decision:
            opposites = [d for d in ("allow", "deny") if d != decision]
        else:
            question = prompt.questions[0] if isinstance(prompt.questions[0], dict) else {}
            opposites = [o.get("label") for o in question.get("options") or []
                         if isinstance(o, dict) and isinstance(o.get("label"), str) and o.get("label") not in said]
        self._option_said(turn.text, said, (mine, others, opposites, known))
        chosen = option_key(answers, decision)
        surface = self._surface()
        if session_card_only(prompt, surface):
            text_to_confirm = session_confirm_text(prompt, chosen, surface)
            return self._dragon_confirm_frame(dragon, {
                "ref": rec.sid, "sid": rec.sid, "option": chosen, "prompt": card_json(prompt, surface),
                "payload": session_payload(prompt, chosen), "confirm_text": text_to_confirm,
                "digest": payload_digest(text_to_confirm)})
        out = self._session_answer(rec, prompt, answers, decision, text, self._session_local(rec.host),
                                   lambda sid: self._dragon_note_line(sid, f"{DRAGON_VIA}: {chosen}"))
        return {"ref": rec.sid, "option": chosen, "state": out.get("state")}
