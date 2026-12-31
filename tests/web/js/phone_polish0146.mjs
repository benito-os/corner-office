// v0.14.6: the new-version bar (a newer /api/status version than the page's first one shows "New version · Reload";
// Reload waits for a new service worker to take over, then reloads), the quiet recovery from a box restart (the
// proxy's 502s are retried, the wiped session re-hellos with the stored token, the pill says Reconnecting…, never
// Offline, and the list comes back Live with no tap), a failed automatic load inside the grace that stays quiet,
// and the kept-storage request.
// Usage: node phone_polish0146.mjs <path to desk.js>. Prints one JSON line {cases: {...}, detail: {...}}.
import { pathToFileURL } from "node:url";
import { FakeEventSource, deepText, fakeDocument, installFakeWeb, settle } from "./fakeweb.mjs";

const errors = [];
process.on("unhandledRejection", (e) => errors.push(String(e && e.stack || e)));

const { clock } = installFakeWeb();
const { els, listeners } = fakeDocument();
globalThis.document.documentElement = { dataset: { mode: "phone" } };
globalThis.document.visibilityState = "visible";
const stored = { dragonos_token: "tok-phone" };
globalThis.localStorage = { getItem: (k) => stored[k] ?? null, setItem: (k, v) => { stored[k] = v; }, removeItem: () => {} };
globalThis.scrollTo = () => {};
globalThis.innerWidth = 390;
globalThis.isSecureContext = true;
globalThis.PointerEvent = class {};
globalThis.matchMedia = () => ({ matches: false, addEventListener() {}, addListener() {} });
let reloads = 0;
globalThis.location = { href: "https://box.example/?mode=phone", hash: "", pathname: "/", search: "?mode=phone",
  reload: () => { reloads += 1; } };
globalThis.history = { replaceState() {}, pushState() {}, back() {}, state: null };

// a service worker registration whose update() finds a new sw.js; controllerchange fires when the test says so
const swListeners = {};
let persistAsked = 0;
const reg = { installing: null, waiting: null, updates: 0,
  update: async () => { reg.updates += 1; reg.installing = { state: "installing" }; } };
let withSW = true;
const sw = { getRegistration: async () => reg,
  addEventListener: (name, fn) => { (swListeners[name] ||= []).push(fn); } };
const storage = { persisted: async () => false, persist: async () => { persistAsked += 1; return true; } };
let online = true;
Object.defineProperty(globalThis, "navigator", { configurable: true,
  get: () => ({ onLine: online, serviceWorker: withSW ? sw : undefined, storage }) });
const ce = globalThis.document.createElement;
globalThis.document.createElement = (tag) => { const e = ce(tag); e.style = {}; return e; };

let version = "0.14.5";
let mode = "up";          // up | restarting (the proxy answers 502) | refused (fetch throws) | broken (status 500)
let session = true;       // the server knows this page's cookie (a restart wipes it)
const hellos = [];
const resp = (status, body) => ({ status, ok: status >= 200 && status < 300, json: async () => body });
const ITEM = { id: "A", title: "A", kind: "pr", state: "needs-owner", project: "p", source: "github", body: "",
  needs_you: true, major: false, options: [{ id: "merge", label: "Merge", recommended: true }],
  updated: "2026-11-14T10:00:00Z", created: "2026-11-07T08:00:00Z", extra: {},
  card: { question: "Q A", why: "", options: [{ id: "merge", label: "Merge", recommended: true }], details: "",
          face_details: false, rough: false, by: "parser", card_only: false,
          meta: { project: "P", kind: "pr", source_label: "github", age: "", updated: "2026-11-14T10:00:00Z",
                  created: "2026-11-07T08:00:00Z", major: false, series: false } } };
globalThis.fetch = async (path, opts = {}) => {
  if (mode === "refused") throw new TypeError("Failed to fetch");
  if (mode === "restarting") return resp(502, null);
  if (opts.method === "POST") {
    const body = opts.body ? JSON.parse(opts.body) : null;
    if (path === "/api/hello") {
      hellos.push(body);
      if (mode === "revoked" || body.token !== "tok-phone") return resp(401, { error: "bad token" });
      session = true;
      return resp(200, { device: "phone", kind: "phone", mode: "phone", audio: false });
    }
    return resp(404, { error: "not found" });
  }
  if (!session) return resp(401, { error: "hello first" });
  if (mode === "broken" && path === "/api/status") return resp(500, { error: "boom" });
  if (path === "/api/items") return resp(200, [ITEM]);
  const fixed = {
    "/api/status": { store: "/s", counts: {}, errors: [], ledger: [], version },
    "/api/projects": [{ slug: "p", name: "P", host: "vps" }],
    "/api/brief": { date: null, text: "" },
    "/api/orchestrator": { enabled: false, state: "off" },
  };
  return fixed[path] ? resp(200, fixed[path]) : resp(404, { error: "not found" });
};

FakeEventSource.prototype.addEventListener = function (name, fn) { (this.named ||= {})[name] = fn; };
await import(pathToFileURL(process.argv[2]).href);
const flush = async (n = 8) => { for (let i = 0; i < n; i++) await settle(); };
await flush();
FakeEventSource.instances[0].open();
await flush(4);

const pill = () => ({ state: els["live-pill"].dataset.state, text: deepText(els["live-pill-text"]) });
const bar = () => ({ hidden: Boolean((els["update-bar"] || { hidden: true }).hidden), text: deepText(els["update-text"]),
  button: deepText(els["update-reload"]), disabled: Boolean(els["update-reload"].disabled) });
const fireIn = (node, name) => { for (const fn of (node.listeners && node.listeners[name]) || []) fn({ preventDefault() {}, stopPropagation() {} }); };
const change = async () => {
  FakeEventSource.instances.at(-1).message({ type: "change", kind: "item", key: "x", state: "needs-owner" });
  clock.advance(250);
  await flush();
};

const cases = {};
const detail = {};

// -- the storage request (the pairing token stays) ------------------------------------------------------------------
cases.storage_kept = persistAsked === 1;

// -- the first version is the page's own: no bar ----------------------------------------------------------------
{
  await change();
  detail.first = bar();
  cases.version_same_no_bar = detail.first.hidden === true;
}

// -- the box restarts under the open page (a deploy): Reconnecting…, never Offline, back to Live with no tap ----------
{
  const states = [];
  const hellosBefore = hellos.length;
  mode = "restarting";
  session = false;                           // serve's sessions are memory: the restart wipes them
  FakeEventSource.instances.at(-1).error(true);   // the proxy answers the stream with a 502: the browser gives up
  await flush();
  for (let t = 0; t < 14; t++) {            // 14 s down, the stream retrying every 1-2 s
    clock.advance(1000);
    await flush(4);
    states.push(pill().state);
    if (t === 6) {                           // the owner brings the app to the front mid-restart
      for (const fn of listeners.visibilitychange || []) fn({});
    }
  }
  version = "0.14.6";
  mode = "up";                               // the new build answers
  for (let t = 0; t < 4; t++) {
    clock.advance(1000);
    await flush(6);
    const es = FakeEventSource.instances.at(-1);
    if (es.readyState === FakeEventSource.CONNECTING) es.open();
    await flush(6);
    states.push(pill().state);
  }
  clock.advance(300);
  await flush(10);
  const after = pill();
  detail.restart = { states, after, hellos: hellos.slice(hellosBefore).map((h) => h.token), bar: bar() };
  // index 0 is 1 s after the drop (a blip under 1.5 s shows nothing)
  cases.restart_never_offline = !states.includes("offline") && states.slice(1, 14).every((s) => s === "reconnecting");
  cases.restart_back_live_no_tap = after.state === "live" && session === true
    && detail.restart.hellos.length >= 1 && detail.restart.hellos.every((t) => t === "tok-phone");
  // the reloaded status names the new build: the bar shows it
  cases.version_change_shows_bar = detail.restart.bar.hidden === false
    && detail.restart.bar.text === "New version 0.14.6" && detail.restart.bar.button === "Reload";
}

// -- Reload: asks the worker for a new sw.js, waits for it to take over, then reloads ---------------------------------
{
  fireIn(els["update-reload"], "click");
  await flush();
  const waiting = { reloads, updates: reg.updates, bar: bar() };
  for (const fn of swListeners.controllerchange || []) fn({});
  await flush();
  detail.reload = { waiting, reloads };
  cases.reload_waits_for_sw = waiting.reloads === 0 && waiting.updates === 1 && waiting.bar.button === "Updating…"
    && waiting.bar.disabled === true && reloads === 1;
}

// -- a refused automatic load right after the box was heard stays quiet, then recovers by itself -----------------------
{
  await change();                            // heard just now
  mode = "refused";                          // e.g. the laptop desk's direct link while serve restarts
  for (const fn of listeners.visibilitychange || []) fn({});
  clock.advance(300);
  await flush(10);
  const quiet = pill();
  mode = "up";
  clock.advance(3000);                       // SOFT_RETRY_MS
  await flush(12);
  const back = pill();
  detail.soft = { quiet, back };
  cases.soft_fail_quiet_then_live = quiet.state === "reconnecting" && back.state === "live";
}

// -- review 0.14.6 I-1: a desk error (500) on an automatic load is visible at once, even with the stream live ---------
{
  await change();
  mode = "broken";
  for (const fn of listeners.visibilitychange || []) fn({});
  clock.advance(300);
  await flush(10);
  const broken = pill();
  mode = "up";
  fireIn(els["live-pill"], "click");
  await flush(12);
  detail.broken = { broken, after: pill() };
  cases.desk_error_not_quiet = broken.state === "offline" && pill().state === "live";
}

// -- review 0.14.6 I-1: quiet link failures end 40 s after the first one, though keepalives keep coming -----------------
{
  await change();
  mode = "refused";
  for (const fn of listeners.visibilitychange || []) fn({});
  clock.advance(300);
  await flush(10);
  const first = pill();
  const seen = [];
  for (let t = 0; t < 15; t++) {   // 45 s of 3 s quiet retries, a keepalive every 15 s
    clock.advance(3000);
    if (t % 5 === 4 && FakeEventSource.instances.at(-1).named) FakeEventSource.instances.at(-1).named.keepalive({});
    await flush(8);
    seen.push(pill().state);
  }
  mode = "up";
  fireIn(els["live-pill"], "click");
  await flush(12);
  detail.endless = { first, seen };
  cases.quiet_retry_ends = first.state === "reconnecting" && seen.at(-1) === "offline";
}

// -- a tap that fails says so (Offline), whatever the grace -------------------------------------------------------------
{
  mode = "refused";
  fireIn(els["live-pill"], "click");
  await flush(12);
  const off = pill();
  mode = "up";
  fireIn(els["live-pill"], "click");
  await flush(12);
  detail.tap = { off, after: pill() };
  cases.tap_failure_is_visible = off.state === "offline" && pill().state === "live";
}

// -- no service worker: Reload reloads at once ------------------------------------------------------------------------
{
  // a fresh page would reset `updating`; here the bar's button is still "Updating…" from the first tap, so check the
  // no-worker path through a second module instance
  withSW = false;
  const again = await import(pathToFileURL(process.argv[2]).href + "?second");
  void again;
  await flush();
  FakeEventSource.instances.at(-1).open();
  await flush(4);
  version = "0.14.7";
  await change();
  const before = reloads;
  fireIn(els["update-reload"], "click");
  await flush(6);
  detail.nosw = { before, reloads };
  cases.reload_without_sw = reloads >= before + 1;
}

await flush();
cases.no_unhandled_errors = errors.length === 0;
detail.errors = errors;
console.log(JSON.stringify({ cases, detail }));
process.exit(0);
