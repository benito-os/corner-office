"""Plan 5c polish: recap punctuation and the card-only line."""
from __future__ import annotations

from dragonos.voice import say


def test_recap_keeps_a_question_mark_without_adding_a_period():
    assert say.recap_line(4, "Allow Bash in x?") == "4 waiting. First: Allow Bash in x?"
    assert say.recap_line(1, "Allow Bash in x?") == "One waiting: Allow Bash in x?"
    assert say.recap_line(2, "Ship it!") == "2 waiting. First: Ship it!"


def test_recap_adds_the_period_when_the_title_has_none():
    assert say.recap_line(4, "Rename the digest") == "4 waiting. First: Rename the digest."
    assert say.recap_line(1, "Rename the digest") == "One waiting: Rename the digest."


def test_a_draft_is_tagged_tv_on_the_list():
    """The card's meta.source_label for a draft is "TV"; the TV list tag says the same, not CHAT."""
    from dragonos.voice.protocol import Artifact, Option, Question

    draft = Question(id="TV-1", source="conversation", title="Draft a task", body="b",
                     options=[Option("start", "Start")], artifact=Artifact("none"), item_class="code",
                     voice_approvable=True)
    assert say.source_label(draft) == "TV"
    assert say.SOURCE_LABEL["conversation"] == "TV"
    # tv.js keeps a fallback copy of the map for servers that send no label: the two agree
    import re
    from pathlib import Path

    tv_js = (Path(__file__).parents[2] / "dragonos" / "desk" / "web" / "tv.js").read_text(encoding="utf-8")
    m = re.search(r"const SOURCE_LABEL = \{([^}]*)\}", tv_js)
    assert m and dict(re.findall(r'(\w+): "([^"]*)"', m.group(1))) == say.SOURCE_LABEL


def test_recap_never_doubles_a_period():
    assert say.recap_line(1, "Rename the digest.") == "One waiting: Rename the digest."
