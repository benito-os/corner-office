# Desk style notes

How the desk page looks and reads. Use these notes when you build the desk as a Claude artifact (recommended on
Claude), or when you change the optional self-hosted desk. They describe a page that is in daily use: one reading
column, a short brief at the top, answer buttons on every item and one tray that sends them.

The self-hosted desk that `dragonos serve` renders today has its own look ("Hearth", tokens in
`dragonos/desk/web/tokens.css`). These notes are the target for the desk page; the self-hosted desk does not follow
all of them yet.

## Principles

- **Plain sentences.** Every title, summary and button label is written for a stranger: no ids, tags, hashes or
  repo slang in the text. Ids go in a small chip.
- **One question per item.** Each item asks one thing and offers its real choices, two to four buttons.
- **Nothing happens on a tap.** A tap only marks a choice. One "Send answers" button in a fixed tray sends them all.
- **Say what each answer does.** Under each button label, a short line: "done when you send", "I ask once in chat
  first" or "only noted".
- **Show the recommendation.** On a decision, one option is marked as suggested, with one sentence of why.
- **Show where it came from.** Each item links to its source: the queue line, pull request, document or mail
  group.

## Layout

- One reading column, at most 44 rem wide, centred. Side gutter 16 px on a phone (or the safe-area inset, if larger).
  No sideways scroll at any width from 320 px up.
- A sticky header: the page name on the left, "Morning brief" or "Evening brief" with the time on the right, in mono.
- Below it a lede: one or two sentences on the shape of the day, then a row of count chips ("12 waiting on you",
  "3 for today", "systems fine").
- Sections in this order: Needs you today (at most five full cards); Everything waiting on you (folded groups of
  compact cards); then reading sections (mail, work sessions, dates, system status); a free note box last.
- A fixed answer tray at the bottom with a one-line count ("3 answers ready. Nothing happens until you send."), a
  secondary "Copy answers" button and the primary "Send answers" button. Leave 9 rem of bottom padding so the tray
  never covers the last item.
- Respect the phone's safe areas: the header and tray pad by `env(safe-area-inset-*)`.

## Type

| Role | Face | Size | Weight |
| --- | --- | --- | --- |
| Body | Atkinson Hyperlegible, then the system sans | 1.0625 rem, line height 1.55 | 400 |
| Lede | Body face | 1.2 rem, line height 1.45 | 400 |
| Section heading | A display sans (Bricolage Grotesque in the page in use) | 1.45 rem | 700 |
| Card title | Display face | 1.08 rem | 700 |
| Labels, chips, times | IBM Plex Mono, then the system mono | 0.72 to 0.8 rem; labels upper case with 0.08 em tracking | 400 |

Headings use `text-wrap: balance`. Numbers in counts and charts use tabular figures.

In an artifact, load the faces from Google Fonts or fall back to system faces. The self-hosted desk serves its own
font files and makes no third-party request.

## Colour tokens

Define colours once as custom properties on `:root`, use only the tokens in the rest of the CSS, and redefine
them for dark. Dark follows the system setting unless the page is forced light, and `[data-theme="dark"]` forces
it.

| Token | Light | Dark | Used for |
| --- | --- | --- | --- |
| `--bg` | `#eef1f0` | `#101614` | page background |
| `--surface` | `#ffffff` | `#18201e` | cards, panels, tray |
| `--sunk` | `#e4e9e7` | `#0c1110` | chips, tracks |
| `--line` | `#cfd8d5` | `#2b3835` | borders, dividers |
| `--fg` | `#15201d` | `#e3ebe8` | text |
| `--muted` | `#556661` | `#9aaba6` | secondary text |
| `--accent` | `#0d6657` | `#56c7b1` | links, chosen button, primary button |
| `--accent-fg` | `#ffffff` | `#06201b` | text on accent |
| `--accent-soft` | `#d6ebe6` | `#17352f` | "sent" status |
| `--ok` / `--ok-soft` | `#1d7a46` / `#d7efdf` | `#63cf8e` / `#15331f` | done, healthy |
| `--warn` / `--warn-soft` | `#96620a` / `#f6e8c8` | `#e3b354` / `#3a2e12` | needs a confirmation, banners |
| `--bad` / `--bad-soft` | `#b3261e` / `#f7d9d6` | `#f08a82` / `#401b18` | refused, failed, down |

Starter block:

```css
:root {
  --bg: #eef1f0; --surface: #ffffff; --sunk: #e4e9e7; --line: #cfd8d5;
  --fg: #15201d; --muted: #556661; --accent: #0d6657; --accent-fg: #ffffff; --accent-soft: #d6ebe6;
  --ok: #1d7a46; --ok-soft: #d7efdf; --warn: #96620a; --warn-soft: #f6e8c8; --bad: #b3261e; --bad-soft: #f7d9d6;
}
@media (prefers-color-scheme: dark) { :root:not([data-theme="light"]) {
  --bg: #101614; --surface: #18201e; --sunk: #0c1110; --line: #2b3835;
  --fg: #e3ebe8; --muted: #9aaba6; --accent: #56c7b1; --accent-fg: #06201b; --accent-soft: #17352f;
  --ok: #63cf8e; --ok-soft: #15331f; --warn: #e3b354; --warn-soft: #3a2e12; --bad: #f08a82; --bad-soft: #401b18;
  color-scheme: dark; } }
:root[data-theme="dark"] { /* the same dark values again */ }
body { background: var(--bg); color: var(--fg); }
```

Keep the two dark blocks identical. Check body text and muted text against `--bg` and `--surface` for at least
4.5:1 contrast after any change.

## Card anatomy

A card is a `--surface` box with a 1 px `--line` border, 0.6 rem radius and 1 rem padding (compact cards: 0.8 rem
by 1 rem). Top to bottom:

1. **Title** (card title type).
2. **What:** one sentence.
3. **Recommendation** (decisions): "Suggested: <option>. <one sentence why>."
4. **Pictures** (optional, up to four): screenshots, diagrams, before and after, or one per option. Two side by side
   on a wide screen, one at a time with a swipe on a phone. Each has alt text and a short caption; a tap opens it
   full screen and Esc or Back closes it. Show pictures on light "paper" in both themes so screenshots and drawings
   read the same.
5. **Background:** two or three sentences, shown in full on Today cards and folded behind "Background" on compact
   cards.
6. **To do:** one bold sentence: what the reader should do.
7. **Meta row:** the id chip, "since <date>" chip, a "probably settled" warn chip when the item looks stale, what
   happens if ignored (muted), and a "Open source" link.
8. **History line** (when the page has history): "First seen Dec 2 · in 9 briefs · you chose Later twice".
9. **Options:** buttons at least 2.75 rem high with a 1.5 px `--line` border. The chosen one fills with `--accent`.
   The effect line sits under the label in small mono. The suggested option is marked in its label.
10. **Add a note:** a text button that opens a textarea for that item.
11. **Status** after sending, on a soft background: Sent (accent-soft), Done (ok-soft), Needs one confirmation or
    Working (warn-soft), Not applied or Failed (bad-soft), with the session's one-sentence result.

Once a status other than Sent comes back, the item's buttons are locked.

## Groups, panels and small charts

- Groups are `<details>` with a heading, a count chip and a + or − marker. Open by default when short (six items or
  fewer).
- A "Yes to all N" bulk button may head a group of confirmations; it still only marks choices.
- Reading sections use panels: the same box as a card, with rows divided by `--line`.
- Bars and meters are 0.5 rem tall on `--sunk` tracks, filled with `--accent`; a meter over its budget fills with
  `--warn`. A seven-day column chart labels each day and its value; no chart needs a legend.

## Motion and access

- Only colour and border transitions, about 120 ms, and only when the reader has not asked for reduced motion.
- A visible focus ring on every control: 2 px `--accent`, offset 2 px.
- Every control is a real `<button>`, link or textarea; chosen buttons carry `aria-pressed`.
- Tap targets at least 44 px.
- All text from data is inserted as text, never as HTML. Links must start with `https://`.

## When the page cannot save

If the page cannot reach its answer store (not signed in, a preview, an offline phone), it says so in a banner and
shows "Copy answers", which copies the chosen answers as plain lines to paste into a chat.
