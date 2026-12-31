"""Rollback text per platform (design section 2, Rollback). A fixed template, unless the app's config gives its own
words (``releases.apps.<app>.rollback``). The heading says "template, not exercised" until the app's config carries
``rollback_verified: <date>``. Every template is proposed wording; none has been run (design O1, O2). Pure."""
from __future__ import annotations

TEMPLATES = {
    "box": ("Stop dragonos; check out your deploy repository at the commit titled \"lock: dragonos {prev}\" as a second worktree; "
            "dragonos-setup.sh --repo <that worktree> --phase base --tag {prev} --stage /root/dragonos-stage; "
            "start dragonos."),
    "hosted": ("On the app host, open its deployments and redeploy the deployment before this one. The database is "
               "not rolled back. (Unverified; the owner's own steps go in releases.apps.<app>.rollback.)"),
    "packaged": "Publish the previous package again under a higher version number. (Unverified.)",
    "site": "Revert the release commits by PR, then publish again.",
}
DB_NOTE = "The store format changed; restore the backup taken before the deploy."


def heading(verified: str) -> str:
    return f"ROLLBACK (exercised {verified})" if verified else "ROLLBACK (template, not exercised)"


def text(platform: str, *, previous_tag: str, own: str = "", database_changed: bool = False) -> str:
    """The rollback text the card shows (and the block binds)."""
    if own:
        return own
    out = TEMPLATES.get(platform, "No rollback template for this platform.").format(prev=previous_tag)
    if platform == "box" and database_changed:
        out += " " + DB_NOTE
    return out
