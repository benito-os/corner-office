// Plan 5b Task 7: the phone's "Notify me" control and the #item=<id> hash (desk and phone).
// Notify me shows only on a secure page with PushManager, Notification and a server key (/api/push/key not null);
// off "Notify me" -> tap asks permission, subscribes with the key (base64url -> 65 bytes) and POSTs the
// subscription -> "Notifications on"; a denied permission reads "Notifications blocked", disabled; on -> tap
// unsubscribes and POSTs {endpoint} -> "Notify me"; an existing subscription shows on and is POSTed again.
// #item=<id> after the first load (and on hashchange) opens that item's card; the hash is cleared either way,
// and an id not in the list leaves the list screen up with no error (Review Focus 4).
// Usage: node phone_push.mjs <path to desk.js>. Prints one JSON line.
import { pathToFileURL } from "node:url";
import { FakeEventSource, deepText, fakeDocument, fakeEl, fire, installFakeWeb, settle, walk } from "./fakeweb.mjs";

const KEY_BYTES = Uint8Array.from({ length: 65 }, (_, i) => (i === 0 ? 4 : (i * 37) % 256));
const KEY = Buffer.from(KEY_BYTES).toString("base64url");
const ENDPOINT = "https://push.example/send/abc123";

function card(question, project) {
  return { question, why: "", options: [], details: "", face_details: false, rough: false, by: "parser",
           meta: { project, kind: "task", source_label: "orchestrator", age: "", updated: "", created: "",
                   major: false, series: false } };
}
const ITEMS = [
  { id: "OPS-1", title: "OPS-1 · Ship the triage fix", kind: "task", state: "needs-owner", project: "garden-ops",
    source: "orchestrator", body: "", needs_you: true, options: [], updated: "2026-10-30T09:00:00Z",
    created: "2026-10-01T09:00:00Z", extra: {}, card: card("Ship the triage fix?", "Garden Ops") },
  { id: "OPS-2", title: "OPS-2 tidy", kind: "task", state: "open", project: "garden-ops", source: "orchestrator",
    body: "", needs_you: false, options: [], updated: "2026-10-30T11:00:00Z", created: "2026-10-30T08:00:00Z",
    extra: {}, card: card("Tidy the runbook", "Garden Ops") },
];

let run = 0;
async function page({ mode = "phone", secure = true, key = KEY, permission = "default", grant = "granted",
                      existing = false, hash = "", push = true, quiet } = {}) {
  run += 1;
  installFakeWeb();
  const { els, listeners: docListeners } = fakeDocument();
  globalThis.document.visibilityState = "visible";
  els.notify = fakeEl("button");
  els.notify.hidden = true;   // index.html: hidden by default
  els.notify.textContent = "Notify me";
  const main = fakeEl("main");
  globalThis.document.querySelector = (sel) => (sel === "main" ? main : fakeEl());
  globalThis.document.documentElement = { dataset: { mode } };
  globalThis.localStorage = { getItem: () => null, setItem: () => {}, removeItem: () => {} };
  globalThis.scrollTo = () => {};
  const winListeners = {};
  globalThis.addEventListener = (name, fn) => { (winListeners[name] ||= []).push(fn); };
  globalThis.location = { hash, pathname: "/", search: `?mode=${mode}` };
  const replaced = [];
  globalThis.history = { replaceState: (_s, _t, url) => { replaced.push(url); globalThis.location.hash = ""; } };
  globalThis.isSecureContext = secure;

  const calls = { subscribe: [], unsubscribe: 0, request: 0 };
  let current = null;
  const makeSub = () => ({
    endpoint: ENDPOINT,
    unsubscribe: async () => { calls.unsubscribe += 1; current = null; return true; },
    toJSON: () => ({ endpoint: ENDPOINT, expirationTime: null, keys: { p256dh: "pk", auth: "au" } }),
  });
  if (existing) current = makeSub();
  const reg = { pushManager: {
    getSubscription: async () => current,
    subscribe: async (opts) => { calls.subscribe.push(opts); current = makeSub(); return current; },
  } };
  Object.defineProperty(globalThis, "navigator", {
    value: { serviceWorker: { ready: Promise.resolve(reg), register: async () => reg } },
    configurable: true, writable: true,
  });
  if (push) {
    globalThis.PushManager = function PushManager() {};
    globalThis.Notification = { permission, requestPermission: async () => {
      calls.request += 1;
      globalThis.Notification.permission = grant;
      return grant;
    } };
  } else {
    delete globalThis.PushManager;
    delete globalThis.Notification;
  }

  const fetches = [];
  const bodies = {
    "/api/status": () => ({ store: "/s", counts: {}, errors: [], ledger: [], hosts: {}, lanes: { remote: {} } }),
    "/api/projects": () => [{ slug: "garden-ops", name: "Garden Ops", host: "vps" }],
    "/api/items": () => ITEMS,
    "/api/brief": () => ({ date: null, text: "" }),
    "/api/orchestrator": () => ({ enabled: false, state: "idle", last_tick: null }),
    "/api/hello": () => ({ device: "phone", kind: "phone", mode }),
    "/api/push/key": () => (quiet === undefined ? { key } : { key, quiet_hours: quiet }),
    "/api/push/subscribe": () => ({ ok: true }),
    "/api/push/unsubscribe": () => ({ removed: true }),
  };
  globalThis.fetch = async (path, opts = {}) => {
    fetches.push({ path, method: opts.method || "GET", body: opts.body ? JSON.parse(opts.body) : null });
    const lane = /^\/api\/items\/[^/]+\/lane$/.test(path);
    const body = lane ? { lane: null, offline: false, transcript: [], budget: null }
      : bodies[path] ? bodies[path]() : { error: "not found" };
    const status = lane || bodies[path] ? 200 : 404;
    return { status, ok: status === 200, json: async () => body };
  };

  await import(`${pathToFileURL(process.argv[2]).href}?push=${run}`);
  for (let i = 0; i < 8; i++) await settle();
  const es = FakeEventSource.instances[FakeEventSource.instances.length - 1];
  if (es) es.open();
  for (let i = 0; i < 4; i++) await settle();

  const btn = els.notify;
  const view = () => ({ hidden: Boolean(btn.hidden), label: String(btn.textContent), disabled: Boolean(btn.disabled) });
  const screens = () => ({ list: !els["list-screen"].hidden, card: !els["card-screen"].hidden });
  const posts = (path) => fetches.filter((f) => f.method === "POST" && f.path === path);
  const gets = (path) => fetches.filter((f) => f.method === "GET" && f.path === path);
  const errorShown = () => walk(main).some((n) => String(n.className || "").split(/\s+/).includes("errors"));
  async function tap() {
    fire(btn, "click");
    for (let i = 0; i < 8; i++) await settle();
  }
  async function hashTo(next) {
    globalThis.location.hash = next;
    for (const fn of winListeners.hashchange || []) fn({});
    for (let i = 0; i < 4; i++) await settle();
  }
  const noSubscription = () => { current = null; };
  async function shown(visible = true) {   // the page comes back to the front: visibilitychange / pageshow
    globalThis.document.visibilityState = visible ? "visible" : "hidden";
    for (const fn of docListeners.visibilitychange || []) fn({});
    for (let i = 0; i < 8; i++) await settle();
  }
  async function pageshow() {
    for (const fn of winListeners.pageshow || []) fn({});
    for (let i = 0; i < 8; i++) await settle();
  }
  return { els, btn, view, screens, posts, gets, calls, replaced, errorShown, tap, hashTo, noSubscription, shown, pageshow };
}

const out = {};

// -- Hearth G3: the quiet-hours line under "<n> need you" (from quiet_hours on the key reply) -----------------
{
  const line = (p) => ({ hidden: Boolean(p.els["quiet-hours"].hidden), text: deepText(p.els["quiet-hours"]) });
  const on = line(await page({ quiet: "22:00-07:00" }));
  const unset = line(await page({ quiet: "" }));
  const older = line(await page());                                   // an older box: no field
  const off = line(await page({ quiet: "22:00-07:00", key: null }));  // push off: hidden
  const odd = line(await page({ quiet: "<b>late</b>" }));            // not a window: hidden
  out.quiet_line = !on.hidden && on.text === "Quiet 22:00 to 07:00; major items still ring"
    && unset.hidden && older.hidden && off.hidden && odd.hidden;
}

// -- Notify me ---------------------------------------------------------------------------------------
{
  const p = await page({ key: null });
  out.notify_hidden_without_key = p.gets("/api/push/key").length === 1 && p.view().hidden;
}
{
  const p = await page({ secure: false });
  const q = await page({ push: false });
  out.notify_hidden_insecure = p.view().hidden && p.gets("/api/push/key").length === 0
    && q.view().hidden && q.gets("/api/push/key").length === 0;
}
{
  const p = await page();
  const before = p.view();
  await p.tap();
  const opts = p.calls.subscribe[0] || {};
  const k = opts.applicationServerKey;
  const sub = p.posts("/api/push/subscribe");
  out.notify_on_subscribes_and_posts = !before.hidden && before.label === "Notify me" && !before.disabled
    && p.calls.request === 1 && p.calls.subscribe.length === 1 && opts.userVisibleOnly === true
    && k instanceof Uint8Array && k.length === 65 && Buffer.from(k).equals(Buffer.from(KEY_BYTES))
    && sub.length === 1 && sub[0].body && sub[0].body.endpoint === ENDPOINT
    && p.view().label === "Notifications on" && !p.view().disabled && !p.view().hidden;
}
{
  const p = await page({ grant: "denied" });
  await p.tap();
  const q = await page({ permission: "denied" });
  out.notify_denied_shows_blocked = p.calls.subscribe.length === 0 && p.posts("/api/push/subscribe").length === 0
    && p.view().label === "Notifications blocked" && p.view().disabled && !p.view().hidden
    && q.view().label === "Notifications blocked" && q.view().disabled && !q.view().hidden && q.calls.request === 0;
}
{
  const p = await page({ existing: true });
  const before = p.view();
  const reposted = p.posts("/api/push/subscribe");
  out.notify_existing_shows_on_and_reposts = before.label === "Notifications on" && !before.hidden
    && reposted.length === 1 && (reposted[0].body || {}).endpoint === ENDPOINT && p.calls.subscribe.length === 0;
  await p.tap();
  const un = p.posts("/api/push/unsubscribe");
  out.notify_off_unsubscribes = before.label === "Notifications on" && p.calls.unsubscribe === 1
    && un.length === 1 && JSON.stringify((un[0] || {}).body) === JSON.stringify({ endpoint: ENDPOINT })
    && p.view().label === "Notify me" && !p.view().disabled && p.calls.request === 0;
}
{
  // item 15: coming back to the page re-reads the subscription (removed in the browser settings)
  const p = await page({ existing: true });
  const before = p.view().label;
  const posts = p.posts("/api/push/subscribe").length;
  p.noSubscription();
  await p.shown(false);
  const hiddenKept = p.view().label;
  await p.shown();
  out.notify_visible_rereads_subscription = before === "Notifications on" && hiddenKept === "Notifications on"
    && p.view().label === "Notify me" && !p.view().disabled && p.posts("/api/push/subscribe").length === posts;
  // and the other way round: a subscription made elsewhere reads on, without a re-POST
  const q = await page();
  const qposts = q.posts("/api/push/subscribe").length;
  q.calls.subscribe.length = 0;
  await q.tap();
  const tapped = q.posts("/api/push/subscribe").length;
  await q.pageshow();
  out.notify_visible_rereads_subscription = out.notify_visible_rereads_subscription && qposts === 0
    && q.view().label === "Notifications on" && q.posts("/api/push/subscribe").length === tapped;
}
{
  // item 15: permission turned to denied while the page was away
  const p = await page({ permission: "default" });
  const before = p.view().label;
  globalThis.Notification.permission = "denied";
  await p.shown();
  out.notify_visible_rereads_permission = before === "Notify me" && p.view().label === "Notifications blocked"
    && p.view().disabled && p.calls.request === 0 && p.posts("/api/push/subscribe").length === 0;
}

// -- #item=<id> --------------------------------------------------------------------------------------
{
  const p = await page({ hash: "#item=OPS-1" });
  const opened = { screens: p.screens(), title: deepText(p.els["panel-title"]) };
  const cleared = JSON.stringify(p.replaced) === JSON.stringify(["/?mode=phone"]) && globalThis.location.hash === "";
  fire(p.els["card-back"], "click");
  await p.hashTo("#item=OPS-2");
  const second = { screens: p.screens(), title: deepText(p.els["panel-title"]) };
  const d = await page({ mode: "desk", hash: "#item=OPS-1" });
  const desk = { panel: (d.els.panel || { hidden: true }).hidden === false, title: deepText(d.els["panel-title"]), replaced: d.replaced };
  out.hash_item_opens_card = opened.screens.card && !opened.screens.list && opened.title.includes("Ship the triage fix")
    && cleared && second.screens.card && second.title.includes("Tidy the runbook") && p.replaced.length === 2
    && desk.panel && desk.title.includes("Ship the triage fix") && desk.replaced.length === 1
    && desk.replaced[0] === "/?mode=desk";
}
{
  const p = await page({ hash: "#item=GONE-9" });
  const first = { screens: p.screens(), replaced: p.replaced.slice(), hash: globalThis.location.hash };
  await p.hashTo("#item=GONE-9");
  out.hash_item_missing = first.screens.list && !first.screens.card && first.hash === ""
    && JSON.stringify(first.replaced) === JSON.stringify(["/?mode=phone"])
    && p.screens().list && !p.screens().card && p.replaced.length === 2 && !p.errorShown()
    && Boolean(p.els.errors.hidden);
}

console.log(JSON.stringify(out));
process.exit(0);
