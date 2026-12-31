# Corner Office

Corner Office is one person's setup for running several projects with Claude Code: an always-on assistant, one
standing session per project, and a page of decisions twice a day.
[docs/assistant-setup.md](docs/assistant-setup.md) describes how it fits together, with diagrams.

This repository holds the software part of that setup, called "the desk" below. The project was first named DragonOS,
and the code still uses that name: the Python package, the `dragonos` command, the config folder (`~/.dragonos`), the
`DRAGONOS_*` environment variables, the service names and some of the text it prints.

The desk holds items, each with a state. It runs on a box on your tailnet (or on one laptop): a file store, a decision-queue adapter, a web desk on port 8780 and lanes (one Claude Code session per item). Every page and every `/api` route needs a device token. Claude Code drives it under your own subscription, so there is no separate service or API key to run.

Corner Office is open source under the Apache License 2.0 (see [License](#license)).

## Start here

### Which desk to use

**On Claude, make the desk a Claude artifact (recommended).** An artifact is a private page that Claude publishes
for you on claude.ai. It opens in a browser and in the Claude app on your phone, so there is nothing to host, no
port and no device token. Where your account offers it, the page can also keep a small database, which is what
answer buttons need: the page saves your choices there and a Claude session reads them, checks each item is still
current, applies it, and writes the result back to the page. The
separate surfaces below came first.

What this software gives you for it today, and what it does not:

- It gives you the data: the store, the decision-queue import, the GitHub adapter, and a written brief
  (`dragonos brief` writes `briefs/<YYYY-MM-DD>.md` in the store).
- It gives you the look: [docs/desk-style.md](docs/desk-style.md) has the layout, type, colour tokens for light and
  dark, and the card anatomy.
- It does not yet build or publish the artifact page, or read answers back from it. You ask a Claude session to do
  that: give it your brief and the style notes, ask for a private artifact page with one answer button per choice
  and a "Copy answers" fallback, and have it republish to the same page on a schedule (for example morning and
  evening). Answers that send mail, publish, pay or delete should always come back to you in chat for a second
  yes.

**Not on Claude, or you want the desk on your own machine: the self-hosted desk (optional).** `dragonos serve`
serves a web desk (desk, phone and TV views) on your own machine. Everything from [Surfaces](#surfaces) on
describes it. It needs a device token per screen and, for a phone, HTTPS in front of it.

### Requirements

- Python 3.11 or newer, and git.
- A Claude subscription and Claude Code logged in, for lanes and the orchestrator. The import, the store, the brief
  and the self-hosted desk run without it.
- For a box or a phone: a private network such as a tailnet (see `deploy/README.md`). A local try-out needs none.

### Install from the clone

The package is not published to a package index. Install it from a clone into a virtual environment:

```
git clone <this repository's URL>
python3 -m venv .venv
.venv/bin/pip install -e "./<clone folder>"            # add [push] for phone notifications, [voice] for the TV's voice
```

On Windows the tools are under `.venv\Scripts\` instead of `.venv/bin/`.

### First run (a local try-out)

```
dragonos init --root ~/code --store ~/scratch-dragonos-store
dragonos import
dragonos status
dragonos device add mydesk --kind desk
```

- `dragonos init` writes `~/.dragonos/config.yml` (or the file named by the `DRAGONOS_CONFIG` environment variable)
  and finds projects under each root, up to three levels down: a folder that is a git repository or has a status
  file such as `docs/status.md` or `STATUS.md`. `dragonos import` then reads each project's `decision-queue.md` (at
  its top or in `ops/`).
- `dragonos device add` prints the desk's address with its token once; keep it.
- **Before the first `dragonos serve`:** the config `init` writes has `orchestrator: true`, so `serve` starts a
  Claude Code session that runs every `tick_minutes` (20) on your subscription. For a try-out, set
  `orchestrator: false` in `config.yml` first. `host` defaults to `127.0.0.1`, so the desk is only on your machine.

### The decision-queue file

Each project's `decision-queue.md` has an `## Open` and a `## Resolved` heading. One item is one line under
`## Open`, in this shape:

```
DEMO-1 · Pick a name for the demo · proposed: alpha · by: 2026-12-20 · if silent: hold · context: none
```

The line starts with the id (a prefix in capitals, a dash and a number). A line that starts with `- ` (a Markdown
list item) is skipped without a warning, so check the `new:` count that `dragonos import` prints. When you answer,
the desk moves the line to `## Resolved` (see [Answers and the queue file](#answers-and-the-queue-file)).

### How this README is laid out

The sections after the command list are reference. [Store](#store), [Answers and the queue file](#answers-and-the-queue-file)
and [Adapters](#adapters) apply to everyone. [Surfaces](#surfaces) and the sections after it describe the
self-hosted desk, lanes and the orchestrator. Sections marked "off by default" are optional features written for a
server that runs several standing sessions. Some of them need users, folders or systemd units that you set up yourself,
because the scripts for that are not in this repository. You do not need them for a desk.

The command line has these commands:

- `dragonos init --root <dir> [--root <dir> ...] [--store <dir>]` writes the config, creates the store and finds projects.
- `dragonos scan` finds projects added under the roots since the last run.
- `dragonos import` reads each project's `decision-queue.md` (at the project root or in `ops/`) into the store and projects answers back, then runs your adapters (see Adapters).
- `dragonos status` prints item counts, store errors and the ledger tail.
- `dragonos serve [--port <n>]` starts the desk on the one address in config `host` (a tailnet address on the box, `127.0.0.1` for a local desk), together with the lane runner and the orchestrator. It exits with code 2 when the port is already in use (another `dragonos serve`, for example).
- `dragonos lanes` lists lane records and the lane budget.
- `dragonos tick` runs one orchestrator tick in the foreground, without the desk.
- `dragonos brief [--date YYYY-MM-DD] [--note <text>]` writes the brief from the store, without a session.
- `dragonos migrate --check` compares the markdown files with the database (see Store).
- `dragonos device add <name> --kind tv|phone|desk|laptop|bridge`, `device revoke <name>`, `device list` manage device tokens (see Surfaces).
- `dragonos push keys|list|test <device>` makes the Web Push key pair, lists the phone subscriptions and sends a test notification (see Phone app and notifications).
- `dragonos lane-host [--save-token]` runs this laptop's lanes for the box (see Lane host).
- `dragonos passcode set|clear|status` keeps the TV's spoken passcode in `passcode.json` beside `config.yml`. The TV's laptop prompts use it.

## Store

The store is a directory (`~/.dragonos/store` by default). `store.db`, a SQLite database in WAL mode, is authoritative. `items/<id>.md`, `ledger.md` and `counters.yml` are projections: the desk rewrites them after every commit, and they are byte for byte what the earlier file-only store wrote. A store made by that version needs no step from you. The first command that opens it builds `store.db` from the files and prints `store: built store.db from N items, M ledger lines`. `dragonos status` also prints `fts5: yes` or `no` for full-text search support in your SQLite.

The markdown stays yours. You can still edit an item file by hand. A sweep imports the edit with the ledger line `by: owner · edited in file`. It runs on every command when the store opens, and in `dragonos serve` every `sweep_seconds` (default 5). A new file with a valid id is inserted (`created in file`), and a deleted file is written back (`file restored`). If the row and the file both changed since the last projection, the row wins and your version is kept as `items/<id>.md.conflict-<stamp>`. The same happens when a new item takes the id of a file you wrote by hand. Merge the copy by hand and remove it; until you do, `dragonos status` lists it under errors. The desk never deletes `.conflict-*` files and only reads them to avoid making a second identical copy. A file that was only touched (same bytes, new mtime, e.g. by antivirus, sync or a git checkout) is not an edit: each row keeps `file_sha`, the sha256 of the bytes it last wrote, tied to the recorded mtime and size.

One exception: laptop questions (`source: laptop`, filed by the laptop bridge) live only in `store.db`. They are row-only: they get no `items/<id>.md` and never reach a queue file, and a stray or edited `items/<id>.md` for one is ignored (never imported, never an edit). So the markdown files are not an edit channel for laptop questions. A process running as you that writes `store.db` directly is outside this guarantee. Their ledger lines still land in `ledger.md`.

`dragonos migrate --check` confirms every projection matches the database. It exits 0 and prints `store: projections match N items, M ledger lines`, or exits 1 and names each difference. It does not sweep, so a pending hand edit shows as a difference: run `dragonos status` first to import it. For a strict check, run it with `dragonos serve` stopped: opening the store catches up lagging projections, and a running serve can append to `ledger.md` while the check reads it.

`dragonos serve` and the orchestrator tick write one backup a day, `backups/store-<YYYY-MM-DD>.db`, made with `VACUUM INTO`. The newest `backup_keep` (default 7) are kept. The desk's `/api/status` reports `store_engine: "sqlite"` and `last_backup`.

The store gets a `.gitignore` on `init` or first open, if it has none. It lists `store.db`, `store.db-wal`, `store.db-shm`, `backups/`, `lanes/` and `projection.lock`, so a git repo around the store tracks the markdown and nothing else.

To go back, stop `dragonos serve` and delete `store.db`, `store.db-wal` and `store.db-shm`. The markdown files are then the store again for the previous version. Take a copy of the store directory before upgrading.

## Answers and the queue file

When you answer an item, the desk moves its line in `decision-queue.md` from `## Open` to `## Resolved`. That edit lands in the local working tree only, on whatever branch is checked out there. The desk does not commit or push it. You commit and push it on the branch the routines read. The desk and `dragonos import` name the branch. On the box, a sync cycle commits and pushes those edits (see Running on a box).

TV: the TV answers through the same path as the desk, with `via: tv` (see Surfaces). The ledger shows `tv: <option>` where a desk answer shows `desk: <option>`. `POST /api/items/<id>/answer` also takes `via` in its body: without it an answer counts as `desk`; any value other than `desk` or `tv` gets a 400 (`via must be desk or tv`). The stored answer is the same either way: the option and the note.

## Adapters

An adapter files items from somewhere else into the store, and can write your answer back there. Beyond the decision queue, the package ships one, `dragonos.adapters.github` (below), off until you name it. You name yours in `config.yml`; each is a Python module the desk imports:

```yaml
adapters:
  - my_adapter                      # a module already importable
  - module: my_pkg.other_adapter
    path: /path/to/folder           # put on sys.path (once) before the import
    options:                        # handed to the module as is
      source_dir: /path/to/data
```

An entry is a module name or a mapping with `module` (required, a dotted name), `path` and `options`. A bad entry stops the config from loading, with a message that names `adapters[<i>]`. `dragonos import` saves the config and keeps the list.

The module provides:

- `SOURCE: str`: the `source` of the items it files. It matches `[a-z][a-z0-9-]{0,31}` and is none of `decision-queue`, `laptop`, `tv`, `orchestrator`, `lane`. Two adapters cannot share one.
- `fetch(options) -> object | None` (optional): the network part of an import. `dragonos serve`'s import timer runs every adapter's `fetch` together, each on its own thread, before it takes the desk lock, and waits at most `fetch_timeout` seconds (config, default 60). `dragonos import` calls it inline, just before `import_items`. If it raises or is still running at the timeout, that is the adapter's import error (`fetch timed out after <n> s` for a timeout) and `import_items` is skipped for that pass.
- `import_items(store, options, *, by) -> ImportCounts | dict`: creates, updates and closes its items in `store` (a `dragonos.store.store.Store`). `options` is the entry's `options`; `by` is `adapter:<SOURCE>`, the ledger actor for its own transitions. With a `fetch`, declare `import_items(store, options, *, by, fetched)` (or take `**kwargs`) to receive its result as `fetched`; an `import_items` without that keyword is called as before. It returns `dragonos.adapters.plugin.ImportCounts(new=, updated=, closed=)` or a dict with those keys.
- `on_answer(store, item, options) -> None` (optional): called after your answer to one of its items is committed (`item.state` is `done`, `item.answer` holds the option and the note), from the desk and from the TV. It runs inside the answer, under the desk lock, so it must be quick and must never call back into the desk (no HTTP to the desk, no `answer_item`). If it raises, the answer stays saved: the item's ledger gets `adapter <SOURCE>: answer not written back: <error>`, and the answer's reply carries `adapter: "failed: <error>"` (`"written"` when it worked). Laptop questions and TV drafts never call it.
- `follow_up(store, item, options) -> None` (optional): the slow part of acting on your answer, such as a network call. It runs after the answer commits, outside the desk lock, on a worker thread per adapter, in order. If it raises, `dragonos` ledgers `adapter <SOURCE>: follow-up failed: <error>` on the item.

An item may set `extra.tv_label` (upper case, digits and spaces, at most 16 characters, e.g. `"NOTES"`) to name its card on the TV; otherwise the card shows the item's kind.

### GitHub pull requests (`dragonos.adapters.github`)

Files each open PR of the repos you name as a `task` item (class `pr`, TV label `GITHUB`) whose answer merges or closes it:

```yaml
adapters:
  - module: dragonos.adapters.github
    options:
      repos: [acme/widgets]               # required, owner/name
      token_file: /path/to/pr-token       # required; a fine-grained PAT, see below
      # api: https://api.github.com     # https only (http just for localhost / 127.0.0.1)
      # project_map: {acme/widgets: widgets}
      # item_prefix: GH                   # [A-Z][A-Z0-9]{0,7}
      # merge_method: merge               # merge | squash | rebase
```

- The token is a fine-grained personal access token limited to the repos in `repos`, with Pull requests: read and write, Contents: read and write, Checks: read, Commit statuses: read and Metadata: read. Keep it in its own file (mode 600); do not reuse a clone or push credential.
- The item id is `<prefix>-<name>-<number>@<head sha7>`, so a new push files a new item and drops the old one (`github: superseded by <sha7>`). The title is `Merge #<n>? <title> (<author>)`; the body opens with `checks <state> · <files> files · by <author>`, then the PR's url and labels. When the token may not read the commit status or the check runs (GitHub answers 403 or 404, as for a fine-grained token, which has no "Checks" permission), the PR is still read and its checks are `unknown`: the body opens with `CI status unknown — check GitHub`, and the adapter logs it once per repo per run at INFO (v0.14.2).
- An item waits for you (`needs-owner`) when the PR is not a draft, GitHub says it is mergeable, and its checks passed or it has none; otherwise (checks failing, pending or `unknown`) it stays `open` and moves when that changes. A PR whose `mergeable` GitHub is still computing stays `open`.
- A PR closed on GitHub closes its item: `done` with `github: merged outside DragonOS` when it merged at the same head, else `dropped` with `github: closed`. Items in `in-progress`, `blocked`, `done` and `dropped` are never touched.
- Your answer marks the card `merge requested, waiting on GitHub` (or `close requested`); a worker then merges with the head you saw (`sha`), so a PR pushed since cannot merge, or closes it. Success ledgers `github: merged <sha>` / `github: closed`. A failure (409, 405, network) ledgers `github: <op> failed: <status> <message>` and puts the item back to `needs-owner` with that line as the card's why; your earlier answer stays in its history.
- The token is read when needed, never logged or stored, and never sent on a redirect. Without the token file an import logs `github: token file <path> missing; skipped` and changes nothing, and an answer goes back to you as `merge failed: token file missing`; an answer for a repo no longer in `repos` is refused (`github: merge refused: ...`) and left done; a repo that fails to read leaves its items as they are. Only the first 100 open PRs per repo are read.

`dragonos import` runs the adapters in order after the decision queues and prints `adapter <module>: new <n> updated <u> closed <c>` for each, or `error: adapter <module>: <error>` on stderr. A failing adapter never stops the next; any adapter error makes the exit code 1. The `files:` summary line counts the queues only. `dragonos serve` loads the adapters for their answer hooks and prints `adapters: <module>, ...`; one that does not load is `warning: adapter <module> not loaded: <error>`, and the desk serves on.

## Images on cards

Since 0.16.0 any item can carry up to four images (`extra.images`). The phone and the desk show them above the question (two side by side, each with its label and caption, a tap opens it full screen: pinch, double-tap or the wheel zooms; ×, Esc or the system Back closes it, and on the phone Back from the zoom returns to the card). The TV shows them large in the dragon's place. Push notifications never carry them; list rows show none.

- `dragonos attach <item-id> <file> [--alt TEXT] [--caption TEXT] [--role ROLE]` puts one on an item: on the box straight into the store, on the laptop through the desk (`POST /api/items/<id>/images`, desk, laptop and host tokens; body `{data: base64, alt, caption, role}`). One ledger line per change (`image attached|replaced: <role> <sha12> <type> <w>x<h>`); attaching the same file again is no change.
- Roles: `draft`, `source`, `before`, `after`, `option-<letter>` (shown as `A`, `B`...) or none. One image per role: a new draft replaces the old one. The card orders drafts, sources, before/after, options, then the rest.
- Files: PNG, JPEG, WebP or SVG; 2 MB a raster, 512 KB an SVG, 16384 px a side. Stored once by content hash in `<store>/images/<sha256>.<ext>`. An SVG is sanitized first (an allowlist of drawing elements; no script, style, foreignObject, image, links, animation, event handlers, outside references or DOCTYPE) and the sanitized bytes are what is stored and served.
- `GET /api/images/<sha256>.<ext>` (tv, phone and desk sessions) serves a stored file by that exact name only, with `Content-Security-Policy: default-src 'none'; style-src 'unsafe-inline'; sandbox`, `nosniff`, an ETag and a year's private cache; a file whose bytes no longer match its name is not served.
- Images sit on a light paper tile in every theme.
- Backups: `images/` is part of the store's git (committed and pushed with the rest) and of `dragonos export`. The daily `backups/store-<date>.db` holds the image metadata only. Unreferenced files are never deleted.

## Surfaces

`dragonos serve` serves one page on the desk port (8780) and picks its view with `?mode=`:

- `?mode=desk` (the default on a laptop): the desk bands.
- `?mode=phone` (the default on a small touch screen): the same bands, laid out for a phone.
- `?mode=tv`: the TV view: one card at a time, the queue strip and spoken lines, driven by the remote and by voice.

Hearth is the look of all three: a night TV and phone, a day desk, and a drawn dragon. The type is Atkinson Hyperlegible, served from the desk itself (`dragonos/desk/web/`), so no page asks a font service for anything. A card-only item says so on its card (`card_only`) as well as on the confirm sheet.

The page talks to the desk over JSON POST and one server-sent event stream. `POST /api/hello {token?, device, mode}` returns an HttpOnly session cookie, `GET /api/events` streams that session's frames, and a reconnect sends `Last-Event-ID` to replay what it missed (the last 100 frames; spoken lines older than 10 s are skipped). A reconnect from too far back gets a fresh copy of the screen instead. Store changes reach every open page as `change` frames.

### Desk keys

On the desk (day layout), these keys work when no text box has focus:

- `j` / `k` move down and up the rows.
- `x` selects the row under the cursor (or the open card's row) and turns select mode on.
- `Shift-J` / `Shift-K` extend the selection down and up. They move the cursor only and do not open the card.
- `a` moves the focus to the bulk bar's first button (Open on the desk; Later is phone-only). The bar's answer button answers the selection with the shared recommended option (bulk answer), held for 20 s. A card-only row is never answered.
- `u` undoes the newest hold while its strip shows. After the window it does nothing.
- `1` to `9` pick that option on the open card.
- `Enter` submits the picked option.
- `Esc` closes the sheet, the legend or the card, whichever is on top.
- `d` shows the details behind the card.
- `l` opens the lane box.
- `/` goes to the filter.
- `t` starts talking (voice answer).
- `?` shows the legend.

### Devices

A device token says who may connect, and what kind of device it is. Every `/api` route needs a session from `POST /api/hello {token, device, mode}`, or, for the lane host, a laptop `Authorization: Bearer` token. There is no token-less hello, not even from 127.0.0.1. Only `GET /`, `GET /static/...`, `POST /api/hello` and `GET /badge?token=` answer without a session.

`dragonos device add <name> --kind tv|phone|desk` prints the token once and the page to open, `url: http://<host>:<port>/?mode=<kind>&token=<token>`. `--kind laptop` prints the token once and says to save it with `dragonos lane-host --save-token`. `--kind bridge` saves the token to `<config dir>/bridge-token` and never prints it. Only a scrypt hash of the token is stored, in `devices.yml` beside `config.yml` (`~/.dragonos/devices.yml`, or the folder of `DRAGONOS_CONFIG`). `dragonos device revoke <name>` ends that device's sessions at once (an open event stream closes within 15 s), and `dragonos device list` shows name, kind and date added.

What each kind may do (the table is `dragonos/desk/access.py`):

| Kind | Modes | May call |
| --- | --- | --- |
| `tv` | `tv` | the event stream and the read routes; the voice routes (`control`, `seen`, `choose`, `utterance`, `audio`); answer an item; lane `reply`. Not lane start, send or stop, and not the tick. |
| `phone` | `phone`, `desk` | the event stream and the read routes; answer, undo, later and the bulk route (`POST /api/items/<id>/undo`, `.../later`, `POST /api/bulk`); lane start, send, reply and stop. |
| `desk` | `desk`, `phone` | everything `phone` may, plus `POST /api/orchestrator/tick`. |
| `laptop` | none (no page) | only the lane-host routes, with a Bearer token: `GET /api/host/work`, `GET /api/items/<id>`, `GET /api/projects`, `GET /api/backups/latest`, `PUT /api/lanes/<id>`, `POST /api/lanes/<id>/transcript`. |
| `bridge` | none (no page) | nothing under `/api`; it uses the `/v1` routes (see `docs/bridge-contract.md`). |

A token of the wrong kind for a mode, or for a route, is refused. `mode=tv` needs a tv token. A bridge or laptop token cannot open the page.

The desk binds one address, never `0.0.0.0` or `::` (it refuses to start). It warns when that address is not a loopback or tailnet one. The desk serves plain http on the tailnet; HTTPS, when wanted, is `tailscale serve`'s, never a public bind.

The TV page reads the token from its URL, says hello, then drops the token from the address bar and keeps it in memory. After a `serve` restart the stream gets a 401 and the page says hello again with that token. The desk and phone pages keep it in localStorage instead and do the same (see Phone app, "Staying signed in").

### Phone app and notifications

The phone can install the desk as an app and get a notification when something needs you.

- **HTTPS.** It comes from `tailscale serve` in front of the desk, for example `tailscale serve --bg --https=443 http://<tailnet address>:8780` (HTTPS certificates must be enabled in the Tailscale admin console, DNS tab). The desk itself stays http on the tailnet address, so the TV and the lane host keep their `http://<host>:8780` URLs. Set `public_url` to `https://<MagicDNS name>` and add the MagicDNS name to `allowed_hosts` (see Config).
- **Install.** `pip install -e ".[push]"` from the clone (see [Install from the clone](#install-from-the-clone)), then `dragonos push keys` makes the VAPID key pair in `vapid.json` beside `config.yml` and prints the public key (`dragonos init` does it when `cryptography` is present). `dragonos serve` prints `push: on, <s> subscriptions on <d> devices`, or why push is off (`push: extra not installed`, `push: no keys (dragonos push keys)`).
- **On the phone.** Open `<public_url>/?mode=phone&token=<phone token>` once, use the browser's Add to Home screen, then tap Notify me. The subscription is stored in `push.yml` beside `config.yml`.
- **What pushes.** One notification per burst of changes, `N need you · first: <title>`, and only when the set of needs-owner items grew; an answer alone sends nothing, and items already waiting when `serve` starts do not push. Tapping it opens that item's card. Lane permission prompts never push.
- **Quiet hours.** `quiet_hours` (with `timezone`) holds pushes back during that window; a major item breaks through. When push is on, the phone list shows the window as a quiet line, `Quiet <start> to <end>; major items still ring`. `voice.quiet_hours` left empty uses the top-level one for the TV's spoken lines.
- **Checking.** `dragonos push list` shows device, push service host and date added per subscription (never the endpoint); `dragonos push test <device>` sends one test notification to that device's subscriptions.
- **Rotating the keys.** Delete `vapid.json` and `push.yml`, run `dragonos push keys`, restart `serve`, then tap Notify me again on each phone (old subscriptions belong to the old key).
- **Revoking.** `dragonos device revoke <name>` also drops that device's push subscriptions.
- **Talk button.** The phone's tap-to-talk button uses the browser's Web Speech recognizer to fill the answer box. It is best effort, and hidden where the browser has no recognizer. On the phone list, Talk opens the top needs-you card and starts listening for that card.
- **The list (v0.12.2).** The needs-you band comes first, then the projects, each with a sticky heading. The header is 104 px (the top bar and one line of project pills); Theme, Desktop layout and Notify sit under the list. Rows are at least 48 px.
- **Swipe.** Swipe a needs-you row right to answer it with the card's recommended option, left to set it aside until Later. The row shows the word it will use while you drag, and nothing fires until you pass about 96 px. A row that cannot be answered by a swipe (a card-only item, a laptop prompt, a TV draft, or one with no recommended option) shows Open instead. A quiet row has no swipe.
- **Hold.** A swiped answer is held for 20 s with an Undo strip at the foot of the list, then sent. Another device's live hold on the same item is refused (409 `held`). See Undo window.
- **Select.** Long-press a row to select. Tap rows to add or drop them; a heading's box and the kind pills select a whole group. The bulk bar shows Later, Open, Read and, when every selected row shares one recommended label, that label (for example `Merge 3`). Card-only rows stay selected and are counted, but the bulk answer never sends them. The system Back, Cancel or Esc leaves select mode. Open walks the selected cards one by one.
- **Later.** Later is per device, and only for items waiting on you. Set-aside rows go to a "Later (n)" fold at the foot of the list, with a Bring back button. An edit to the item brings it back by itself.
- **Read.** Read marks quiet rows as seen. It lives in this browser's localStorage, so it does not follow you to another browser or device. A read quiet row shows a hollow dot.
- **Staying signed in (v0.14.6).** The phone is paired once, by opening its `?token=` link: the page keeps that device token in its own localStorage slot (and asks the browser to keep the site's storage, `navigator.storage.persist()`). The session cookie on top of it is only a cache: serve keeps sessions in memory, so a deploy, a box restart or 10 min with the app closed drops them, and the page then says hello again with the stored token by itself (a GET or POST that meets 401 re-hellos once and retries; the stream re-hellos before it reopens). No passcode, no re-pairing, no expiry: only `dragonos device revoke` (or clearing the browser's site data) signs the phone out, and then the page says "this device is signed out: open its pairing link again", never "can't reach the box". While the box restarts (about 15 s), `tailscale serve` answers 502: the page sends reads (and hello, answer, later and undo, which are safe to repeat) again every 2 s for up to 30 s, the stream retries every 2 s for the first 30 s of an outage, the pill reads "Reconnecting…" (Offline only after 40 s) and an automatic reload that fails within 40 s of the box last being heard retries quietly. A tap (Retry, the pill, a pull) always says what happened.
- **New version (v0.14.6).** When `/api/status` names a newer build than the one the page opened with (a deploy while the app sat in the background), a bar says `New version <v> · Reload`. Reload asks the service worker to check for a new `sw.js`, waits up to 4 s for it to take over, then reloads; no more closing and reopening the app after a deploy.
- **Notices (v0.14.5, v0.14.6).** An acknowledge-only flag (one option, recommended, not major, not card-only) folds under the decisions, is not counted in "need you" and never pushes. Since 0.14.6 it is not on the TV either: not in the queue, the strip, the badge or the spoken recap. A major one-option flag still counts everywhere.
- **Live sessions on the phone (v0.14.6).** A row in the Sessions panel opens the session in the Claude app or claude.ai when the live hook knows its link: `DRAGON_LIVE_SESSION_URL` when set, else the Remote Control bridge id Claude Code puts in its own environment (`CLAUDE_CODE_BRIDGE_SESSION_ID`, so `https://claude.ai/code/session_...`). A terminal session with Remote Control off has no claude.ai page; its row has no `›` and the panel says to answer it on that machine or turn on Remote Control there (`/remote-control`). A `claude` started from inside a Remote Control session inherits its parent's bridge id, so its row opens the parent.
- **Look (v0.12.2).** The day palette is plaster with a hematite accent and honey buttons; night is unchanged. Headings use Brygada 1918 and codes use IBM Plex Mono, both self-hosted in `dragonos/desk/web/` with their OFL files. The desk and phone use them; the TV page keeps Atkinson and its own colours.

### Planner (off by default)

The planner shows one row per project on the phone and the desk, under a collapsed **Planner** fold: its status, a short reason, and "as of" (how long ago the source that decided the status last changed). The status is derived when the page loads (`dragonos/planner.py`); nothing stores it:

- **Paused**: you paused the project. The only status set by hand: **Pause** and **Resume** on the row (`POST /api/projects/<slug>/pause`, phone and desk only) edit only the `paused:` line of the project's `project.yml` (added as `paused: true`, removed on resume; comments and other keys stay) and write one ledger line by owner naming the surface (`planner: paused on phone`, `planner: resumed on desk`, key = the slug). Paused wins over everything below.
- **Waiting on you**: an open needs-owner card of the project that is a decision (notices do not count), or a live session of the project that needs you. A laptop permission card has no project: it counts for the project whose folder (`path` or a `paths` value) holds the card's working folder. A live session reports only its folder's name; it counts for the project with that slug, name or folder name, or for the project whose name starts a worktree-style folder name (`demo-p4`, `demo_wt`; the longest such name wins).
- **Active**, in the last 7 days: a push to the project's repo (below), a PR merged by the GitHub adapter (its `github: merged <sha>` or `github: merged outside DragonOS` line), or a card you answered (your answer moved it out of needs-owner; a note or an edit on a card that still waits does not count).
- **Stalled**: none of the above.

**Pushes.** While the planner is on, each GitHub import reads the last push time (`pushed_at`) of every repo in the adapter's `project_map` (one more call per mapped repo, all in parallel after the pull requests are read, given at most 10 s; a repo that does not answer in time keeps its old push time and is logged as a warning) and, when it moved, writes `github: pushed <owner/name> <time>` to that project's ledger. A project with several repos reads the latest push among them. A project without a mapped repo says `commits not tracked` in a stalled row.

**Cost.** The planner's ledger reads (answers, merges, pushes, pauses) scan the whole ledger table: there is no index on the actor or the note. The result is kept until the next store write, so the first planner read after any write pays one scan per kind (four in all).

Beside the project pills, the Items list gets **All**, **Actionable** (decisions waiting on you) and **Not actionable** (everything else, notices included). The planner fold and these pills are hidden while the planner is off, and the page does not ask for the planner then (`/api/status` carries `planner: true|false`). The TV does not show the planner.

To switch it on, add `planner: {enabled: true}` to `config.yml` and restart `dragonos serve`. `planner.active_days` (7; 1 to 365) is the active window.

Limits:

- It has only run against test fixtures, not a live store or GitHub.
- `pushed_at` is the last push to any branch of the repo, not a commit on the default branch; a repo outside `project_map` has no push time.
- A live session is matched by folder name only (the hook sends no path), so two projects with the same folder name both count it, and a worktree whose name does not start with the project's name is not matched.
- The worktree-style match also takes a sibling repo: a session in `demo-store` counts for project `demo` when no project named `demo-store` is registered.
- A laptop permission card whose working folder is outside every project folder counts by that folder's name the same way.
- A lane's pending prompt is not counted as waiting on you.
- "Waiting on you" through a session needs the live-session strip on (`live_sessions`).

### Voice

The TV's voice side runs inside `serve`. Its endpoints (`/api/control`, `/api/seen`, `/api/choose`, `/api/utterance`, `/api/audio`) take tv sessions only. Two checks apply: "ship it 1" answers the option on screen only after the card was read to the end, and words said for a card that has since changed get "The screen changed while you were talking." Free speech on a card becomes a ledger note on that item; with nothing on screen it goes to `<store>/notes.md`.

Settings live in a `voice:` block in `config.yml`:

```yaml
voice:
  phrase: ship it          # the confirmation phrase the chips show
  idle_s: 60               # seconds before an idle screen goes black
  idle_reading_s: 180      # ... while a card is being read
  open_recap: true         # say what is waiting when a session opens
  quiet_hours: ""          # local "HH:MM-HH:MM", e.g. "22:30-07:00": no spoken arrival lines;
                           # "" uses the top-level quiet_hours (Config)
  tts: true                # Piper speech on
  piper_binary: ""         # path to piper(.exe)
  piper_voice: ""          # path to the .onnx voice
  piper_speaker: null
  voice_pitch: 1.0
  voice_tempo: 1.0
  whisper_model: ""        # e.g. small; needs the dragonos[voice] extra
```

Speech is on by default, but Piper runs only when `piper_binary` and `piper_voice` are both set and both files exist. Otherwise every line arrives as a caption only, and `serve` prints why (`voice: silent (piper_voice not set)`). A Piper failure at runtime also falls back to captions, with one warning per run of failures. Without `whisper_model`, spoken audio gets "Sorry, I didn't catch that." The TV's own speech recogniser (text mode) works either way.

### Undo window

A voice answer is held for 20 s before it is committed, so "undo" inside that window puts the card back. The TV shows a held strip for the window, and with the TV app 0.3.0 the remote's Back key also undoes (before that app, undo was by voice only; outside the window Back blanks the screen as before). The item leaves the TV at once. Stopping `serve` with Ctrl-C or SIGTERM (Ctrl-Break on Windows) inside the window commits every held answer, because the owner already heard "Done.". A crash or a hard kill (`Stop-Process`, with or without `-Force`, `kill -9`, closing the console window) drops the held answers without a ledger line, and the item simply shows again. If the desk answers the item during the hold, the desk's answer wins, and the TV's answer is ledgered as `tv answer <option> not applied: <reason>` (`stale` when the item changed).

Since v0.12.2 the phone and desk lists use the same window. A swipe right and a bulk answer send `hold: true` (to `POST /api/items/<id>/answer`, or in a batch to `POST /api/bulk`, at most 50 items). The server holds the answer for 20 s and the page shows a strip, `<Label> · <question>`, `held <n> s` and Undo (`u` on the desk). On the desk, `a` focuses the bulk bar; its answer button sends the held answer. Undo inside the window, from the device that held it, puts the item back; after it the answer is committed. The held rows leave Needs you for the window. On the desk only rows held from that page leave Needs you; another device's hold stays visible there. The same rules as the TV apply: stopping `serve` inside the window commits every held answer, and a crash drops them without a ledger line. A second hold by the same device replaces the first; another device's live hold is refused with 409 `held`. An item in the TV's hold is refused the same way. The card's own Answer button is not held; it sends at once. Laptop prompts and TV drafts cannot be held. If the item was answered or edited elsewhere inside the window, Undo drops the hold and gets 409 `changed` (a bulk Undo lists such items in `changed`); the page reloads and says so.

A TV session cannot send `hold` (400); the TV keeps its own hold and undo.

### Card-only items

Voice may answer an item only when it is ungated (no class, not an approval, not major) or its class is on the voice list: `code`, `pr`, `design`, `mockup`, `docs`, `discussion`. Every other gated item is card-only (for example an approval of class `money`, `customer-text`, `listing`, `pricing` or `config`, or one with no class) and is never answered by voice. "ship it 1" on one gets "I can't approve this one by voice; it needs the card", the ledger line `tv: owner would choose <option label> (needs card)` (the option's label, as shown on the card) followed by `· payload: <text>` (below), and the item is set aside on that device only: it leaves that TV's strip and badge and stays on the desk, still waiting for you. The set-aside list is kept per device in `devices/<name>.yml` beside `config.yml`; an edit to the item brings it back.

The same rule holds off voice. `POST /api/items/<id>/answer` from a tv session (the TV's embedded desk included) on a card-only item gets 409 `{"error": "card-only", "payload": <text>}`, whatever the client sends. From the desk or the phone it needs `confirm`, the SHA-256 hex of the payload text: `<option label>: <action>`, where the action is the item's `extra.proposed`, else its body's first paragraph, else its title. Without it, or with a digest for another option or for a payload that has since changed, the answer gets 409 `{"error": "confirm", "payload": <text>}` with the text that would now execute. The desk and the phone show the sheet as soon as the option is tapped: "This is exactly what will happen:" with the text and Confirm / Back. Confirm ignores taps for the first 400 ms the sheet is up, so a double tap cannot confirm it. Confirm resends with the digest. If the item changes while the sheet is open, the server answers 409 again with the new text, and the sheet shows a changed-card banner around the new frame instead of sending the old confirmation. The card JSON carries `card_only`. The ledger note of a confirmed answer ends `· confirm: <first 12 hex>`. Laptop questions and TV drafts are never card-only.

No swipe, long press, bulk or key path answers a card-only item, and no gesture raises the confirm sheet. A swipe right on one shows Open; the bulk answer (and so the desk key `a`, which only focuses the bulk bar) skips it and leaves it selected. The only way to answer it is the card: pick the option, read the sheet, Confirm. The card's note box now sits on its own line above Answer on the desk, and the sheet's Confirm and Back stay in view on a phone.

### Surfaces and cards

Every surface (desk, phone, TV) shows the same card for an item, and `GET /api/items` carries it as `card`.

- **Fields.** `question` (90 characters at most), `why` (140), `options` (id, label of 24, description of 100, `recommended`), `meta` (project, kind, source, age), `details` (the raw text behind the card), `rough` and `card_only` (true when the item is card-only).
- **The answer is the option id.** A card never adds, drops or reorders options and never changes the recommendation.
- **Sources.** A valid stored card in `extra.card` wins. Otherwise a parser writes one from the item's source (decision queue, orchestrator, laptop, TV draft, or an adapter).
- **`rough`.** The parser sets `rough: true` when it cut the title or why, found queue-line debris (a nonce, a msgid, "re-posted"), had no proposal, or the item has more than 4 options.
- **Bad stored cards.** One over a limit, or with labels that collide with voice words ("Later", two "Approve"), is ignored; the item shows rough and `/api/status` lists `card:<id>`.
- **`set_card`.** The orchestrator finds rough cards with `list_items(rough=true)` and rewrites them: question, why, and labels and descriptions of the item's own option ids.
- **`set_card` rules.** At most 10 per tick. It never touches `recommended` or `updated`. It is refused for laptop, closed and owner-written cards. Reopening or retitling a queue line drops the stored card.
- **Owner edit.** Edit `extra.card` in `items/<id>.md` by hand, same fields. On its next sweep the store sees the card differs from the one it holds and stamps it `by: owner` with the time (`at:`). A card you leave unchanged keeps its stamp, and editing other fields never re-stamps it. The orchestrator never overwrites an owner card: `set_card` is refused for it. A card with no `by:` is also read as the owner's.
- **Laptop cards.** Permission and relay cards ignore stored cards; the exact command stays on the face.
- **Voice.** "ship it" plus the number approves ("ship it 2"); a bare number never does. "details" shows the raw text behind the card (the TV gets a `details` frame; it never gates an approval). The hint line under the chips is set by the server per card type.
- **Adapter labels.** An adapter item's source label is its `extra.tv_label` (a short upper-case word, shown title-cased), else its `source`. The TV's "Notes · 2 of 3" header uses the same label.
- **Colours.** `dragonos/desk/web/tokens.css` holds the Hearth desk and phone colours, light and dark (system setting). `tv.css` mirrors the night tokens, and a test keeps the two in step. `tests/web/test_token_contrast.py` checks text at 4.5:1.

### Badge

`GET /badge?token=<token>` on the desk port answers `{"count", "source", "title"}` for the TV's overlay badge: the items that device would show (never a notice, v0.14.6). Any device token except a bridge's works; anything else gets a 401.

### TV layouts

The TV starts in the quiet layout: a low-salience card view, black when nothing waits. The regular layout shows the desk itself inside the TV page (`/?mode=desk&embed=tv`, in the TV palette; it refreshes every 10 s and has no stream of its own). Switch with the remote's zoom key while no card is shown, or say "regular mode" / "quiet mode". Any card shown, and the idle wipe, go back to quiet. The quiet layout has the dragon column on the left and a key line along the bottom that names the remote keys in use; the first right press lands on the recommended option.

### TV setup

The Android TV app's source is in `tv/` (no APKs in the repo; build and signing steps are in `tv/README.md`). The TV reaches the desk on the box over the tailnet, through the Tailscale Android TV app signed in to it. On the box, mint the token and show the page URL:

```
dragonos device add tv-living --kind tv
```

Then, with the TV connected over Wireless debugging, one broadcast sets the URL and the token:

```
adb -s <dev> shell am broadcast -f 32 -n os.benito.dragon/.ConfigReceiver --es url "http://100.64.0.1:8780/?mode=tv" --es token "<tv-living token>"
```

The stored URL is `http://100.64.0.1:8780/?mode=tv&token=<tv-living token>`. The broadcast is needed once (and again after an uninstall). Laptop prompts reach the TV through the desk and the laptop bridge.

### New task from the TV

Say "new task …" (or "start a task …") with nothing on screen or over any card except a laptop one. The TV opens a draft: a store item `TV-<n>` (kind `task`, source `tv`) titled `NEW TASK · <project>`, with Start and Cancel. Only one draft waits at a time; "new task" again reopens it. The project must be one of the store's projects, and naming one in the first words sets it.

- **Shaping it.** Your words go to the talk, which asks what is unclear and answers with the whole brief and the project. Each change is saved to the item and the card shows again. With talk off (`voice.talk: false`), the words after "new task" are the brief, later words replace it, and a project name said alone sets the project.
- **Starting it.** "ship it start" starts a lane on the item in its project. The card must have been read to the end and on screen for 1.5 s, as for a laptop allow. The item goes to `in-progress` and the lane's questions come to the TV as `LANE` cards. With no brief, no known project, no lanes running or the lane budget used up, nothing starts and the draft keeps waiting ("Can't start it: 2 lanes live on vps; stop one first.").
- **Cancelling it.** "cancel", "forget it" or "ship it cancel" drops the draft.
- **From the desk.** Start and Cancel on the desk do the same through `POST /api/items/<id>/answer`: 409 `draft incomplete` (with `missing: brief` or `project`), 429 over the lane budget, and `lane_started: true` when the lane started.

## Laptop bridge

The laptop bridge brings a live Claude Code session's prompts (permission requests, "Claude is done, what next?", AskUserQuestion) to the desk, phone and TV, and sends the owner's answer back into that session. It has three parts: a daemon on `127.0.0.1:8765` (its own hooks' port, never the desk's) that holds the bridge token and talks to the desk's `/v1` routes at `DRAGONOS_DESK_URL`, a hook script Claude Code runs for each event, and an optional channel server for interactive sessions. The wire contract is `docs/bridge-contract.md`.

```
dragonos device add laptop --kind bridge     # saves the token to <config dir>/bridge-token; never printed
dragonos bridge daemon                       # flags: --desk-url (or DRAGONOS_DESK_URL; any address the desk binds, e.g. http://100.64.0.1:8780), --port, -v ...
dragonos bridge settings > hooks.json        # hooks block with this Python and the installed hook path
```

Merge the printed `hooks` block into the project's `.claude/settings.json` (or `~/.claude/settings.json`). The hook fails open: when the daemon is down, no desk page has an open event stream, or nobody answers in time, it prints nothing and the terminal dialog decides. The daemon and hook read `<config dir>/daemon-secret` (created on the daemon's first start); environment overrides are `DRAGONOS_DESK_URL`, `DRAGONOS_BRIDGE_TOKEN`, `DRAGONOS_BRIDGE_TOKEN_FILE`, `DRAGONOS_BRIDGE_PORT`, `DRAGONOS_BRIDGE_HOOK_TIMEOUT` and `DRAGONOS_DAEMON_SECRET_FILE`.

### Laptop prompts

A laptop question and a lane's pending prompt show on every surface. The TV queue puts them ahead of routine items, labelled `LAPTOP` or `LANE`.

- **Allow by voice** is only for a call the voice allowlist passes: the same classifier the bridge runs (`voice.mcp_tools` adds exact MCP tool names, `voice.deny_tools` takes tools away from lanes). The stored tool input must also still render to exactly the text on the card, and for a lane the shown input must be the whole call. Say the phrase plus allow (“ship it allow”) after the card has been on screen for 1.5 s and has been read to the end.
- **Deny-only cards.** Anything else is deny-only on the TV: it shows “Allow needs the keyboard; say "deny" to refuse.” Saying allow gets “Allowing that needs the keyboard. Say deny to refuse it, or later.” “deny” (or “no”) denies it, and “later” puts it away on that TV while the laptop still has it.
- **What next and questions.** On a "what next?" or question card, free words go back to the session as its reply. Only next, scroll down and scroll up still move the screen.
- **Desk and phone.** These show the body verbatim (`laptop · <kind> · <tool> · <cwd>`). Allow there runs the call even when the TV is deny-only, and the card says so. Reply needs text in the answer box.
- **Who may answer.** Answering a laptop item (`POST /api/items/<id>/answer`) or a lane prompt (`.../lane/reply`) needs a live session cookie from `/api/hello` (a tv, phone or desk token). Every session comes from a device token, so a process that has no token cannot answer, loopback or not. The surface (`desk`, `phone`, `tv`) comes from that session, not from the request. A tv session (the TV's embedded desk) can allow only what the TV can.
- **Expiry and lanes.** An expired laptop question can no longer be answered (409 `expired`). A laptop question never gets a lane (400).
- **Undo.** These answers go straight back to the laptop, so “undo” says it can't take them back.

## Lanes

A lane is one Claude Code session for one item, started through the Python Agent SDK in the item's project directory. It runs with the project's own settings in the task's mode (`ask` by default, or `auto`; see [Task mode](#task-mode)); the desk never gives a lane bypass, and the lane gets Claude Code's own system prompt (the `claude_code` preset) with nothing added. The first message the lane receives is the item's context.

Viewing an item never starts a lane. Press **Start lane** in the item's Lane section, or type a first message in the composer. After that the section shows the lane's chat and a composer for further messages; **Stop** ends the lane.

A lane that runs moves its item from `open` or `blocked` to `in-progress` (ledger `lane start`; for a lane on the laptop the box writes it when the laptop's record arrives running, ending ` (laptop)`), whichever way the lane started: Start on the desk or phone, the draft Start, `dragonos handoff`, or a reply that resumes a stopped lane. A `needs-owner`, `in-progress`, `done` or `dropped` item keeps its state, and a refused or failed start moves nothing. A stop never moves the item: closing it is the orchestrator's step (a lane that said `Done:`) or yours (new in v0.12.1; before it, a lane start left the item `open`).

When the lane asks you something with the AskUserQuestion tool, the desk shows the question as a card of options with the recommended option first, and your pick goes back to the lane as the tool's answer. Every other tool that is not read-only and that the project's settings do not already allow shows as a permission card (Allow / Deny) in `ask`, the default (in `auto`, only the hook's list does), and the lane waits for you. A note you type with an answer goes along: with a question it is the answer's notes, with Allow it follows as a message, with Deny it is the reason. A pending lane prompt counts as "needs you" on the desk, but it never changes the item's state. Closing an item stops its lane.

Budget, per machine:

- at most `max_lanes` live lanes (default 3);
- at most `daily_starts` lane starts per local day (default 15); a resume counts as a start;
- a lane whose turn has finished, or that waits on a prompt, stops after `idle_minutes` without activity (default 15). A lane in the middle of a turn stops only when you stop it.

A stopped lane resumes by its session id on the next start or message. An answer to a prompt left by a stopped lane resumes the lane and is delivered as a message. The idle stop denies a waiting permission card instead of leaving it (see [Unattended runs](#unattended-runs)).

Each start loads the project's full Claude Code context, which costs real usage (the live test showed about $0.30 notional cost for a short turn). That is why starts are explicit and budgeted.

### Where a lane runs

Claude Code keeps session files under `~/.claude/projects/<encoded cwd>/<session id>.jsonl`, so a lane can resume only on the machine that started it. Two config keys decide which lanes this machine serves:

- `host_role` names this machine (default `laptop`); a lane record carries the role of the machine that started it.
- `lane_hosts` lists the project `host` values this machine serves (default `[laptop, vps]`).

A lane started on another machine, or an item whose project `host` is not in `lane_hosts`, is offline here. The desk still shows its chat from the store; an answer you give is kept with the message "lane offline, answer queued" and the prompt stays pending.

`dragonos lanes` prints each lane record (state, host, session id, turns, last activity, any pending prompt) and the budget: live lanes of `max_lanes` and starts today of `daily_starts` for this machine.

### Running on a box

`dragonos serve` can run on a small Linux box on your tailnet, bound to its tailnet address, so the TV, phone and desk reach it without the laptop being on. Setup (user, unit, config, tokens, store move) is in `deploy/README.md`. The orchestrator and the talk child run on the box. Project lanes stay on the laptop (see Lane host). Every 60 s a sync cycle commits the store and the queue files that answers changed (the commit body is the `via: dragonos` lines) and pushes on a 10-minute cycle. A push rejected as non-fast-forward gets a fetch and one `git rebase` onto the upstream; a conflict aborts the rebase and the desk reports `git: <repo> diverged`. Every `import_minutes` the clones are fast-forwarded and the import runs; a clone that cannot fast-forward also reports `git: <repo> diverged`.

**What sessions on the box load.** The orchestrator lane is confined by design (see [Tools and what they refuse](#tools-and-what-they-refuse): `tools: []`, `setting_sources: ["project"]`, only the `dragonos` MCP server), so user-level skills, plugins and hooks never reach it. The talk child (`claude -p`, haiku) runs with a stripped environment and no tools. Project lanes, the sessions that do use your skills (`~/.claude/skills/`, the plugin cache, per-repo `.claude/skills`), stay on the laptop, where those files already are. The service user's `~/.claude/` therefore holds only what the CLI writes for itself (credentials cache, session files of the orchestrator). Your own sessions on the box run under a separate uid with your whole context: see [Box session host](#box-session-host) and [Claude home](#claude-home).

**Browser for item lanes.** `browser_mcp` (optional, default unset) is a command as a list, for example `browser_mcp: [/path/to/browser-mcp, --flag]`, that starts a stdio MCP server. When it is set, every item lane gets that server as `browser` (tools `mcp__browser__*`) under `strict_mcp_config`, and its first message says a browser is available; the orchestrator lane never gets it. Browser tool calls run without a desk card, except `mcp__browser__browser_file_upload` and `mcp__browser__browser_evaluate`, which ask, and `mcp__browser__browser_run_code_unsafe`, `mcp__browser__browser_network_request` (full request headers and bodies, so session tokens), `mcp__browser__browser_webmcp_list` and `mcp__browser__browser_webmcp_call`, which are always denied. The denied tools are also passed as `disallowed_tools`, so a project's own `.claude/settings.json` cannot allow them; the two card tools cannot be forced to ask that way, so a project allow rule for them would skip the card. Unset, item lanes have no MCP servers.

### Lane host

When the desk runs on the box, the laptop still runs the project lanes, because their session files and skills are there. `dragonos lane-host` is that laptop side: it asks the box for work, runs the lanes locally and sends back the transcript. Config on the laptop (`config.yml`):

```yaml
host_role: laptop
capabilities: [browser, desktop]
lane_hosts: [laptop]
desk_url: http://100.64.0.1:8780
laptop_token_file: ~/.dragonos/laptop-token   # default: <config dir>/laptop-token
```

Mint the token on the box once and pipe it into the laptop without echoing it:

```
dragonos device add laptop --kind laptop           # on the box: prints the token once
dragonos lane-host --save-token                    # on the laptop: reads one line from stdin into laptop_token_file
dragonos lane-host                                 # on the laptop: runs the lanes for the box
```

The box lists the laptop in its `remote_lane_hosts`, so a lane start for a laptop project is queued with 202 `requested` and the laptop picks it up. A prompt raised while the box is away waits until the box is back, then shows on the desk; meanwhile lane-host prints `prompt waiting on the laptop console: <item> <subject>` once. `dragonos lane-host` also appends that line and its log lines (tokens redacted) to `<config dir>/lane-host.log` (`~/.dragonos/lane-host.log`), the place to look when it runs hidden. `deploy/lane-host-tasks.ps1` is a Task Scheduler snippet that starts `dragonos lane-host` hidden at logon.

### Placement and handoff

Each host says what it can do. `capabilities` (config, always explicit) is a list of words from `capability_words` (default `browser` and `desktop`; see [Config](#config)). An unknown word is refused. `dragonos init` writes every word for a laptop and `[]` for anything else, so the box is `capabilities: []`. The laptop lane host reports its list to the box on every work poll.

**Needs.** An item's needs are read from its text with `needs_rules`, your own patterns for each capability word (none by default; see [Config](#config)). You can correct the list on the card (it is stored exactly as you set it), and the orchestrator can add words with `set_needs` (add-only).

**Placement.** A project is `fixed` (default: lanes start on the project's `host`, as before) or `auto`. Set it with:

```
dragonos projects set-placement auto <slug> [<slug> ...]
dragonos projects set-placement fixed --all
```

The order for a lane start: a pin to a host with a directory for the project first; then a fixed project's own host; otherwise, for an `auto` project, the first host with a directory for the project whose capabilities cover the needs, the box before the laptop; if none does, the project's default host, and the card says why. The card shows the reason (for example `laptop · needs browser`).

**Branch discipline.** Every item lane works on `dragon/<item-id>`, on every host and for fixed projects too, in its own git worktree at `<lanes_dir>/<slug>/<item-id>`. The project checkout never changes branch, so there is no "dirty checkout" refusal. Before the session the desk fetches (when there is an origin) and creates the worktree on that branch; a new branch starts from the branch the project checkout is on, from origin's copy when origin has it. It refuses to start when the lane's own worktree has a merge or rebase in progress, when `dragon/<item-id>` is checked out in another work tree, or when something else sits at the worktree's path; the project checkout's own branch or changes never refuse a start. A project that is a subfolder of its repo runs in that subfolder of the worktree. The project's `.claude/settings.local.json` is copied into the lane's folder in the worktree as a file, never a link. On stop it sends the lane one wrap-up turn, commits work in progress (tracked files only), pushes `dragon/<item-id>` and nothing else (never a default branch, never forced, never merged), and writes the handoff note. After a good push the worktree is removed; otherwise it is kept and the card shows `unpushed`; the flag clears on the next good push. A repo with no origin is never pushed, and a folder that is not a git repo skips all of this.

**Leftover worktrees.** A lane that never reached its stop (a killed lane host, a crash) leaves its worktree behind. `dragonos serve` and `dragonos lane-host` sweep them when they start, before taking work; `dragonos tick` never does. A worktree of a live lane is skipped. A clean one (HEAD on `dragon/<item-id>`, no link inside, no tracked change, no untracked file apart from the copied `.claude/settings.local.json`, no commit missing from origin; without an origin, committed work counts as safe) is removed, never forced, and the branch stays (ledger `worktree swept: <path>`). Any other is kept with the stop's wording on the card, `worktree kept: <reason>` and `unpushed` (HEAD on another branch, a link, uncommitted changes, untracked files, unpushed commits, or git's own refusal); the next start reuses it and its stop commits and pushes as usual. The sweep never commits or pushes. Do not run `serve` beside `lane-host` on one machine without a separate `lanes_dir`: the serve sweep cannot see the lane host's live records and would treat a clean, pushed worktree of a running lane as a leftover.

**Handoff.** To move an item's lane to the other host:

```
dragonos handoff <id> --to laptop|vps     # stop it where it runs, pin it to that host
dragonos handoff <id> --unpin             # back to automatic placement
dragonos handoff --note "<text>" [--item ID]   # leave your own handoff note
```

On the laptop these go through the desk API with the laptop token. On the box, `--to` and `--unpin` are a store request that the serving desk finishes within a tick. `--note` takes plain text (all of it is the next step) or lines starting `Done:`, `Next:`, `Open:`; without `--item` it reads the item from the `dragon/<item-id>` branch you are on. The card's **Move** action does the same as `--to`.

### Login and environment

Lanes use the Claude Code CLI under your logged-in subscription. `claude_cli` in the config names the CLI to run; left empty (`null`) it is the CLI bundled with the Agent SDK, installed with the package (`pip install -e .` from a clone). Log in once with that CLI (or with `claude` on PATH) as the user who runs `dragonos serve`.

Lanes inherit the environment of the `dragonos serve` process. If `ANTHROPIC_API_KEY` or `ANTHROPIC_AUTH_TOKEN` is set there, the CLI bills the API instead of your subscription; `dragonos serve` prints a warning when it sees either. Each lane also carries `DRAGONOS_LANE=<item id>` in its environment.

A user-level Claude Code hook or plugin that answers AskUserQuestion itself takes the question away from the desk: the lane gets that hook's answer and the desk never sees the prompt. Such a hook can check `DRAGONOS_LANE` and step aside inside lanes.

### Live test

Unit tests never start the Claude CLI. One opt-in test runs against the real CLI and your login (a start, a resume by session id and an AskUserQuestion round trip):

    DRAGONOS_LIVE=1 .venv/Scripts/python -m pytest tests/lanes/test_live.py

`DRAGONOS_LIVE_CLI` optionally names the CLI to use; unset means the bundled one.

### Task mode

Since v0.13.0 an item card has a **mode chip** beside Start: `ask` (the default) or `auto`. It sets the item's `extra.lane_mode` (`POST /api/items/<id>/mode`, a ledger line), and the lane copies it at start. Bypass is never a task's mode: nothing unattended runs in bypass. The lane's system turns (the item prompt, the wrap-up, the rubric retry, a handoff start, a reply after a stop) run in the task's mode; your own typed turns into the lane's thread run in it too. `ask` runs SDK mode `default` (read-only calls such as Read, Grep or `echo` pass, everything else the project does not allow becomes a card); `auto` runs SDK mode `auto` (the model's classifier), and the desk's PreToolUse hook still asks for its list (see [Unattended runs](#unattended-runs)). The mode changes only between turns: a message that arrives while a turn of another mode runs waits in the desk's own queue until that turn ends and the mode is restored.

## Sessions

A **session** (v0.13.0) is one Claude Code conversation you read, type into and come back to, from the phone or the desk: full Claude Code with your memory, the `CLAUDE.md` map, your skills and plugins, on the box or on the laptop. A **task** is the store item; a **lane** is a session the system started on a task. Every lane is a session too, so an in-progress item's thread can be opened and typed into. Session cards are not store items: they live on the session record (`<store>/sessions/<sid>/session.yml`, `transcript.jsonl`, `seq.json`; `sessions/` is git-ignored) and never enter `store.db`, the decision queue, the orchestrator's view or the item push.

**The phone.** Tabs **Needs you** (the items as before, plus one row per open session card and lane prompt), **Sessions** and **Items**. The Sessions list has the pinned session (shown as Dragon) at the top, then live sessions (working, asks, idle, waiting for the laptop), then recent ones (parked and closed, last 14 days, `sessions.recent_days`), and **New session** at the foot. A row shows name, age, where (`box` or `laptop`), folder, mode, state and the last line, honey when it waits on you, and a task badge when it is attached to an item. The **thread** streams the session's text, shows each tool call as one muted line, shows a card inline (card-only cards still need the confirm sheet and digest) and a question as chips; the compose bar takes typing or the phone's tap-to-talk (dictation into the field, never sent on its own). The header has the mode menu (a change applies between turns and writes a ledger line), **Ring anyway** and **Stop** while a turn runs. When a turn ends with no card open, a **Done row** offers **Keep talking**, **Make it a task** and **Close** (Recent keeps a closed session; **Reopen** resumes it by id). The TV does not show session cards in 0.13.0; lane prompts on the TV behave as before.

**New session sheet.** Where (Box, the default, or Laptop with its state; "Laptop asleep · starts when it wakes"), Folder (New folder…, the store's projects with a repo, recent folders on that host), Name, Mode chips (`auto` the default, `ask`, `bypass` on the box only) and Start. Start opens the thread; nothing runs until your first message. A new folder on the box is `projects/_new/<name>` with `git init` (nothing on GitHub; a GitHub repo only through a card); on the laptop it is `<sessions.laptop_root>/_new/<name>`. A repo the box lacks is cloned into `projects/<repo>` at start: for a store project serve passes the `origin` URL of its own copy, without any user or token part (a private repo then needs the session uid's own git credentials).

**Modes.** `auto` (SDK `auto` plus the desk's PreToolUse hook, which asks for: a shell call whose working directory or path arguments leave the session folder, the Claude home or the host's temp dir; `git push` to a default branch or with `--force`; `gh repo create|delete|edit`, `gh pr merge`, `gh release`; the money and config card classes), `ask` (SDK `default` plus the same hook) and `bypass` (box only: no card gate, but the hook **denies** that list and any write outside the session folder). The laptop never offers bypass. The hook is a speed bump against honest mistakes, not a boundary; the boundary on the box is the uid and your GitHub rulesets. git and gh are also gated after the shell expands the command.

The hook reads paths by their real location (symlinks resolved) and treats only the memory folder of the Claude home as writable there. It asks (denies in bypass) for: `gh api` with a method other than GET, with field flags, or a GraphQL mutation; `gh alias` and `gh extension install`; `git config` for aliases, remotes, push, credential, hooks-path and ssh-command keys, and `git -c` with those keys; `git remote add|set-url|set-head`; a command word that is an expansion (`$G`, `$(...)`); the wrappers `bash -c`, `pwsh -EncodedCommand`, `cmd /c`, `eval`, `xargs`, `env`, `sudo` and inline interpreter code (`python -c`, `node -e`); and anything after a lone `&`, a subshell or a group. `gh repo create` is denied in every mode: repos are made by hand.

**Read tools in every session.** Every session and every item lane gets the in-process MCP server `dragon_read`: `list_items`, `get_item`, `list_projects`, `read_pickup`, `read_ledger`, `read_brief`, `list_sessions`, `read_session` and `propose_record`. They pass the card gate because they only read (what they return is wrapped in UNTRUSTED markers) or, for `propose_record`, queue proposals on the session's own record. Only the pinned session has a store write tool.

**The pinned session** lives on the box in its own `projects/`, mode `auto`, and never closes (it parks when idle and resumes by id). It runs under its own uid with its own host token, so other box sessions cannot reach its token or its store tools. It runs only when you send it a message; nothing ticks it. Beside the read tools it has `dragon_store`: `file_task`, `note`, `start_session` (in the mode you named, `ask` when you named none), `open_session_on_item`, `attach_session` and `answer_card`. Serve accepts its writes in layers: only from its own host while that host holds the lease, only during a turn that began with your message, with that turn's nonce (kept in serve's memory, never written, and handed to that host with the work), and it writes a ledger line for each call. The pinned session installs no plugins. `answer_card` answers only a card whose ref is in your message of that turn, and never a card-only card ("needs your confirm": the confirm sheet opens in the pinned session's thread). A ref is an item id, a session sid, or a session name of at least five characters that is not a common word; an option word counts only when it is not negated ("don't allow S-7" answers nothing). The same rules hold for a folder you name for a new session: a laptop session starts only inside `sessions.laptop_root`. None of its tools merges, sends mail or pays.

**Make it a task and Open a session on this.** **Make it a task** (Done row, or the pinned session's `attach_session`) files an `in-progress` item in the session's project (or `inbox`) with `extra.session` and the session's mode (a bypass session's task records `ask`), and attaches the session as its lane: no worktree, no branch switch; its stop pushes nothing ("no lane worktree: nothing pushed"). An attached session is stopped (or its item moved), not closed. **Open a session on this** on an item card starts the lane as Start does and opens its thread, or opens the thread of a live or parked lane without starting anything.

**Session end.** Closing a free session asks it what to keep: if it proposed nothing and you sent it at least one message, it gets one short closing turn (120 s, `sessions.record_turn_s`) to call `propose_record`. One **record** card ("Session <name> wants to record: …") then lists the proposed items, ledger notes and status lines and the memory files the session changed: **Record all**, **Record none**, a skip toggle per line and a **Revert** toggle per memory file (restored from where the session started, then pushed). No proposals and no changed memory: no card. The pinned session and system-started lanes get no record card.

**Pushes.** A new session card pushes "<name> asks: …" (one replacing notification per session, tap opens `?mode=phone#session=<sid>`); a turn of 60 s or more pushes "<name> done: …" unless a page watched that thread in the last 2 minutes; record and home-change cards ring too. Quiet hours hold them, except a session you typed into in the last 60 minutes and a session with **Ring anyway** on (`POST /api/sessions/<sid>/ring`, a ledger line). The item push is unchanged.

**Restarts.** Session records are files, so the list survives a serve restart; a session that was working shows parked with "interrupted by a restart; send a message to continue". Nothing re-sends a turn on its own. After a session host restart every box session is parked; a free session's open card stays (your answer resumes it), a lane's card is denied. Laptop sessions show "waiting for the laptop" while the lane host's last poll is over 90 s old; a start waits as `waiting-host` and messages queue.

**Routes** (phone and desk kinds, never tv): `GET /api/sessions` (`?needs=owner` for the card rows), `POST /api/sessions`, `GET /api/sessions/<sid>?after=<n>` (replay), `POST /api/sessions/<sid>/{watch,unwatch,send,reply,stop,close,reopen,mode,ring,task}`, `POST /api/items/<id>/session`, `POST /api/items/<id>/mode`. Thread frames go only to pages that watch the thread, over the one event stream; a `change` frame of kind `session` goes to every page. Host kinds (`laptop`, `host`) mirror with `PUT /api/sessions/<sid>`, `POST /api/sessions/<sid>/transcript` and `.../stream`, and read with the read routes; only kind `host` of role `box` reaches `/api/dragon/<tool>`.

**Config** (`sessions:`): `max_live_sessions` (3), `park_minutes` (10), `laptop_root` (where laptop sessions open folders; a relative folder is refused without it), `rotate_mb` (8) and `rotate_keep` (2) for transcripts, `done_ring_s` (60), `watch_grace_s` (120), `recent_days` (14), `record_turn_s` (120), `delta_hz` (4).

### Box session host

Remote Control in Claude Code covers much of what this part and the Claude home sync below do.

`dragonos session-host` runs your box sessions under their own uid, never inside serve. It is the lane host's code pointed at the desk with a `host` device token of role `box` (`dragonos device add <name> --kind host --role box`). That uid should not be able to read serve's home (store, `store.db`, config, `.cred`) or the browser's; the token reaches only box work, box records and transcripts, the read routes and the pinned session's store routes. Box item lanes still run inside serve. At most `max_live_sessions` sessions are live (the pinned one included); a session idle for `park_minutes` parks (its process closes; the next message resumes it by id), a start that needs a fourth process parks the longest-idle one, and with three working the start waits ("box busy"). Above 80 % of the unit's memory (its working set: `memory.current` less the inactive page cache, `inactive_file`) the host parks idle sessions and then refuses the start with the figure; a message waits for memory the same way.

The users, systemd units and network rules for it are not in this repository. To set it up yourself:

1. Make a **private** GitHub repo for the Claude home.
2. On the laptop, run `dragonos claude-home init` (it writes the layout for review and never pushes), review it, add the remote and push.
3. In that repo, write `box/settings.json` (no Windows-path hooks; default mode, enabled plugins) and `plugins.txt` (a short list: no plugin that needs Windows, a browser or a sign-in).
4. Make a **fine-grained** GitHub token for the sessions uid: only the repositories it needs, Contents read/write, Pull requests read/write, Metadata read, and **no Administration**, so a session cannot create or delete a repository. Keep branch protection on default branches.
5. Run `claude setup-token` a second time for the sessions uid and keep that token in a file only root can read, passed in by the unit. Never reuse serve's token.
6. Set `sessions.laptop_root` (and `claude_home` if not the default) on the laptop, and `claude_home.repo` in the sessions uid's config on the box.
7. As the sessions uid, save its host token with `dragonos session-host --save-token`, then run `dragonos session-host`. The pinned session needs a second uid, a host token made with `--dragon`, and `dragonos session-host --dragon`. After you replace a Claude token, restart the unit that uses it.

### Claude home

The Claude home is a private git repo (`claude_home.repo`) holding `memory/` (the laptop's memory folder), `map/CLAUDE.md` (the projects root map), `skills/` (your user skill folders; `claude_home.skills`, default every folder under `~/.claude/skills` except `synced`), `plugins.txt`, `box/settings.json`, `box/CLAUDE.header.md` and `conflicts/`. `dragonos claude-home init [--root <dir>] [--dest <dir>]` writes the layout from the laptop's live files into the clone folder (`claude_home.path`, default `~/.dragonos/claude-home`) and never pushes; `dragonos claude-home sync` runs one cycle; `dragonos claude-home status` prints the clone, head, last pull and push and conflicts.

- **Laptop:** a two-way copy between the live files and the clone (by content hash; never a junction), on a 10-minute timer (`claude_home.timer_minutes`) and at session ends. Sync stays off until your first push, so nothing unreviewed is committed. Laptop sessions outside the root use the root's memory through the CLI's memory-folder setting.
- **Box:** the clone is linked into the uid's `~/.claude` (skills, settings), `projects/CLAUDE.md` is generated as header plus map, and every box session shares the one memory folder. A pull runs before a session's first turn (skipped when under 60 s old); a push at a session's end and every 10 minutes while the pinned session is live.
- **Direction:** memory goes both ways with no card. The map, skills, `plugins.txt` and `box/*` are laptop-authored: a box session's edit to one is set aside, the clone is restored, and a **home-change** card ("Skill change from session <name>: accept?") shows the diff per file; accept commits and pushes from the box, decline drops it. The pinned session's home-change card comes at the 10-minute push.
- **What you see is what the card commits:** a home-change card shows the exact diff that accepting it commits, from the base the clone had when the edit was set aside; the card is frozen until you answer it. The card covers the edits the sync sets aside, not a push a box session makes itself (see Known limits). A cut diff (too large to show whole) or a binary file offers Decline only. Box sessions have two Claude home clones (one per uid, label `box-dragon` for the pinned session), each on its own timer.
- **Sheet figures:** the new-session sheet shows the box's free-memory figure and last pull; the laptop sends no free figure (its pull time only).
- **Hand edits on the laptop:** an edit you make by hand in the laptop Claude home clone to `plugins.txt`, `box/settings.json` or another laptop-authored file is set aside, not synced, and shown the same way; commit it by hand if you want it kept.
- **Conflicts:** last writer wins per file; the other version is kept as `conflicts/<path>.<host>.<time>` and a desk line shows ("memory: 1 conflict kept", also in `dragonos status`). A failed pull or push never blocks a session; git calls time out after 30 s. A commit that stages a file matching the leak patterns (tokens, `.cred`) is refused.

### Known limits of sessions and the git gate

- **The hook and the git/gh gate are advisory.** The hook reads the text of a command, and the gate is a pair of shims in front of `git` and `gh`. A script, a library, a git hook or any other program that reaches git or GitHub without going through them gets no card. The boundary is the operating system user, the rights of the token you give it and the rulesets on your GitHub repositories. Set those up first.
- **Laptop sessions run as you.** The narrow sessions token is a default for laptop sessions, and does not keep them away from your own login. Laptop item lanes keep your login. On Windows, programs that start git directly are not gated.
- **Sessions that share one user share its secrets.** They can read each other's tokens and add proposals to each other's record card (capped at 200 per kind; the card shows the source). Give each its own user if that matters.
- **Push measurement.** A push is measured with a dry run before its card, and commands set in the repo's git config run during that dry run. The real push can differ if the remote moved in between; a push that measures differently needs a new card.
- **The card's effect line** is written by the shim in the session's own process, so read it as the session's claim.
- **gh aliases and extensions.** An unknown first word asks (an installed extension or an alias); a new gh built-in needs a `_GH_KNOWN` row.
- **`cd` is not tracked across calls.** A `cd ..` in one call, then relative paths in the next, pass the hook.
- **Start-up.** On Windows a git or gh call through the shim takes about 0.25 s longer than git alone (261 ms vs 40 ms for `git status`).
- A box session shows **idle at once** after Start; your first message waits for the host to be ready.
- A laptop session started on a laptop with no `sessions.laptop_root` and a relative folder fails one poll later, not at once, when serve is on the box.
- Two box sessions editing the Claude home at the same time may put the home-change card on the wrong session; the diff is still right.
- The first install on the box keeps a hand-made `projects/CLAUDE.md` and asks with a home-change card instead of overwriting it.
- The pinned session's store writes need the lease. Serve keeps its host's lease across its own restart (`<store>/sessions/dragon-lease.json`). If the holder was silent 90 s or more, the first process of that uid that polls takes it, and the real host logs 403 "lease". The phone's strip for the pinned session says **offline** when no host has polled for 90 s (`/api/status` `dragon`), but a stray poller of that uid keeps it looking online while your message stays at "sending…"; restarting its unit ends a stray child, and the host takes the lease back after 90 s of silence.
- The sessions token can still push to the Claude home repo, and memory paths are two-way. Since v0.13.2 the laptop copies a pulled laptop-authored change (skills, the map) into its live files only when serve recorded its blob as accepted (`<store>/claude-home/accepted.jsonl`, served to the laptop and box session host tokens, not the pinned session's, at `GET /api/claude-home/accepted`) or the commit is one of the laptop sync's own (`claude-home-own.txt` in the lanes home); any other is kept as `conflicts/<path>.unaccepted.<time>`, the laptop's file stays and goes back to the repo, and the desk says `memory: 1 unaccepted change kept`. A laptop-authored change pushed by hand from another machine is treated the same way until it is committed on the laptop.
- Laptop transcripts are hidden from box sessions: the sessions token gets 403, so a box session cannot quote a laptop session.
- A store call by the pinned session fails with 403 for one turn when its host misses serve's first reply; resending the message recovers.
- A record or home-change card raised on an already closed session arrives with no live frame; the page picks it up on its next Needs-you read.

## Orchestrator

The orchestrator is one long-lived Claude Code session per store, run as a lane with no item (lane id `orchestrator`). `dragonos serve` sends it a tick every `tick_minutes`. On each tick it:

1. imports the decision queues;
2. gives each item that waits for you and has no recommendation one recommended option, with a sentence of why;
3. reads each project's pickup doc and files a task (id `ORC-<n>`) for each line of its Next list that is not filed yet;
4. closes small finished items and files a done-check for the rest;
5. writes the brief when it is due;
6. ends with one line: `Tick: filed F, recommended R, closed C, done-checks D, notes N, brief yes|no.`

### Tools and what they refuse

The orchestrator can change the store only through the desk's own tools, which run inside `dragonos serve`: `list_items`, `get_item`, `list_projects`, `read_pickup`, `import_queues`, `file_item`, `recommend`, `transition`, `done_check`, `note` and `render_brief`. Its session is confined. It has no built-in tools (`tools: []`): it cannot read or write files or run commands, only call the dragonos tools. It loads settings from its own directory only (`setting_sources: project`), so your user-level plugins, hooks and permission rules do not reach it. Its only MCP server is `dragonos`: other MCP config and the claude.ai connectors are switched off. It runs in the default permission mode, and the desk's permission callback denies every call outside the dragonos tools. It cannot ask you questions. No tool sends mail, pushes, merges or pays. Every change it makes is in the ledger as `by: orchestrator`. The tools refuse to:

- drop an item;
- close or move an item that waits for you (one from a decision queue, or one with options and no answer). It can only recommend;
- close a proposal, an approval or a major item. These get a done-check item that you confirm;
- recommend anything except one of the item's own options (it adds options only to an item that has none);
- mark a filed item major unless it quotes a line found word for word in the project's pickup doc;
- file a second open item with the same title in the same project, or a second item with the same pickup line, even after the first was done or dropped.

### Pause and Tick now

After `idle_ticks` ticks in a row that changed nothing, the orchestrator pauses. It also pauses after three failed ticks in a row (the session would not start or resume, a send failed, the response stream broke or ended mid-tick, or the turn ended in an error); the reason reads `3 failed ticks: <error>`, in the ledger and in the desk header. A resume that fails drops the old session, so the next tick starts a fresh one; so does a resumed session whose stream dies before it says anything (`resume failed on the stream: session forgotten`). It wakes when you answer an item, start a lane, send or reply to one, press **Tick now** in the desk header, or when the brief comes due. The header shows its state, the time of the last tick and the time to the next one. Hover over it to see the last `Tick:` line. A tick never starts while the orchestrator is in the middle of a turn.

### Brief

Once a day, from `brief_hour` local time, the orchestrator writes `briefs/<YYYY-MM-DD>.md` in the store, named by the local date. It has four sections (NEEDS YOU, DONE in the last 24 hours, WATCHING, LANES) and an optional note from the orchestrator. DONE lists items closed in the 24 hours before the brief is written. If a tick was told the brief is due and the orchestrator did not write it (or the tick failed), the desk writes it without a note and logs `brief written by dragonos (fallback)`. The desk shows the latest brief in its Brief band. `dragonos brief` writes the same file without a session.

### Config

- `orchestrator` turns it on or off (default `true` when the key is missing; `dragonos init` writes `false` in a new config, so set it to `true` to start ticking). `dragonos serve` prints its settings, or `orchestrator: off`.
- `tick_minutes`: minutes between ticks (default 20).
- `brief_hour`: local hour from which the day's brief is due (default 7).
- `idle_ticks`: ticks in a row that change nothing before it pauses (default 3).
- `tick_ceiling`: ticks per local day (default 48). A tick over the ceiling is skipped and logged in the ledger, once a day. A tick that needs a start when `daily_starts` is spent is skipped and logged the same way.
- `fetch_timeout`: seconds an adapter's `fetch` may run on an import pass before it counts as failed (default 60). Must be a positive integer.
- `timezone` (optional, default `""` = the host's local time): an IANA zone such as `Europe/Berlin`. One process clock reads it, so the brief hour and the brief's date, the tick and daily-start counts, the backup name and quiet hours all use the same zone. The zone must be one the host knows (Linux ships the database; on Windows `pip install tzdata`); an unknown one stops the config from loading with `timezone: unknown zone '<name>'`.
- `quiet_hours` (optional, default `""`): a local window `"HH:MM-HH:MM"` (wrapping midnight when the start is later) with no phone push except for major items. The TV's spoken arrival lines use it too when `voice.quiet_hours` is `""`; a set `voice.quiet_hours` wins for voice.
- `public_url` (optional, default `""`): the `https://<host>[:port]` address the phone opens, with no path, query or fragment (one trailing `/` is dropped). Push notifications link to it.
- `push_subject` (optional, default `mailto:dragonos@localhost`): the contact in the Web Push VAPID claim; must start with `mailto:` or `https://`.
- `brief_card` (optional, default `false`): `true` files the day's brief as one **Morning brief** card at `brief_hour`. See Morning brief card.
- `brief_publish` (optional, default off): a mapping with `repo_path` (a dedicated clone), `branch` and `path` (a folder inside that repo, relative, no `..`). With all three set, each day's brief is also written as a redacted copy to `<repo_path>/<path>/<date>.md`, committed and pushed to `branch`. A missing, empty or unknown key stops the config from loading, with a message that names `brief_publish`. See Publishing the brief.
- `lanes_dir` (optional, default `<repos_dir>/_lanes` when `repos_dir` is set, otherwise `<config folder>/lanes`): the folder holding each lane's worktree, `<lanes_dir>/<slug>/<item-id>`.
- `rubric_retries` (optional, default `1`; `0` = off): the extra turns a lane that stops with rubric criteria still open gets to grade them. See [Outcome rubric](#outcome-rubric).
- `usage_ceiling_day` (optional, default `0` = off): the host default for a daily usage ceiling per project, in usage (API-equivalent) USD. A project's own value (`dragonos projects set-usage-ceiling <slug> <usd|unset>`; `0` = off) wins over it. See [Usage ceiling](#usage-ceiling).
- Owner surface keys (all optional; the defaults are generic, nothing about one person's products is built in):
  - `capability_words`: the closed list of capability words (default `[browser, desktop]`). `capabilities` on this host, the Needs chips on the desk and the orchestrator's `set_needs` all use it. A word is lowercase letters, digits and `-`.
  - `needs_rules`: for each capability word, regexes over an item's text; a match gives the item that need (a word must be in `capability_words`).
  - `card_classes`: a list of `{class, words}` that name a card's class from its text, first match wins (a class a voice answer may approve cannot be listed).
  - `queue_places`, `pickup_names`, `skip_names`: where `decision-queue.md` files and pickup docs are looked for and which folders the project scan skips (defaults `decision-queue.md` / `ops/decision-queue.md`; `docs/status.md`, `STATUS.md`, `NEXT.md` and the like; `Archive`, `node_modules`, `.git`, `_wt`).

  `dragonos status` prints `surface: config (<n> capability words, <m> card classes)` when any of these is set, `surface: defaults` otherwise. **A new owner laptop needs the owner surface block in `config.yml` before `dragonos init`**: `init` writes a `capabilities` list that must be words of `capability_words`, and a laptop whose file lacks the block would be held to the two generic words. Add the block first, then init.

### Publishing the brief

With `brief_publish` set, `dragonos serve` publishes the newest `briefs/*.md` on its next store tick, whether the orchestrator or `dragonos brief` wrote it:

```yaml
brief_publish:
  repo_path: /path/to/publish-clone   # a clone used for nothing else, checked out on branch
  branch: brief
  path: briefs
```

- **The copy is redacted.** It is rendered again from the store, never copied from the file. Items of private projects (a project whose `CLAUDE.md` says "never published") are left out; items with no project stay. It carries ids, projects, states, titles cut at 90 characters and the recommended label, never bodies or the orchestrator's note. LANES lists item id and state only, with no host or device names.
- **Delivery.** The copy is committed and pushed at once in that clone, apart from the queue clones and their push cycle. It counts as published only when the branch's upstream holds the commit: a clone with no remote is refused, and a branch with no upstream yet is pushed with `-u`. Each git call in that clone gets 30 s. A failure is logged once and retried after 60 s, then after twice the previous wait for each further failure, up to 30 minutes; a success or a new brief starts over at 60 s.
- **Status.** `/api/status` carries `brief_publish`, `brief: published <date>` or `brief: unpublished since <date>` (null when off). After a restart the newest brief is rendered and published again from the store as it is then.

### Morning brief card

With `brief_card: true` (v0.14.1), `dragonos serve` delivers the brief as one card a day. From `brief_hour` local time it writes today's `briefs/<date>.md` itself when nothing has yet (no model, like `dragonos brief`; a brief published by `brief_publish` then goes out on the same tick), and files one card: source `brief`, id `MB-<n>`, title `Morning brief · <n> need you`, one option **Seen**. Its first line counts the sections (`3 need you · 2 done in 24 h · 1 watching · Dragon did 4`), then the brief's sections follow. When the waker's ledger clone exists (`waker.ledger_dir`), a last section **Dragon did (24 h)** lists its `LEDGER.md` lines stamped in the 24 hours before the card (at most 15, newest last; `- nothing` when none). Pushes follow the usual rule, so with quiet hours ending at `brief_hour` the card is the morning's first push.

- **One card.** Filing today's card closes any earlier live one (`done`, by dragonos, "replaced by the <date> brief"). A brief rewritten later that day refreshes today's card while it is unanswered; once answered it is not filed again that day.
- **Never in itself.** The brief and its published copy leave brief cards out, and the waker's precheck ignores them, so the card wakes no triage.
- The body is cut at 6000 characters (the full brief stays on the desk's Brief band and `/api/brief`).

The orchestrator has its own slot. It does not count against `max_lanes` and it never stops for being idle.

### The playbook

On the first run the desk writes `<store>/orchestrator/CLAUDE.md`, the playbook the orchestrator follows, and runs the session in that directory. Edit the file to tune the orchestrator. The desk never overwrites an edited playbook on its own. The playbook is a versioned file (the packaged skill, `PLAYBOOK_VERSION` 2 in v0.12.0); `dragonos playbook status` prints `current`, `behind (v1 -> v2)` (an untouched older version) or `edited` (you changed it), and `dragonos playbook upgrade` rewrites a `behind` file. An `edited` file is left alone: upgrade writes the new text beside it as `CLAUDE.md.new` to merge by hand, or `dragonos playbook upgrade --replace` overwrites it and keeps the old file as `CLAUDE.md.bak-<date>`. The session reads the playbook at session start. A live session keeps the version it read, so after an edit press **Stop** on the orchestrator lane or restart `dragonos serve` to be sure the next tick uses the new one.

### dragonos tick

`dragonos tick` starts the runner, runs one tick (even when `orchestrator` is off in the config), waits up to 10 minutes and prints the `Tick:` line. It exits 0 when the tick finished. It exits 1 when the tick was skipped (it prints the reason, for example `tick skipped: tick ceiling`), failed or timed out. It refuses to run while a desk answers on the configured host and port (`desk is running on <host>:<port>; use Tick now in the desk`, exit 1), because two runners on one store would race on the orchestrator lane. A desk is a 200 from `/api/status` whose JSON has a `store` key; another program on that port does not count. The probe fails closed: a listener that does not answer within 2 s, or answers with more than 1 MiB, counts as a desk.

### Cost

On a live session a tick is one more turn, not a new start. A start or resume counts against `daily_starts`. That happens on the first tick after `dragonos serve` starts, or after the session ended. One observation: the live test's tick (a fresh start, eleven tool calls) cost about $0.36 notional.

    DRAGONOS_LIVE=1 .venv/Scripts/python -m pytest tests/orchestrator/test_live.py

### Outcome rubric

An item can carry a rubric: one to six criteria, each at most 200 characters, ids `r1..rn`, each `met` (true with evidence: a commit sha, a `file:line` or a command output line), not met, or ungraded. Where it comes from: the orchestrator's `set_rubric` tool (once, before any lane, never on a closed item), a drafted task's `done when` list on the TV, or a recipe's `done_when`. The item lane grades it itself with its `grade_rubric` tool; a lane that stops with criteria still open gets one extra turn to grade them. The card shows the rubric with a mark per line (`✓` met, `✗` not met, `·` ungraded). The orchestrator cannot close an item with open criteria (`done_check` first), and each tick's prompt carries a `Rubric:` line. The grades are the lane's own word: the card shows them, you decide. The card contract is unchanged apart from this one `rubric` block.

### Usage ceiling

A per-project daily ceiling on lane usage, in usage (API-equivalent) USD for the local day (the figure is the SDK's own estimate, not a bill: a subscription login pays nothing per token). It is off by default. Set the host default with `usage_ceiling_day` in `config.yml`, or one project with `dragonos projects set-usage-ceiling <slug> <usd>` (`0` = off, `unset` = the host default). A lane start over the ceiling is refused with the figure on the card. A running lane whose result takes usage to or over the ceiling stops after one wrap-up turn (WIP pushed, the normal stop path) with the note `usage ceiling $X reached`; a permission card still waiting then ends as a deny (`usage stop: denied`), as at the idle stop, since the start an Allow needs would be refused. A result's figure is the session's running total, so each result adds only its increase over the one before. The orchestrator is exempt. `dragonos status` prints one line per project, `usage (API-equivalent) <slug>: $<today> of <ceiling or off>`, even with the ceiling off; a turn that reports no figure shows `unknown` and never trips the ceiling. When a laptop lane host and the box both run a project, the laptop uses the larger of its own and the box's figure.

### Recipes

A recipe is a brief you say often, kept as `<store>/recipes/<slug>.md` (front matter `name`, `say`, optional `project`, `needs`, `done_when`; a body with the slots `{project}` and `{detail}`). On the TV, "new task <say> [detail]" opens the draft already filled in, with its needs and its rubric; it still waits for the confirmation phrase and Start, and a recipe never starts a lane. The detail drops the chosen project's name and one connector before it (with a recipe whose `project` is `my-app`, "new task pr review on my app oldest first" fills `{detail}` with `oldest first`); other words stay. `dragonos recipes list|check` shows and validates them (`check` exits 1 on a problem). The store ships none; `docs/recipes-example.md` has one example.

## Project work runs

Since 0.17.0 the waker (`dragonos wake`, run by a timer) can run one project's own follow-up work when you answer its card, with no triage in between and no laptop session. An example is a project whose cards offer "fix" or "redraw" on a draft drawing. It is a per-project allowlist, `waker.work.projects`; every project not listed keeps work runs off, and the generic, triage-requested work runs (`waker.work.enabled`) stay a separate switch (off).

```yaml
waker:
  work:
    user: dragonos-work                 # required: a separate uid (sudo -n -u), never the waker's own
    sandbox_dir: /var/lib/dragonos-work # in/ (the waker writes), runs/ and home/ (the work uid)
    projects:
      sign-shop:
        prompt: /opt/dragonos-work/prompts/redraw.md   # absolute, root-owned
        sources: [signs]                # items of this source count as the project
        on_answers: [fix, redraw]       # the default
        base: drafts                    # the clone's checked-out branch the result lands on ("" = whatever it is)
        model: opus
        timeout_s: 5400
        paths: [src/signs/*.ts, assets/**]   # repo-relative globs taken back; * one level, ** any
        require: [assets/signs/*.svg]
        links: {tools/node_modules: /opt/dragonos-work/tools/node_modules}
        path_prepend: [/opt/dragonos-work/node/bin]
        verify: [[node, --test, tests/signs.test.ts]]
```

- **Trigger.** Each wake's precheck sees your answer (an owner ledger row, item done). An item of a listed project (or one of its `sources`) answered with an `on_answers` option queues one job, once per answer (`<state>/project-work.json`). The triage is told (`queued` on the change) and a triage work request for that item is skipped. After the wake, at most one queued job runs. `dragonos waker run-project <item>` queues an answered item again and touches the wake flag (`--now` runs it in the shell, with the token in the environment).
- **Where it runs.** The waker makes a detached worktree of the clone at `base` under `<repos_dir>/_waker-work/<item-id>` and writes `git archive` of it to `<sandbox_dir>/in/<item-id>.tar`. The work uid unpacks that into `<sandbox_dir>/runs/<item-id>`: a plain copy, no `.git`, plus the `links`. `claude -p` runs there as the work uid (`sudo -n -H -u`, the token passed by `--preserve-env`, `--setting-sources ""`, no MCP, `dontAsk`; allowed: Read/Edit/Write/Grep/Glob in the copy, `node`, `npm run`, `npm test`, `ls`, `mkdir`; denied: git, gh, push, sudo, curl, wget, npx, npm install, web tools). The uid itself is the sandbox: give it no store, no token file and no git remote, and use a firewall that lets it reach the model API only.
- **What comes back.** After the run every process of the work uid is killed (three passes). The waker reads back only regular files (lstat first and a non-blocking open, so a FIFO or device is refused without blocking; a symlink, a dot path, a file over 4 MB or a real path outside the copy is refused; the walk stops past 200 files or 64 MB) whose path matches `paths` and that differ from its worktree, writes them into its worktree and commits them there itself (`dragonos work <item>: <title>`, author "Dragon waker"). Git never runs in the copy. `require` globs must each match a changed file.
- **Verify, then land.** `verify` commands run as the work uid on a fresh copy of that commit; any non-zero exit stops. The commit is then merged `--no-ff` into the clone's `base` branch, which must be the clone's checked-out branch. Nothing is pushed: the project's adapter pushes its branch as it does for answers, and its next import files the new draft as a fresh card with its images.
- **Permissions.** Every work-uid command runs under `umask 027`; the waker is a member of the work uid's group, so the copies and the tar (0640) are readable by the two uids only.
- **Failures and limits.** A job leaves the queue and counts against the day cap when it starts (a crash or a unit-timeout kill never loops it); any launcher error is one card. Any failure (blocked run, no allowed change, a required file missing, verify, merge, the clone off its base) files one waker card `Work run for <item>: <what>` and keeps the sandbox copy; nothing lands. A usage or credit stop pauses the waker and keeps the job queued. Runs count against `waker.work.max_runs_day` (4) with the generic runs; a run over the cap waits for the next day (one card). A run blocks the wake unit while it lasts (`TimeoutStartSec` 2h45min).
- **Setting it up.** This part is yours to do: the separate user and its firewall rule, the tool folders named in `links` and `path_prepend`, a sudoers rule that lets the waker's user run commands as the work user and as nobody else, and the unit drop-in `deploy/waker/work-runs.conf` (it turns NoNewPrivileges off, which sudo needs, and makes the sandbox writable).

## Desk noise rules

These rules keep old and repeated cards off the desk. Both numbers default to 7 when the keys are absent; 0 turns a rule off.

```yaml
alert_expire_days: 7      # serve drops a needs-owner alert not re-raised this many days; 0 = never
waker:
  card_max_age_days: 7    # serve drops a waker card with no refs unchanged this many days; 0 = never
```

- **One card per question.** A triage card whose `refs` (or, without refs, the item ids in its text) all name questions already waiting on you (an ask or approval, a decision-queue line, a ready PR, all in needs-owner) is refused: the ledger line says `card refused: <ids> already waits on the owner`. A new decision-queue item in needs-owner is not handed to the triage as a new item at all. A reworded card about any of the same `refs` rewrites the live triage card instead of filing a second one (the title hash alone no longer decides). A summary of routine alerts is still filed.
- **Cards nothing can close.** A live waker card with no `refs` that has not changed for `waker.card_max_age_days` is dropped by serve's sweep, by `dragon-waker`, with the ledger note `aged out: no refs and no change in <n> days`. The pause card and a card under investigation never age out. A producer that still has something to say rewrites or refiles its card, which restarts the count.
- **Alerts expire.** A needs-owner alert (box-routine flags, waker summary flags, any flag with `extra.alert` true) whose `updated` has not moved for `alert_expire_days` is dropped by serve's sweep, by `dragonos`, with the ledger note `alert expired: not re-raised in <n> days`. An alert under investigation stays. Nothing is deleted.
- **One cap card.** The waker's "hit its wake cap" card has the key `cap` (it was `cap:<date>`, a new card each day) and is rewritten in place.
- **Checks the token cannot read.** When GitHub refuses a repo's commit status or check runs (403/404), its PRs stay `open` with CI `unknown`, so none reaches needs-owner. The adapter files one Seen-only notice per repo, `GitHub token cannot read checks for <repo>` (key `checks-unreadable:<repo>`), once: never a second one for that repo, whatever you do with the first. The fix is the token's (Checks: read and Commit statuses: read).

## Hubs (off by default)

A hub is one standing Claude Code session per project on a server, driven from the Claude app through Remote Control. This repository has desk features that work beside hubs. Each is one config block that does nothing until you switch it on, apart from the default changes listed under [Known limits (Hubs)](#known-limits-hubs). The systemd units, setup scripts and policy hook that run a hub are not included.

**What has run and what has not.** This repository's own versions of the features below have not been run in production, only against test fixtures.

| Part | What it adds | Switch | Section |
|---|---|---|---|
| Hub hooks | the hub hook `deploy/hooks/dragon-hub-hook.py`: strip events, a local ledger, inbox events in the session's context | installing the hooks | `deploy/README.md` "Hub hooks" |
| Planner | derived project status, Pause, Actionable filter | `planner.enabled` | [Planner](#planner-off-by-default) |
| Proactive | stale notices, unanswered cards on top of the brief, auto-answer, hub events, 5-minute hub PR import | `waker.proactive.enabled`, `hubs.map` | [Proactive](#proactive-off-by-default) |
| Releases | release cards, confirmation file, `ReleaseWatch`, `deploy/release/dragonos-release` | `releases.enabled` | [Releases](#releases-off-by-default) |
| Mail | read-only question cards and the mail brief notice | `mail.enabled` | [Mail](#mail-off-by-default) |
| Roles | Opportunities and Monday cards, hit-rate record, `agents/` link | `roles.enabled`, `roles.agents_sync` | [Roles](#roles-off-by-default) |
| Hub offload | a `hub` device bound to one hub, a card-filing tool, an event when a worker pushes its branch | `hubs.cards.enabled`, `hubs.worker_refs`, `hubs.login_file` | [Hub offload](#hub-offload-off-by-default) |

`dragonos wake --dry-run` and `dragonos waker status` show the proactive rules; `dragonos release card|status` and `dragonos roles [--dry-run]` cover releases and roles. The planner's routes are `GET /api/planner` and `POST /api/projects/<slug>/pause`. The default numbers in these blocks are starting points and have not been tuned in use.

## Proactive (off by default)

The waker can act on a few rules without a model (`dragonos/waker/proactive.py`). Everything here is off until you switch it on.

```yaml
waker:
  proactive:
    enabled: false                # the master switch for everything in this block (and the hub PR import)
    check_at: "06:30"             # local time of the daily check, at most 23:50
    stale_project_days: 7         # 0 = no stale check
    stale_card_days: 5            # 0 = no unanswered-card rule
    auto_answer: false            # answers on your behalf: see below
    hub_event_wakes_per_hour: 2   # rings per hub per rolling hour; 0 = no hub events
    hub_event_wakes_per_day: 12   # rings per hub per local day; 0 = no hub events
hubs:
  import_minutes: 5               # hub repos' PRs are re-read this often; 0 = off
  inbox_dir: /var/lib/dragonos-hubs/inbox   # the default
  retention_days: 30              # event files older than this are deleted; 0 = never
  map:
    demo: {projects: [demo], repos: [owner/demo-app]}
```

- **Stale check.** Once a local day, at the first waker pass from `check_at`, a project the planner calls *stalled* over `stale_project_days`, with no PR opened or pushed in that time either, gets one notice: a flag with the single option Seen, listed but never counted or pushed. One notice per quiet spell (key `stale:<slug>:<last activity>`), whatever you do with it. A live notice closes only when the project's last activity (commit, merge, answered card, PR head) changes; pausing, resuming or a new card on the project leaves it. Seen on it is not activity in the planner.
- **Unanswered cards.** At the daily check, a decision waiting on you for `stale_card_days` (counted from when it last entered needs-owner, or its queue line last changed) is pinned, with the hash and nonce of its line in the queue file: the next brief written for the local today (the 07:00 Morning brief card, `dragonos brief`) puts it first under **ON TOP: UNANSWERED**, once. A brief for another date shows it but does not use up the pin. If the line in the file changes (re-imported or not), the pin is dropped and the timer restarts; a changed line is never answered. GitHub PRs, box-routine alerts, laptop questions and notices are never pinned.
- **Auto-answer** (`auto_answer: true`, a separate switch because it answers on your behalf). At the first daily check on a later date than that brief, a pinned card still unanswered takes the line's proposal only when every one of these holds, read from the line in the queue file itself (the item's source path, its queue id and the nonce from the import; never the card's body, which a note can append to), and only when that line's hash is the one pinned: its own `class:` field is `other` (a missing class holds), its words match no gated class, its `if silent:` is exactly `proposed`, its `proposed:` is not empty, and no field appears twice; the card is not an approval, not major, not card-only, not an alert, and has exactly one recommended option, `yes` (Approve proposed). Everything else holds, every class in `listing`, `release`, `pricing`, `money`, `customer-text`, `customer`, `legal`, `identity`, `config` included. The answer is recorded by `dragonos`, never as you; the brief's DONE line says "answered by dragonos at expiry (not you)", the ON TOP line says the card "will be answered at the next check if left", and each one files a Seen-only notice. The queue file's resolved line carries the same words. **A self-declared `class: other` is trusted:** whoever writes the queue line decides it, and the keyword table is the only backstop (a money ask worded without money words passes it). Keep `auto_answer` off until every writer of your queue files is trusted.
- **Proactive off changes nothing.** With `waker.proactive.enabled` false, card classes and the queue import behave exactly as in 0.17.0. While it is on, the import also reads a line's `class:` field (it can only make a card stricter), refreshes an open card's title, kind, class and line fields on a re-import, and its class table gains `release`, `customer-text` and more spending words (`config.PROACTIVE_CLASS_WORDS`). The words are merged into whichever table is in force: your own `card_classes` keeps its classes, order and words and only gains the missing ones; it is never replaced.
- **Hub events** (`hubs.map` set). Each waker pass reads its own page of store changes (its cursor is in `<state>/proactive.json`; a pass that fails keeps it, so no event is lost) and writes one file per event into `<inbox_dir>/<hub>/<ts>-<seq6>-<kind>.json` (one line: `kind`, `item`, `title`, `url`, `ts` as ISO-8601; the title clipped, redacted and stripped of control, bidi and zero-width characters; no PR body or mail text). `<ts>` is the write time and `seq6` a per-hub sequence, so name order is write order, a retried event included, as long as the box clock does not step back (a clock step back can sort a later file before an earlier one). Kinds: `card-answered` (you answered or closed a card of the hub's project; a note is not an answer), `card-auto-answered` (dragonos did, at expiry), `pr-opened` (a PR's first head), `pr-updated` (a new head on a known PR, pusher unknown), `ci-failed` (checks `failure` on a head). `worker-pushed` is written only with `hubs.worker_refs` on. `mail-pointer` is reserved and never written yet. Within the caps the waker also writes `<inbox_dir>/<hub>/.ring`; over `hub_event_wakes_per_hour` or `hub_event_wakes_per_day` it still writes the files, does not ring, and records the cap hit in `<state>/hub-wakes.jsonl`. These caps are the hub's own; the waker's 4 an hour and 24 a day triage caps stay, and your own messages never pass through here.
- **Inbox layout.** You create the folders: the root and one `<root>/<hub>` per hub, writable by the waker's user and readable by the user the hub runs as (for example a shared group and mode 2750). The waker never creates or chmods a folder: a missing root or hub folder, or one that is a symlink, is logged and that hub's event skipped (`--dry-run` counts them). The log line names `hub-setup.sh`, a script that is not in this repository. Files are created `O_EXCL|O_NOFOLLOW` at 0640 and never edited. Retention deletes event files older than `retention_days` by age only (the readers' cursors are not visible to the waker), and leftover temporary files older than an hour.
- **5-minute PR import** (`waker.enabled`, `waker.proactive.enabled` and `hubs.map` naming repos, directly or through the GitHub adapter's `project_map`). `dragonos serve` re-reads the hub repos' PRs every `hubs.import_minutes`; other repos, adapters and queue files stay on `import_minutes`. Cost: each read is 2 GitHub calls per repo plus 3 per open PR (one more per repo while the planner is on), so 12 × (2 + 3 × open PRs) calls an hour per hub repo at 5 minutes. A failed hub import (an error, or any repo GitHub refused: 403, 429 and the like) doubles its interval, up to 60 minutes, until one succeeds. It runs on serve's store thread like the full import and is bounded the same way (`fetch_timeout` for the fetch, outside the desk lock), so it can hold the store thread that long, six times as often.
- **Seeing it.** `dragonos wake --dry-run` prints what the rules would do (stale notices, pins and unpins, answers at expiry, holds and why, hub events and whether they would ring or be skipped) and writes nothing. `dragonos waker status` shows the last daily check and each hub's rings this hour and today.

What is detectable today: a PR's first head, a new head on a PR the desk already holds (anyone's push: who pushed is not known), failed checks on a head, and your answers. A pushed branch with no PR is not detectable (the GitHub adapter reads pull requests only), except a worker's branch with `hubs.worker_refs` on (see [Hub offload](#hub-offload-off-by-default)). Release cards (below) are never auto-answered: kind `approval`, class `release` and card-only all hold. Nothing here starts a session or calls a model: what watches `.ring` and starts a hub's turn from its inbox is yours to add. The rules have only run against test fixtures, not a live store.

## Releases (off by default)

A release card asks you to publish one tag of one app, built from GitHub facts or a local clone, confirmed on the sheet, and closed when the app reports the new version. **No model runs anywhere in it.** Everything is off until you switch it on.

```yaml
releases:
  enabled: false                 # the one switch; with it false no release card is filed or answered and no file is written
  owner: your-github-owner       # required when enabled; every app repo must belong to it
  confirm_dir: /var/lib/dragonos/releases   # serve never creates it (see deploy/release/)
  confirm_hours: 4               # life of a confirmation, 1 to 24
  poll_seconds: 60               # first 15 minutes after a confirm, then every 5 minutes
  max_open: 5                    # release cards waiting or in progress
  apps:
    dragonos:
      repo: your-github-owner/dragonos
      platform: box              # box | hosted | packaged | site
      customer_facing: false     # the text flag reads "Owner-facing screens"
      version: {kind: self, src_dir: /opt/dragonos/src}
      version_file: {path: dragonos/__init__.py, pattern: '__version__ = "(.+)"'}
      publish: {commands: [git-tag-push, box-tagged-deploy]}
      customer_paths: [dragonos/desk/web/, tv/]
```

A hosted app's own rollback steps and platform files go in its config (`rollback:`, `flags: {deps: [...]}`); `deploy/config.sample.yml` has a commented example.

- **Build a card.** `dragonos release card --repo <app> --from <last tag> --to <ref> [--tag vX.Y.Z] [--checkout PATH]` (as `dragonos` on the box). With `--checkout` it reads a local clone with git plumbing and no network (PR numbers from merge and squash subjects; CI is not read, so a real card is refused); without it, GitHub GETs only, through the GitHub adapter's `token_file`, at most 60 calls and 45 seconds. The card lists one line per PR (Customer-visible, Internal, Fixes) and a fourth group, **Not from a PR**, then five flags (database, sign-in and permissions, payments, customer-facing text, new dependencies). Flags are path and keyword rules: they read `yes`, `no match` or `unknown: diff not fully read`, never "no" or "safe", and they miss changes outside the listed paths (each detector's docstring lists its misses; keyword rules skip `docs/` and Markdown).
- **Evidence and review** come from one file in the repo at the release commit, `docs/releases/<tag>.md`: front matter `release`, `from`, `reviewed_sha`, `reviewer`, `verdict`, optional `images` (at most 4), then `## Environment`, `## Exercised`, `## Results`, `## Not tested` and `## Review` with `### Read` and `### Would hold back`. The desk checks form and freshness (the reviewed commit is an ancestor and only `docs/releases/` changed since), never truth; the card labels these blocks `written by the hub; not checked by DragonOS`. A missing file or section prints `MISSING` and refuses a real card.
- **Dry run.** `dragonos release card ... --dry-run [--json] [--evidence FILE]` opens no store, writes nothing, and prints the question, why, options, body, the three payloads, the Publish `confirm_text` and digest, the confirmation JSON that would be written (times `<at confirm>`) and every refusal; it exits 3 when a real card would be refused.
- **Answers.** The card is card-only (kind `approval`, class `release`): the TV is refused, the desk and the phone confirm the digest. Publish moves it to `in-progress` and, for an app with `publish.commands`, writes `<confirm_dir>/<repo>/<tag>.json` (atomically, 0644); if the write fails the card goes back to you and the answer is 409. Hold closes it. Ask for changes needs a note (the answer box) and closes it; the hub reads the note. Stored cards and the orchestrator ignore release items; `release` is a reserved adapter source; a hub may not be named `owner`.
- **Close.** While on, serve's sync cycle runs `ReleaseWatch`: it reads the version the app reports (`self`: this desk's version and source commit; `http`: a JSON address from config only, https, 10 s, 64 KiB, no redirects; `manual`: a second card asks "Is <app> <tag> live?"). A match closes the card and removes the confirmation; a different commit, the box wrapper's failed result or the time running out drops it and files one failure card; a network error is never a failure. A confirmed Publish is also a `release-confirmed` hub event for the repo's hub.
- **Guards.** A release card lives in the store row only: it is never projected to `items/<id>.md`, and an item file never becomes one (nor a decision-queue, TV, orchestrator or lane item). `--from` must be the latest `vX.Y.Z` tag on main and `--main` the configured main, or the card is refused with the fix. Switching `releases.enabled` off removes every confirmation file when serve starts. A card left in progress with no confirmation recorded goes back to you after 15 minutes.
- **Box publish.** You run the tag push and `sudo dragonos-release --tag <tag>` after confirming; `deploy/release/` holds the wrapper (with `--dry-run`) and the serve drop-in. The wrapper calls an installer script that you supply. Nothing is installed by this repo.

Not built: the release folders and drop-in are yours to install, an app polled over `http` has to report its version at an address you configure, and a 4-part version number does not fit the `vX.Y.Z` tag form.

## Mail (off by default)

The desk can show the questions and the mail brief of a nightly Gmail routine, read from a local clone of the repository that routine writes to. The routine is not part of this repository; the file formats it must follow are the ones checked by `dragonos/adapters/gmail_check_queue.py` and `dragonos/adapters/gmail_check_brief.py`. Nothing is read and nothing is filed until you switch it on:

```yaml
mail:
  enabled: false                       # the switch
  repo_dir: /srv/dragonos/repos/mail-routine   # required when enabled: the clone (read only; no git calls;
                                       # symlinks, and files reached through one out of the clone, are never read)
  project: mail-routine            # the project slug the question cards carry; set it, the default is not useful to you
  queue_path: gmail/decision-queue.md  # must be under gmail/
  rules_path: gmail/rules.md           # one file, no glob; OPEN QUESTIONS: an Open line not listed there is skipped
  brief_glob: logs/gmail/brief-*.json  # only brief-YYYY-MM-DD.json counts; .invalid.json never does
```

Both parts run with every import (`dragonos import`, and serve's `import_minutes` timer, which pulls the clone first when it sits under `repos_dir` and `git_commit` is on). Each prints one line (`mail queue: new 1 updated 0 closed 0`, `mail brief: ...`); every skipped line or brief is an `error: mail: ...` line, shown as an import error on `/api/status`. These lines give the file, a line number and a fixed reason; they never repeat text from the file.

**Switching it off** (`mail.enabled: false`, or the block removed) closes every open mail card and notice at the next import (`dropped`, ledger note `mail import is off`). Switching it on again re-opens a question whose line is still open and the newest brief's notice; only your **Seen** on a notice is final. Mail items are row-only (like laptop questions): they never get an `items/<id>.md` file, so nothing of them is committed with the store.

- **Questions (`gmail/decision-queue.md`).** Each `G-n` line becomes a card (source `gmail-queue`, id `G-n@<hash>`, class `other`) with exactly **Archive**, **Keep**, **Always archive sender** and **Remind**, the line's `proposed:` recommended. The one-letter `G` prefix is accepted for this file only; the file is not one of `queue_places`. The class comes only from the `class:` field and the item text never sets a class, an option, a deadline or an action. Lines are checked with the rules in `dragonos/adapters/gmail_check_queue.py`: a line that fails (140-character cap, a `·` or a field-like word in the text, control or bidi characters, a bad field) is skipped and reported, and so is a second Open line for one `G-n` and, with `rules.md` present, an Open line whose `G-n` or nonce is not in its OPEN QUESTIONS. Such a line files no card and changes none; an open card for that `G-n` stays as it was (not dropped) until `rules.md` agrees, since `rules.md` can lag the queue file by a commit. The why line shows `by:` and `if silent:`. A `## Resolved` line closes the card; a new Open line for a closed `G-n` (a reminder's re-ask) re-opens it. A card whose line leaves the file, or is now skipped, is dropped (a file without its `## Open` heading drops nothing and is reported) with the note `line gone from the queue file` or `line skipped by the checker`, and re-opens when a good line comes back. In `proposed: always archive <sender>`, and in the line the card keeps under Details, the desk strips control, bidi and zero-width characters and skips a line whose sender is over 254 characters.
- **Read-only.** The desk never writes the queue file. The card shows its options but they are disabled, and an answer from any surface, a phone or desk list hold and **Later** included, is refused (409 `read-only`), and the phone offers no Later swipe on it. There is no way back from a card to the routine yet, so the card says to reply to the decision email with its nonce.
- **Mail brief (`logs/gmail/brief-<date>.json`).** The newest brief that passes the rules in `dragonos/adapters/gmail_check_brief.py` becomes one notice beside the Morning brief: source `mail-brief`, id `MAIL-<date>` (one key per date, filed inside one store write, so `dragonos import` beside serve never files two), one option **Seen**. Like every notice it is never pushed, never counted and never on the TV. Opened on the phone or the desk it shows Needs you, News (grouped by topic), Offers, Receipts / orders / travel and Archived unread, each row with its Gmail links; the first five stories and offers show and the rest fold, as the brief's `shown` flags say. A brief that fails the checker, or is dated more than one day after the local today (config `timezone`; one day of slack because the brief may be stamped in UTC), is skipped with an error line. A newer brief closes the older live notice, which then shows only its title, counts and Details text; Seen is final; enabling the import on a long history files only the newest brief. Rows keep the brief's stable item ids.
- **Links.** An item may carry `extra.links` (`[{label, url}]`, at most 4). Only `https://mail.google.com/mail/u/0/#all/<hex thread id>` and `https://mail.google.com/mail/u/0/#search/<query encoded once>` ever render, checked as a full match on the server (`dragonos/maillinks.py`, in `card_for` and the `/api/items` row) and again in `card.js`, which builds each `<a target="_blank" rel="noopener noreferrer">` with `createElement` and `textContent`. Other hosts and lookalikes, user info, `http`, `javascript:`, other accounts (`u/1`) and anything else are dropped. Links never reach the TV or a push.
- **Mail text is untrusted.** Titles, stories and offers are summaries of mail written by strangers. They are shown as plain text, only to the owner's phone and desk sessions, and kept out of the read paths agents have in the desk today: the orchestrator's item tools, the lane and session read tools (here and through `/api/items` for a lane or session host), the waker's pre-check and `NOW.md` (id only), investigate, the pinned session's `answer_card` (mail items are never among its open cards), and lanes (a mail item never gets a lane, here or on a remote host, and its text never picks a host). The TV never shows them: its queue leaves them out, and `/api/items` answers a TV session (whose regular layout embeds the desk page) without them. The Morning brief leaves mail items out, and the waker never pins a question card. These are the paths that exist now; a new agent-facing read path has to apply `maillinks.is_mail_source` too.

Not built yet: counting the brief lines you open, a "less like this" control per section, and "summarize less / more" buttons.

Not verified:

- Whether a Gmail thread link opens the thread in the Android Gmail app or only in the browser.
- It has only run against fixtures and test queues, not a live night's files.

## Roles (off by default)

You define the role agents (growth officer, CTO, auditor, reviewers) in the `agents/` folder of your Claude home repo; no definitions ship here. The desk links that folder where Claude Code finds it, turns the growth officer's and the CTO's saved replies into one weekly **Opportunities** card per hub, turns the auditor's saved reply into one weekly **Monday** card, and keeps the **hit-rate record** the auditor reads. The reply formats are the ones `dragonos/roles/contracts.py` checks. Nothing is read, filed, linked or written until you switch it on:

```yaml
roles:
  enabled: false                 # the cards and the hit-rate record
  agents_sync: false             # the ~/.claude/agents link on the box (one way: repo to machine)
  hubs_dir: /home/sessions/.dragonos/hubs          # <hub>/roles/<growth-officer|cto>/<filed>-r<run>.json
  monday_dir: /home/auditor/.dragonos/auditor/monday   # <filed>-r<run>.json (the auditor's own account)
  state_dir: /var/lib/dragonos-hubs/roles          # the default; hit-rate.json is written here
  businesses:                    # text rules per business (your own product words; none are built in)
    <business>:
      hubs: [<hub>]              # this hub keeps the rules even when a reply says business: null
      words: [<word>, ...]       # refused as whole words, any case
      patterns: ['<regex>']      # refused when found
```

`enabled` needs `hubs_dir`, `monday_dir` or both, and `businesses`. `businesses: {}` turns every business text check (refused words and patterns) off for every hub; the money rule (no price or money figure) applies to every reply and Monday line whatever `businesses` says. Only the folders of hubs listed in `hubs.map` are read; any other folder under `hubs_dir` is skipped and counted in one error line that never names it. Without the block a saved config round-trips byte for byte. The paths are examples; serve's uid must be able to read both folders (group-readable, like the hub inbox), and `state_dir` must exist (the desk never makes it; the auditor's account reads it).

**Agents sync** (`agents_sync`). `agents/` flows **one way**, from the Claude home repo to each machine; it is never collected from any machine. Whatever the switch says, every Claude home sync (box and laptop) guards it (`boxlinks.GUARDED`): at each cycle, and on the box's timer even with no session live, every path under the clone's `agents/` is put back to HEAD, index included (a staged edit, a line-end-only difference, untracked and ignored files such as `__pycache__`, a symlink, a FIFO, or the folder replaced by a link), and a copy of each changed regular file goes to the clone's `.git/dragonos-guarded/` (never in the tree, never committed). A staged held path never rides along in a commit. A cycle runs only on the branch the clone syncs (recorded at its first good cycle, else the remote's default branch): on any other branch (a session's `git checkout -b`) nothing is committed or pushed, `agents/` is put back to the synced branch's version, a fixed line becomes a notice, and the error suggests switching back. When a local commit since the last pull touched `agents/` (even one undone again by a revert), the local commits are folded into one whose `agents/` is upstream's, so neither the change nor its text is pushed; memory and the rest still sync, and the working tree gets upstream's `agents/` back. In a rebase conflict under `agents/` upstream's version always wins. `skip-worktree` and `assume-unchanged` bits on `agents/` paths are cleared before each check. Copies under `.git/dragonos-guarded/` are pruned after 30 days. A box session's edit is first collected into a home-change card titled "Agent definition change from session ...", which offers **Decline** only (an agents file has no Accept, and accepting one through the API commits nothing). The laptop has no `agents` area: its own `~/.claude/agents` is never read into the clone. With the switch on, the box links `~/.claude/agents -> <clone>/agents` beside the skills link; a real folder there is moved aside (`agents.pre-dragonos`, then `.1`, `.2`, ...) and linked again every time. Each undo and each relink is a fixed line to serve, which files one notice per kind, host and day (Seen only, never pushed). Between two checks (a session's cycle, or the box timer every `claude_home.timer_minutes`) an edit under `<clone>/agents/` is live for the roles, so do not rely on this check alone: file permissions and managed settings are the boundary. Switching the link off later leaves it in place. An auditor that runs on its own account needs its definition under its own `~/.claude/agents/`; the desk does not set that up. `claude-home init` does not copy `~/.claude/agents/` into the clone.

**Opportunities card.** Each import (`dragonos import`, serve's import timer) reads the replies filed in the last 14 days and not after the local today. Each must pass the `hubs.role-proposals/1` rules (`dragonos/roles/contracts.py`) and match its folder and name. The text rules per business (its hubs, refused words and patterns) come from `roles.businesses`. They fail closed: a reply naming a business that has no rules there is skipped with a line naming the fix, and with `businesses` unset nothing is read (a config error while enabled). A hub is a business hub only when `roles.businesses` lists it. At most 50 files are read per pass in each folder (a hub's role folder, the Monday folder), the newest; one file that cannot be checked, whatever the error, is one line naming its path and the rest go on. A file that fails or does not match, a symlink (a symlinked `roles` or role folder on the way too), anything but a regular file (read without following links or blocking) or a file over 256 KB is skipped with an `error: roles: ...` line that names the file and a fixed reason, never its text. When a hub has no card this ISO week and has proposals that have not expired and were never posted or dropped before (same id, or same role, title and trigger ref), the desk files **one** card, id `OPP-<hub>-<week>`: at most **3** proposals, ranked by each role's rank, growth officer before CTO, oldest reply first, one idea once (the same role, title and trigger ref in two replies is posted, answered and counted once); the rest are **dropped by the cap** and never come back. Each proposal shows its rank, title, role, effort, class, expiry, trigger (kind, ref, evidence), what you must approve, and its text; each has **Accept n**, **Decline n** and **Later n**. Proposals that arrive after the week's card wait for the next week's card while they last. The card must pass `hubs.opportunities-card/1` and the no-repost check before it is filed.

**Answers** (Opportunities and Monday). Both cards are class `config` and recommend no option, so they are card-only (the confirm step on the phone or the desk; refused on the TV and by voice) and the proactive waker's auto-answer can never take one (it only takes a decision-queue line of class `other` with a recommended **Approve proposed**; role cards are also never pinned). Each answer is one line: the card stays waiting while any line is open and closes with the last. **Accept** and **Decline** are recorded; **Later** sets the proposal aside (its Accept and Decline stay). A proposal not accepted or declined by its `expires` date (filed + **14 days**) is recorded `expired` at the next import and leaves the card; it is never re-posted. No adapter hook, lane, orchestrator note or push follows a role answer, and with `roles.enabled` false every answer is refused (409, `roles are off`).

**Hit-rate record.** After each answer and each import the desk rebuilds `state_dir/hit-rate.json` (`hubs.hit-rate/1`) from the store: per role, each proposal accepted, declined, expired or dropped by the cap, oldest first, checked against the vendored rules, written atomically with mode 0644. The file is merged with the one already there and never shrinks (it reads its own record files up to 64 MB; one that exists but cannot be read as its own kind is never written over: nothing is written, the line says why and one notice per file and day is filed), and `state_dir/posted.json` (`dragonos.roles-posted/1`) keeps every proposal id and idea ever posted or dropped: role items are row-only, so a store rebuilt from its files has none, and neither the record nor the never-re-posted rule depends on them. A card that fails to build or file is a problem line and the rest of the pass, the record included, still runs. A write that fails (no folder) is an `error: roles: ...` line and a `failed:` note in the answer's reply; the answer stands and the next import writes the file. When a role reaches **10 declines in a row** (expiries and cap drops neither count nor break the streak; an acceptance ends it) the desk files one notice per streak (`ROLE-STREAK-<role>-<id>`, Seen only, never pushed). It proposes nothing: the auditor's Monday card carries the role-brief line.

**Monday card.** Each import reads `monday_dir` (`<filed>-r<run>.json`; a `monday-` prefix is accepted too), only files of the last 14 days. A reply must pass `hubs.monday-card/1` on its own, with whole-number `hit_rate` counts and `inputs_missing` a list of text; a hit rate that differs from the record now (you answered after the auditor ran) is a `roles:` note, not a skip. Per week the latest `(filed, run)` is the card; only the newest week up to today is filed, **one per week** (`MON-<week>`). A later run the same week replaces the lines while none is answered; a newer week's card closes an older live one. Each line shows its kind, class, hub, text, evidence and what happens if approved, with **Approve n** and **Decline n**. Answers are recorded only, in the store and in `state_dir/monday-answers.json` (`dragonos.monday-answers/1`) for the auditor's next run: no agent acts on them, and every rule change stays owner-applied. A card with no lines is a notice (Seen).

**Role text is untrusted**, like mail: the agents read ledgers, mail pointers and PR text. Titles, proposals, evidence and lines are shown as plain text (control, bidi, zero-width and separator characters removed; nothing is parsed from them), only to the owner's phone and desk. The role sources (`roles-opportunities`, `roles-monday`, `roles-notice`) are in `maillinks.UNTRUSTED_SOURCES`, so every path that keeps mail away from agents keeps them away too: the orchestrator's item tools, the lane and session read tools, lanes, investigate, the waker's pre-check and `NOW.md`, the pinned session's `answer_card`, the TV, the Morning brief and the store's `items/*.md` files. The sources are reserved for adapters. Mail's switch-off never touches role cards.

**Dry run.** `dragonos roles --dry-run [--hubs-dir D] [--monday-dir D] [--today YYYY-MM-DD] [--json]` reads the folders (default: the config's), opens no store and writes nothing, and prints the cards a first pass would file, `opportunities cards: N`, `monday cards: N` and every skipped file; it works with roles off and exits 3 when a file was skipped. Without a store it cannot see cards already filed. `dragonos roles` prints the block and the record's counts. As a check, over the auditor fixture (`tests/fixtures/roles/auditor/`), `dragonos roles --dry-run --monday-dir tests/fixtures/roles/auditor --today 2026-11-30` prints `monday cards: 1`, and the import files exactly one Monday card (`tests/roles/test_roles_cards.py`).

Not verified:

- This repository's version has only read fixtures.
- The folder permissions between the sessions account, the auditor's account and serve's uid; no setup script here creates `state_dir`.
- The `agents` link has run only in tests (temp clones). `/agents` in a session on the box is the live check.
- A hub that writes its own `opportunities/<week>.json` is not read: the desk builds the card from the replies.
- The Opportunities card's nine buttons (six show, the rest under "more options") have not been tried on a real phone.

## Hub offload (off by default)

Three switches, each off by default; an absent key is never written back, so a config without them round-trips byte
for byte:

    hubs:
      cards: {enabled: false, per_hour: 6, per_day: 20, max_open: 10}   # the hub card routes
      worker_refs: false                                                 # the worker-pushed event
      login_file: null                                                   # e.g. /var/lib/dragonos-hubs/login.json

**The hub token.** `dragonos device add demo-hub --kind hub --hub demo` mints a `hub` device bound to one hub slug
(`--hub` is required for kind `hub` and refused for every other kind). It replaces the hub's `hook` device: it posts
the hub hook's strip events (`POST /api/live-sessions`, a row changes only for the device that set it) and reaches
the hub's own cards, and nothing else: every other route (items, answers, images, events, sessions, lanes, planner,
push, `/api/dragon/*`, host routes, `/v1`) is 403 `not allowed for hub`, and it cannot open a page session. Its
projects are read from `hubs.map.<hub>.projects` at each request, so the scope follows the config; a hub that is not
mapped, or has no project, is 403. Hubs that share one user can read each other's token files, so the token says who
filed a card but does not isolate the hubs. Give each hub its own user if that matters.

**Hub cards** (`hubs.cards.enabled`; off, the three routes answer 404):

- The body of a POST is read outside the desk lock with a 5 s socket timeout (408), so a stalled hub never holds
  up the desk.
- `POST /api/hub/cards` files one card for one of the hub's own projects: `{question, why, body, class, options:
  [{id, label, description}], recommended, project, key}` (`project` may be left out when the hub has one). 201
  `{id}` (`HUB-<hub>.<key>`: no slug or key holds a dot, so two hubs' ids never collide); the same key again is 200
  `{id, existing: true}`, and 409 `id taken` when that id is not this hub's card. Any other field is 400. Limits:
  8 KiB (413); question 90, why 140, body 2,000 characters; 2 to 4 options (id `[a-z][a-z0-9-]{0,23}`, label 24,
  description 100); key `[a-z0-9][a-z0-9-]{0,39}`. A field over its limit is 400 naming it: nothing is cut. Control,
  format (bidi, zero-width), private-use and separator characters are dropped (newlines kept in the body only); a
  secret or an absolute path is 400 naming the field. 60 calls a minute per token, 6 cards an hour and 20 a local day
  per hub (withdrawn cards count; read from the store, so a restart resets nothing) are 429 with `retry_after_s`;
  more than 10 live cards is 409 `too many open`.
- `GET /api/hub/cards` returns `{open, answered, other_open}`: the hub's own live cards (at most 10: id, class,
  title, age in days, key), its cards answered in the last 7 days (at most 10: id, class, when, and the option, which
  is null for a held class: the hub learns the card was answered, not how), and per source a count of the other
  cards waiting on the owner for its projects. Never a body, an answer's text or another source's text.
- `POST /api/hub/cards/<id>/withdraw` drops the hub's own card while it waits on the owner (by
  `adapter:hub-<slug>`, "withdrawn by the hub"), for a card the owner answered in the Claude app. Another hub's card
  is 404; a card not waiting is 409.

Classes: none or `code`, `pr`, `design`, `mockup`, `docs`, `discussion` file a plain `ask`; `other` a card-only
`ask` (the confirm sheet); `listing`, `pricing`, `money`, `customer`, `customer-text`, `legal`, `identity`, `config`
an `approval` that always holds (card-only, never answered at expiry, never on the TV). `release` is refused: a
release card comes from `dragonos release card`. The desk also runs the queue import's word table (with the release
words while `waker.proactive` is on) over question, why, body and the options' labels and descriptions: a held-class word raises the card to that class, a
release word raises a lower class to `other`; a class is never lowered. No class has an effect: the answer on a hub
card is recorded (so the waker's `card-answered` reaches the hub) and nothing follows: no adapter hook, no queue
write, no lane stop, no orchestrator note. The card's source label is `hub <slug>`.

Hub text is untrusted like mail and role text (`hub` is in `maillinks.UNTRUSTED_SOURCES`): never handed to the
orchestrator, a lane, the pinned session's `answer_card`, investigate, placement or the waker's triage (`NOW.md` names a hub card
by id alone), never on the TV or the Morning brief, never written to `items/`, and no adapter may file source `hub`.
Unlike a role card it still pushes once. The proactive hub events read hub cards (`card-answered` goes to the hub
that filed the card while it is mapped).

The hub's tool is `deploy/hooks/dragon-hub-card.py` (stdlib; run it with Python, or through a small wrapper script of
your own): `check <card.json>` (offline, the server's rules, the encoded request's
size, and no policy-hook word in the key, so a later withdraw line is never refused), `file <card.json>`
(prints the id), `list` (a fenced data block), `withdraw <id>`; exit 0 done, 2 usage, 3 refused (the reason and the
fix), 4 desk unreachable. The card is always a JSON file (a question on the command line would trip the policy
hook's plain-line rule); `key` defaults to `<UTC date>-<6 hex of sha256(question + option ids)>`, so a retry never
files twice. No proxy, no redirect, 5 s; the token is never printed. The hub hook's SessionStart shows the hub's own
cards ("== Open cards ==", 1 s, fail-open; a `hook` token reads "(needs the hub token)") only with its own `cards`
switch on (`/etc/dragonos-hubs/hub-hook.json` `"cards": true`, or `DRAGON_HUB_CARDS=1`; off by default: no GET).

**The worker-pushed event** (`hubs.worker_refs`). A cloud worker started by a hub
reports by pushing `worker/<hub>/<slug>`. With the switch on, every GitHub import reads each hub repo's
`GET /repos/<owner>/<name>/git/matching-refs/heads/worker/<its hub>/` once (beside the push reads, under the same 10 s budget;
a failure is logged and the PR snapshot is used as read), keeps the names that match
`worker/<its hub>/<slug>` exactly, drops the heads already recorded, and writes one ledger line per new head, at most 50
a repo a pass (`github: worker-ref <owner/name>:<branch> <sha40>`, key `hubworkers.<hub>`, by `adapter:github`); the
rest land on the next pass, and a cut is logged and files one Seen-only notice per repo. A ledger line is no item event and no owner row: triage
never wakes on it. The proactive hub pass reads those lines between its cursor and its page, drops one whose hub is
not mapped or does not own the repo, and writes `worker-pushed` (`item` `worker/<hub>/<slug>@<sha7>`, title `worker
<slug> pushed <sha7> to <owner/name>`, the branch's GitHub url) under the same ring caps as every other kind, at most 5 a hub a pass (the rest are
written by the next pass). The
branch name is no identity: anyone who can push to the repo can make one; the event's text is built by code and
the branch's content is untrusted data to the hub. Worst-case delay is about 10 minutes (lower
`hubs.import_minutes`). At switch-on each existing worker branch gives one event; a deleted one gives none.

**The login notice** (`hubs.login_file`). A script of yours writes `{expires_at, checked, method}` to this file for
the sessions uid's claude.ai login (hubs and cloud workers both stop when it ends, 30 days after the login). The
waker's daily check files one Seen-only notice per login at 5 days or less ("Hub login ends in N days", "Hub login
has ended"), or one "Hub login: login age unknown" when the check could not read an end time; "has ended" has its own
key, so it follows an "ends in" notice. A check older than 2 days files one "the login check is stale" notice per check
time. A missing or unreadable file files nothing.

To set it up, mint each hub token and save it as `~/.dragonos/hubs/<slug>/hub-token` of the user the hub runs as (0400,
never printed; `deploy/README.md`), restart the hub, revoke its old hook device, then set the switches above. Not
verified: that the pull request token can read `git/matching-refs` (it needs Contents read).

## Known limits (Hubs)

This repository's versions of these features have not run in production or against a real hub: every test so far uses fixtures, temp stores and fakes.

- **All parts.** Nothing here starts a session or calls a model for a hub event. A policy hook that checks a hub's commands is not included. Treat any such hook as a help and use GitHub rulesets, separate users and narrow tokens as the boundary.
- **Planner.** `pushed_at` is the last push to any branch, not a commit on the default branch; a repo outside the GitHub adapter's `project_map` has no push time (`commits not tracked`). A live session is matched by folder name only (the hook sends no path), so two projects with one folder name both count it, a worktree whose name does not start with the project's is missed, and a sibling folder such as `demo-store` counts for `demo` when no such project exists. A lane's pending prompt does not count as waiting on you; sessions count only with `live_sessions` on. Ledger reads scan the whole table (no index), once per kind after each store write.
- **Proactive.** Detectable: a PR's first head, a new head on a known PR (pusher unknown), failed checks, your answers. Not detectable: a pushed branch with no PR, except a hub worker's `worker/<hub>/<slug>` branch with `hubs.worker_refs` on (`worker-pushed`, see [Hub offload](#hub-offload-off-by-default)). `mail-pointer` events are reserved and never written. Auto-answer trusts a queue line's own `class: other`; the keyword table is the only backstop, so keep it off until every writer of the queue files is trusted. A box clock that steps back can misorder inbox files. Retention deletes inbox files by age without knowing the readers' cursors. The hub PR import costs 2 GitHub calls per repo plus 3 per open PR every 5 minutes and runs on serve's store thread.
- **Releases.** No rollback has been run; the built-in rollback steps are untested templates. With `--checkout` CI is not read, so a real card is refused. Flags are path and keyword rules that miss changes outside their paths. The evidence file is checked for form and freshness, never truth. The box publish wrapper has never been run on a server: it stops the desk before `dragonos backup` (a backup refuses while the desk answers), so the desk is down through the backup and the install, and a desk stopped while the install may be half replaced stays stopped. A 4-part version does not fit the tag form.
- **Mail.** Cards are read-only: answers still go by email reply with the nonce. Whether a Gmail link opens the Android app is untested. Opens per brief line, "less like this" and "summarize less / more" are not built.
- **Roles.** **Default change:** `agents/` is guarded in every Claude home sync on the box and the laptop even with `roles` off: an edit there is put back to HEAD (a copy kept under `.git/dragonos-guarded/`) and never pushed. Between two checks an edit under the clone's `agents/` is live for the roles. Folder permissions between the accounts are untested, and no setup script here creates `state_dir`. Only hubs in `hubs.map` have their reply folders read. A hub-written `opportunities/<week>.json` is not read.
- **Untrusted text.** Mail and role text is kept from every agent read path that exists now (`maillinks.UNTRUSTED_SOURCES`); a new agent-facing read path must apply `maillinks.is_mail_source` too. The hub hook puts waker-written titles into a hub's context, fenced as data.

## Unattended runs

The desk keeps working while you are away, and this is what it can and cannot do then. `tests/lanes/test_unattended.py` pins each point, so a change that breaks one fails the tests.

The orchestrator acts only through its store tools (see [Tools and what they refuse](#tools-and-what-they-refuse)). Its session's `allowed_tools` is exactly that list, with no built-in tools and the default permission mode. None of its tools starts a lane, answers an item for you, merges, sends, publishes or pays; no tool name even contains those words. It files, recommends, closes small things and writes the brief, and every change is in the ledger as `by: orchestrator`.

Lanes start only on your actions: **Start lane** or a message in the lane's composer, the **Start** answer on a drafted task (desk or TV), a reply to a stopped lane's prompt, or `dragonos handoff`. A lane host (the laptop) starts the lanes the desk requested for it, and nothing else. The orchestrator never starts one.

An item lane never gets an `allowed_tools` list from the desk, with or without the browser, and never runs in bypass. Its permission mode is the task's mode (v0.13.0, see [Task mode](#task-mode)): `ask` (the default, SDK mode `default`) or `auto`, both with the desk's PreToolUse hook. In `ask`, every tool that is not read-only and that the project's settings do not already allow goes through the card gate: it becomes a permission card and the lane waits. In `auto`, the model's classifier decides and the hook still sends its list (a shell call that leaves the folder, a push to a default branch or a forced push, `gh repo create|delete|edit`, `gh pr merge`, `gh release`, the money and config card classes) to a card. Nothing auto-allows a card, at any hour. The only calls let past the gate without a card are the lane's own tools on the `dragonos_lane` server (`handoff_note`, `grade_rubric`), which only record into the item (the list lives in one place, `lanetools.LANE_TOOL_NAMES`), and the read tools every session has (`dragon_read`, `storetools.READ_MCP_NAMES`), which only read the store or queue a proposal on the session's own record.

A lane between turns, or waiting on a card, stops after `idle_minutes` (default 15); a lane in the middle of a turn runs until it finishes or you stop it. What a waiting prompt does at the idle stop (checked for v0.12.0; before it, a permission card stayed open after the stop and an Allow given hours later resumed the lane with it):

- a permission card ends as a deny: the lane never gets an allow, the card leaves the queue, and the lane's chat says `idle stop: denied` (the ledger: `lane permission denied: idle stop`). Start the lane again to retry;
- a question stays on the card, and your answer resumes the lane, as before;
- your **Stop** (or a handoff) keeps either kind, so a reply after the stop still resumes the lane.

A permission card whose lane ended without your Stop (an idle stop before v0.12.0, a shutdown, a crash, a lane marked stale on start) is denied at serve start and on the next tick (`idle stop: denied` after an idle stop, `lane ended: denied` otherwise); a question stays (checked for v0.12.1).

## License

Corner Office is released under the Apache License 2.0; the full text is in [LICENSE](LICENSE). [NOTICE](NOTICE) records
where the artwork and the font came from.
