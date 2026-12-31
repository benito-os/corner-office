# End-to-end checks (Playwright)

`e2e/` boots a real `dragonos serve` on a scratch config and store, then drives the phone page (390 x 844,
touch, mobile UA) and the desk page (1280 x 800) in headless Chromium, one worker, with a screenshot per step.
15 tests (9 phone, 6 desk), about 30 s on the laptop.

## What the run does

1. `global-setup.ts` makes a temp dir with `home/`, `config/config.yml`, `store/` and four generic sample
   projects (a `.git` folder and a `decision-queue.md` each). The config is loopback only, orchestrator off,
   talk and speech off, so serve never starts a `claude` process. `HOME` and `USERPROFILE` point into the temp
   dir: your own `~/.dragonos` is never read or written.
2. `dragonos init --root <projects> --store <store>`, then `dragonos import` turns the queues into items.
3. `dragonos device add e2e-desk --kind desk` and `e2e-phone --kind phone` (the token is read from stdout).
   Steps 2 and 3 go through the CLI's own entry point (`dragonos.cli.main`) in one Python process, so the
   interpreter starts once (on a Windows box with on-access scanning one start can take 30 to 40 s).
4. `dragonos serve --port <free port>`, waited on through `GET /api/status`.
5. One `POST /api/hello` per device; the session cookie and the token (the page's own `dragonos_token`
   localStorage slot) go into `e2e/.auth/<project>.json`. No token is ever put in a URL.
6. The specs in `e2e/tests/` run; teardown stops serve and deletes the temp dir and `e2e/.auth/`.

The specs read and probe: the card-only confirm probe is refused by the server before any write, and the New
session sheet is cancelled. One phone spec writes to the scratch store: it sends one message into the pinned
Dragon session (serve makes it on start, host `box`); no Dragon host polls the scratch serve, so the send is queued
and the thread's client-side pending row stays at "starting…".

The v0.13.1 phone checks (the three former `test.fixme`):

- **Dragon strip**: `/api/sessions` has the pinned Dragon, `/api/status` carries `dragon {offline, polled_s,
  silence_s}` (`polled_s` null: nothing polled); `button.dragon-strip` is `#phone-list`'s first child, its
  `data-sid` is the pinned sid, its state word is `offline` exactly when it has the `offline` class (else `idle`;
  it turns offline 90 s after serve's start), and it ends above `.needs-band`.
- **Pending row**: tap the strip, type, Send: `li.note.pending` (role status) shows, the POST answers
  `{queued: true}`, the row reads "starting…".
- **enterkeyhint**: the thread composer's `textarea.field` has `enterkeyhint="send"`.

## Run it locally

From the repo root, with the package installed in `.venv` (the setup uses `.venv`'s Python when it exists,
else `DRAGONOS_PYTHON`, else `python`/`python3` on the PATH):

```
python -m venv .venv
.venv/Scripts/python -m pip install -e ".[test]"      # bin/ instead of Scripts/ on Linux and macOS
npm --prefix e2e ci
npm --prefix e2e exec -- playwright install chromium
npm --prefix e2e run e2e
```

Results: `e2e/results/report/index.html` (screenshots per step in each test) and `e2e/results/artifacts/`
(both git-ignored). `npm --prefix e2e run e2e:report` opens the report. `E2E_KEEP_TMP=1` keeps the scratch
store and `serve.log` for a look after the run.

**Windows:** run the commands from the repo root in PowerShell or Git Bash; no Docker, WSL or database is
needed. The setup starts `python -m dragonos.cli` directly (not the `dragonos.exe` launcher), so teardown
stops the real server process.

**Workers:** two, everywhere (`E2E_WORKERS=1` for a box short of memory). The desk server's listen backlog is 64
(`DeskServer.request_queue_size`; the stdlib's 5 made Windows refuse page-asset connections with two browsers).
Each page holds an `/api/events` stream; serve allows 7 desk/phone streams and frees a closed page's slot within
a second (v0.13.2: the stream loop peeks the client socket for EOF every `CLOSE_CHECK_S`, 1 s), so the suite's
closed pages no longer fill the cap. The console check (`fixtures.ts`) counts every console error, a 503 on
`/api/events` included.

**Traces** are kept on failure only (`trace: 'retain-on-failure'`). A trace holds the scratch desk token of the
run's temp HOME (dead once the run ends); `e2e/results/`, `e2e/test-results/` and `e2e/playwright-report/` are
git-ignored.

## CI

`.github/workflows/e2e.yml`: on push to `main`, on pull requests and by hand; ubuntu, Python 3.12
`pip install -e ".[test]"`, Node 20, `npm ci`, `npx playwright install --with-deps chromium`, `npm run e2e` (one
worker); `e2e/results/` is uploaded as an artifact when the run fails. No secrets.
