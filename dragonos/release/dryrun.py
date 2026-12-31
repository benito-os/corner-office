"""What ``dragonos release card ... --dry-run`` prints (design section 2, Dry run): the question, why and options,
the body, the three payloads, the ``confirm_text`` and digest for Publish, the confirmation JSON that would be
written (times shown as ``<at confirm>``) and the refusals. Pure: it opens no store and writes nothing."""
from __future__ import annotations

import datetime as _dt
import json

from dragonos import cards as _cards
from dragonos.release import confirm as _confirm
from dragonos.release.build import CardDraft, to_item
from dragonos.release.model import PUBLISH

AT_CONFIRM = "<at confirm>"
EPOCH = _dt.datetime(2000, 1, 1, tzinfo=_dt.timezone.utc)   # confirm_text leaves the clock out; any time will do


def report(draft: CardDraft, *, owner: str, version: str, writes_file: bool) -> dict:
    item = to_item(draft)
    text = _cards.confirm_text(item, PUBLISH, now=EPOCH)
    digest = _cards.payload_digest(text)
    confirmation = None
    if writes_file:
        confirmation = _confirm.confirmation(draft.block, card_id=draft.id, digest=digest, confirmed_at=EPOCH,
                                             owner=owner, version=version)
        confirmation["confirmed_at"] = confirmation["expires_at"] = AT_CONFIRM
    return {
        "item_id": draft.id, "question": draft.question, "why": draft.why,
        "options": [{"id": o.id, "label": o.label, "recommended": o.recommended} for o in draft.options],
        "body": draft.body,
        "payloads": {oid: _cards.payload_text(item, oid) for oid in draft.payloads},
        "publish": {"confirm_text": text, "digest": digest},
        "confirmation": confirmation,
        "refusals": list(draft.refusals),
        "notes": list(draft.notes),
        "content_sha": draft.block["content_sha"],
        "block": draft.block,
    }


def render(rep: dict) -> str:
    """The plain-text form of ``report``."""
    out = [f"DRY RUN (nothing written): {rep['item_id']}", "", f"QUESTION  {rep['question']}",
           f"WHY       {rep['why']}", "OPTIONS"]
    out += [f"  {o['id']}: {o['label']}{' (recommended)' if o['recommended'] else ''}" for o in rep["options"]]
    out += ["", "BODY", rep["body"], "", "PAYLOADS"]
    out += [f"  {text}" for text in rep["payloads"].values()]
    out += ["", "CONFIRM TEXT (Publish)", rep["publish"]["confirm_text"], f"DIGEST {rep['publish']['digest']}", ""]
    if rep["confirmation"] is None:
        out.append("CONFIRMATION FILE: none (no scripted publish path for this app)")
    else:
        out += ["CONFIRMATION FILE (would be written at confirm)", json.dumps(rep["confirmation"], indent=2)]
    out += ["", "REFUSALS" if rep["refusals"] else "REFUSALS: none"]
    out += [f"  - {r}" for r in rep["refusals"]]
    if rep["notes"]:
        out += ["", "NOTES"] + [f"  - {n}" for n in rep["notes"]]
    return "\n".join(out)
