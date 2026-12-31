// Boots a REAL `dragonos serve` on a scratch config + store for the whole run, and tears it down after.
//
//   1. a temp dir holding home/, config/config.yml (DRAGONOS_CONFIG), store/ and projects/ (generic sample
//      projects, each with a .git folder and a decision-queue.md);
//   2. `dragonos init --root projects --store store`, then `dragonos import` (the queues become items);
//   3. `dragonos device add e2e-desk --kind desk` and `... e2e-phone --kind phone` (each token prints once);
//   4. `dragonos serve --port <free loopback port>`, waited on through GET /api/status (never a sleep);
//   5. POST /api/hello once per device: the session cookie goes into a storage-state file per project, beside
//      the token in the page's own localStorage slot (`dragonos_token`), so no token is ever in a URL.
//
// Nothing here is owner-specific: HOME/USERPROFILE point into the temp dir, so ~/.dragonos is never touched.
import { spawn, spawnSync, type ChildProcess } from "node:child_process";
import * as fs from "node:fs";
import * as net from "node:net";
import * as os from "node:os";
import * as path from "node:path";
import { AUTH_DIR, SERVER_FILE, statePath, type ServerInfo } from "./paths";

const REPO = path.resolve(__dirname, "..");
const IS_WIN = process.platform === "win32";

function pythonBin(): string {
  if (process.env.DRAGONOS_PYTHON) return process.env.DRAGONOS_PYTHON;
  for (const candidate of [path.join(REPO, ".venv", "Scripts", "python.exe"), path.join(REPO, ".venv", "bin", "python")]) {
    if (fs.existsSync(candidate)) return candidate;
  }
  return IS_WIN ? "python" : "python3";
}

// Generic sample projects. GP-1 and RB-2 carry card words (publish, refund): card-only approvals with a lock.
// GP-2 is long on purpose: a starved title column would wrap it one letter per line.
const PROJECTS: Record<string, string[]> = {
  "garden-planner": [
    "GP-1 · Publish the spring catalog listing to the shop page · proposed: publish as drafted · by: 2026-12-01 · if silent: hold · context: notes/catalog.md",
    "GP-2 · Pick the watering reminder time for the weekly schedule, a long question that has to wrap over two lines on a phone and must never collapse into one letter per line · proposed: 07:00 · by: 2026-12-03 · if silent: proposed · context: notes/water.md",
  ],
  "recipe-box": [
    "RB-1 · Keep the old import format for one more release? · proposed: yes, drop it next release · by: 2026-12-05 · if silent: hold · context: docs/import.md",
    "RB-2 · Approve the refund for the duplicate order · proposed: refund it · by: 2026-12-02 · if silent: hold · context: notes/orders.md",
  ],
  "weather-station": [
    "WS-1 · Switch the sensor poll from 5 to 10 minutes? · proposed: 10 minutes · by: 2026-12-10 · if silent: proposed · context: notes/poll.md",
  ],
  "trail-notes-with-a-rather-long-project-name": [
    "TN-1 · Merge the two map layers? · proposed: merge · by: 2026-12-12 · if silent: hold · context: notes/maps.md",
  ],
};

function queueFile(lines: string[]): string {
  return ["# Decision queue", "", "## Open", "", ...lines, "", "## Resolved", ""].join("\n");
}

function freePort(): Promise<number> {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.unref();
    srv.on("error", reject);
    srv.listen(0, "127.0.0.1", () => {
      const { port } = srv.address() as net.AddressInfo;
      srv.close(() => resolve(port));
    });
  });
}

// Runs several `dragonos` commands through the CLI's own entry point (dragonos.cli.main) in ONE Python process:
// the same argv parsing and commands as the shell, without paying interpreter start-up per command (tens of
// seconds on a Windows box with on-access scanning). Returns each command's stdout, in order.
const MARK = "@@e2e-command@@";
const RUNNER = [
  "import json, sys",
  "from dragonos.cli import main",
  "for argv in json.loads(sys.argv[1]):",
  `    print(${JSON.stringify(MARK)}, flush=True)`,
  "    rc = main(argv)",
  "    sys.stdout.flush()",
  "    if rc:",
  "        sys.exit('dragonos %s failed with %s' % (' '.join(argv), rc))",
].join("\n");

// One session record with a pending `gate:git` permission prompt (the shape lanes/gate.py _shim_call parks: tool
// "gate:<tool>", input {effect, command, cwd, verb}), written straight into the scratch store before serve starts.
const SEED_GATE = [
  "import sys",
  "from pathlib import Path",
  "from dragonos.store.store import Store",
  "from dragonos.lanes.records import Prompt, Session, SessionStore",
  "store = Store(Path(sys.argv[1]))",
  "ss = SessionStore(store)",
  "sid = ss.new_sid()",
  "now = '2026-11-11T09:00:00Z'",
  "prompt = Prompt(id='e2egate0001', kind='permission', created=now, tool='gate:git', exact=True,",
  "                input={'effect': 'would force-update origin/main', 'command': 'git push --force origin main',",
  "                       'cwd': '/work/garden-planner', 'verb': 'push'})",
  "ss.save(Session(sid=sid, name='gate-demo', host='laptop', folder='garden-planner', mode='ask', state='asks',",
  "                created=now, last_activity=now, pending=prompt))",
  "item = next(i for i in store.list_items() if 'sensor poll' in i.title)",
  "from dragonos.lanes.records import Lane, LaneStore",
  "lane_prompt = Prompt(id='e2egate0002', kind='permission', created=now, tool='gate:git', exact=True,",
  "                     input={'effect': 'would force-update origin/main', 'command': 'git push --force origin main',",
  "                            'cwd': '/work/weather-station', 'verb': 'push'})",
  "LaneStore(store).save(Lane(item_id=item.id, host='laptop', cwd='/work/weather-station', state='asks',",
  "                           started=now, last_activity=now, pending=lane_prompt))",
  // v0.14.5: three acknowledge-only flags (one recommended "Seen"): the phone folds them as Notices
  "from dragonos.store.items import Item, Option",
  "for n in range(1, 4):",
  "    store.save(Item(id=store.next_id('NTC'), kind='flag', state='needs-owner', title=f'e2e notice {n}', body='',",
  "                    source='e2e', options=[Option('seen', 'Seen', recommended=True)]))",
  // v0.16.0: a NOVA approval card with a draft SVG beside its source picture
  "from dragonos import images",
  "fx = Path(sys.argv[2])",
  "body = \"Draft kite icon, drawn after the sample picture. Approve, fix, redraw or skip?\"",
  "card = {'question': 'Is the new kite icon draft right?', 'why': 'Drawn after the kite in the sample picture.',",
  "        'options': [{'id': 'approve', 'label': 'Approve'},",
  "        {'id': 'fix', 'label': 'Fix'}, {'id': 'redraw', 'label': 'Redraw'}, {'id': 'skip', 'label': 'Skip'}],",
  "        'by': 'orchestrator', 'at': '2026-10-30T11:08:26+00:00'}",
  "store.save(Item(id='NOVA-r8new.kite.std', kind='approval', state='needs-owner', title='NOVA · kite (icon) · draft',",
  "                body=body, source='nova', klass='design', options=[Option('approve', 'Approve'), Option('fix', 'Fix'),",
  "                Option('redraw', 'Redraw'), Option('skip', 'Skip')],",
  "                extra={'tv_label': 'NOVA', 'nova_text': body, 'card': card}))",
  "images.attach(store, 'NOVA-r8new.kite.std', (fx / 'kite.svg').read_bytes(), role='draft', by='adapter:nova',",
  "              alt='Draft kite icon, drawn as code', caption='icon set draft')",
  "images.attach(store, 'NOVA-r8new.kite.std', (fx / 'kite-source.png').read_bytes(), role='source', by='adapter:nova',",
  "              alt='Sample picture: a kite on a plain ground',",
  "              caption='Sample picture, frame 1')",
].join("\n");

function runAll(py: string, env: NodeJS.ProcessEnv, commands: string[][]): string[] {
  const r = spawnSync(py, ["-c", RUNNER, JSON.stringify(commands)], { cwd: REPO, env, encoding: "utf-8" });
  if (r.status !== 0) {
    // stdout holds the tokens printed so far: never echo it, only stderr
    throw new Error(`dragonos setup commands failed (${r.status}):\n${r.stderr}${r.error ? `\n${r.error}` : ""}`);
  }
  return r.stdout.split(MARK).slice(1);
}

function tokenOf(out: string, name: string): string {
  const m = /^token: (\S+)$/m.exec(out);
  if (!m) throw new Error(`device add ${name}: no token line in its output`);
  return m[1];
}

async function waitForStatus(base: string, child: ChildProcess, log: () => string): Promise<void> {
  // /api/status needs a session: any HTTP answer (401 before hello) means serve is up and routing.
  const deadline = Date.now() + 180_000;   // Python start-up alone can take 40 s on Windows
  let last = "";
  while (Date.now() < deadline) {
    if (child.exitCode !== null) throw new Error(`dragonos serve exited (${child.exitCode}):\n${log()}`);
    try {
      const r = await fetch(`${base}/api/status`, { signal: AbortSignal.timeout(2_000) });
      if (r.status === 200 || r.status === 401) return;
      last = `HTTP ${r.status}`;
    } catch (e) {
      last = String(e);
    }
    await new Promise<void>((resolve) => setTimeout(resolve, 100));   // the poll interval, not a settle wait
  }
  throw new Error(`dragonos serve did not answer /api/status in 180 s (${last}):\n${log()}`);
}

async function helloCookie(base: string, token: string, mode: "desk" | "phone"): Promise<{ name: string; value: string }> {
  const r = await fetch(`${base}/api/hello`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ token, device: mode, mode }),
  });
  if (r.status !== 200) throw new Error(`hello as ${mode}: HTTP ${r.status}`);
  const raw = r.headers.get("set-cookie") || "";
  const [pair] = raw.split(";", 1);
  const eq = pair.indexOf("=");
  if (eq < 1) throw new Error(`hello as ${mode}: no session cookie`);
  const cookie = { name: pair.slice(0, eq), value: pair.slice(eq + 1) };
  // The cookie must open the API: /api/status answers 200 with it.
  const s = await fetch(`${base}/api/status`, { headers: { Cookie: `${cookie.name}=${cookie.value}` } });
  if (s.status !== 200) throw new Error(`/api/status with the ${mode} cookie: HTTP ${s.status}`);
  return cookie;
}

function stop(child: ChildProcess): Promise<void> {
  if (child.exitCode !== null || child.signalCode !== null) return Promise.resolve();
  return new Promise((resolve) => {
    const done = () => resolve();
    child.once("exit", done);
    child.kill(IS_WIN ? undefined : "SIGTERM");   // serve shuts down cleanly on SIGTERM; Windows terminates it
    setTimeout(() => {
      if (child.exitCode === null) child.kill("SIGKILL");
    }, 10_000).unref();
  });
}

export default async function globalSetup(): Promise<() => Promise<void>> {
  const py = pythonBin();
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "dragonos-e2e-"));
  const home = path.join(tmp, "home");
  const configDir = path.join(tmp, "config");
  const store = path.join(tmp, "store");
  const projects = path.join(tmp, "projects");
  const laptopRoot = path.join(tmp, "laptop");
  for (const d of [home, configDir, projects, path.join(laptopRoot, "work")]) fs.mkdirSync(d, { recursive: true });
  for (const [slug, lines] of Object.entries(PROJECTS)) {
    fs.mkdirSync(path.join(projects, slug, ".git"), { recursive: true });
    fs.writeFileSync(path.join(projects, slug, "decision-queue.md"), queueFile(lines), "utf-8");
  }
  const port = await freePort();
  // Written before init (init keeps an existing config and adds the roots): loopback only, no orchestrator
  // ticks, no talk and no speech, so serve never starts a claude process.
  const config = [
    `store: ${JSON.stringify(store.replace(/\\/g, "/"))}`,
    "host: 127.0.0.1",
    `port: ${port}`,
    "orchestrator: false",
    "voice:",
    "  talk: false",
    "  tts: false",
    "capabilities: []",
    // hook v3 H-R1: this serve is the box (vps) with a remote laptop lane host (it never polls here) and its root,
    // so the "Run a command" sheet is offered (a serve that is itself the laptop runs no owner commands)
    "host_role: vps",
    "remote_lane_hosts: [laptop]",
    "sessions:",
    `  laptop_root: ${JSON.stringify(laptopRoot.replace(/\\/g, "/"))}`,
    "",
  ].join("\n");
  const configPath = path.join(configDir, "config.yml");
  fs.writeFileSync(configPath, config, "utf-8");

  const env: NodeJS.ProcessEnv = { ...process.env, DRAGONOS_CONFIG: configPath, HOME: home, USERPROFILE: home,
                                   PYTHONUTF8: "1", PYTHONIOENCODING: "utf-8" };
  for (const key of Object.keys(env)) if (/^(ANTHROPIC|CLAUDE)_/.test(key)) delete env[key];

  const outs = runAll(py, env, [
    ["init", "--root", projects, "--store", store],
    ["import"],
    ["device", "add", "e2e-desk", "--kind", "desk"],
    ["device", "add", "e2e-phone", "--kind", "phone"],
    ["device", "add", "e2e-tv", "--kind", "tv"],
  ]);
  const fixtures = path.join(REPO, "tests", "fixtures", "images");
  const seeded = spawnSync(py, ["-c", SEED_GATE, store, fixtures], { cwd: REPO, env, encoding: "utf-8" });
  if (seeded.status !== 0) throw new Error(`seeding the gate session failed (${seeded.status}):
${seeded.stderr}`);
  const deskToken = tokenOf(outs[2], "e2e-desk");
  const phoneToken = tokenOf(outs[3], "e2e-phone");
  const tvToken = tokenOf(outs[4], "e2e-tv");

  const logPath = path.join(tmp, "serve.log");
  const logFd = fs.openSync(logPath, "a");
  const child = spawn(py, ["-m", "dragonos.cli", "serve", "--port", String(port)],
                      { cwd: REPO, env, stdio: ["ignore", logFd, logFd], windowsHide: true });
  const log = () => { try { return fs.readFileSync(logPath, "utf-8"); } catch { return ""; } };
  const base = `http://127.0.0.1:${port}`;

  const teardown = async () => {
    await stop(child);
    try { fs.closeSync(logFd); } catch { /* closed */ }
    if (process.env.E2E_KEEP_TMP) console.log(`e2e: kept ${tmp}`);
    else fs.rmSync(tmp, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 });
    fs.rmSync(AUTH_DIR, { recursive: true, force: true });
  };

  try {
    await waitForStatus(base, child, log);
    fs.mkdirSync(AUTH_DIR, { recursive: true });
    for (const [mode, token] of [["desk", deskToken], ["phone", phoneToken]] as const) {
      const cookie = await helloCookie(base, token, mode);
      const state = {
        cookies: [{ ...cookie, domain: "127.0.0.1", path: "/", expires: -1, httpOnly: true, secure: false,
                    sameSite: "Strict" as const }],
        // The page hellos on every load and reads its token from this slot (desk.js deviceToken()).
        origins: [{ origin: base, localStorage: [{ name: "dragonos_token", value: token }] }],
      };
      fs.writeFileSync(statePath(mode), JSON.stringify(state), "utf-8");
    }
    const info: ServerInfo = { baseURL: base, tmp, tvToken };
    fs.writeFileSync(SERVER_FILE, JSON.stringify(info), "utf-8");
  } catch (e) {
    await teardown();
    throw e;
  }
  return teardown;
}
