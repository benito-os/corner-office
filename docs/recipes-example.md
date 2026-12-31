# Recipes for the TV new task

A recipe is a named brief you say often. Keep one file per recipe in `<store>/recipes/<slug>.md`; the store
ships none. On the TV, "new task <say> [detail]" opens the draft with the recipe's brief already filled in, its
project, its needs and its done-when list. The draft still waits for the confirmation phrase plus "start" (or
Start on the desk); a recipe never starts a lane on its own.

## Example: `<store>/recipes/pr-review.md`

```markdown
---
name: PR review
say: [pr review, review prs]          # spoken triggers after "new task"
project: my-app                       # optional; else the project named in the detail
needs: [browser]                      # optional; words from capability_words
done_when: [every open PR has a card] # optional; becomes the rubric
---
Review the open PRs on {project}. {detail}
```

Saying "new task pr review, start with the oldest" makes a draft for `my-app` whose brief reads "Review the
open PRs on my-app. start with the oldest", with `needs: [browser]` and one done-when criterion. The card's
why line ends in `recipe: PR review`.

## Rules

- `name` and `say` are required; the body (below the front matter) is the brief.
- The body has two slots only: `{project}` (the project's slug, or "the project" when there is none) and
  `{detail}` (whatever you said after the `say` words). The filled brief is one paragraph of at most 1500
  characters.
- Matching is exact on words, ignoring case and punctuation; the longest `say` wins. "pr reviews" does not
  match `pr review`: there is no fuzzy matching. Words that name no recipe give today's free brief.
- Project: the recipe's `project` when it is in the store, else the one project the detail names, else the
  draft asks which project.
- `needs` keeps only words in the config's `capability_words`; `done_when` holds at most 6 criteria.
- The store's sweep reads `items/` only: recipe files are never imported, projected or rewritten.

## Commands

- `dragonos recipes list`: slug, name, say words, project, needs and rubric size per recipe; a bad file is
  named on stderr and skipped.
- `dragonos recipes check`: front matter valid, no slot outside `{project}` and `{detail}`, each `say` used by
  one recipe only, every needs word known. Exits 1 on a problem.
