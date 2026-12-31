"""Release cards.

``collect`` reads facts (git plumbing on a local clone, or GitHub GETs), ``build`` turns them into a card draft
(pure), ``file`` writes the store; ``confirm`` writes the Phase 1 confirmation file on a confirmed Publish and
``watch`` closes the card when the app reports the new version. No model runs anywhere here. Off by default
(config ``releases.enabled``); the dry run (``dragonos release card ... --dry-run``) works with it off and writes
nothing.
"""
