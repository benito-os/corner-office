// sw.js (the phone's service worker) in a vm context with a fake self, registration, clients and caches.
// Usage: node sw_push.mjs <path to sw.js>. Prints one JSON line: {case name: true|false}.
import { readFileSync } from "node:fs";
import vm from "node:vm";

const SOURCE = readFileSync(process.argv[2], "utf-8");
const ORIGIN = "https://box.example";

function loadWorker({ windows = [], cacheNames = [], network = async () => "network" } = {}) {
  const listeners = {};
  const log = { shown: [], opened: [], cached: [], deleted: [], skipWaiting: 0, claimed: 0, matched: [] };
  const caches = {
    open: async (name) => ({ addAll: async (urls) => { log.cached.push({ name, urls }); } }),
    keys: async () => cacheNames,
    delete: async (name) => { log.deleted.push(name); return true; },
    match: async (request) => { log.matched.push(typeof request === "string" ? request : request.url); return "cached"; },
  };
  const clients = {
    matchAll: async (opts) => { log.matchAllOpts = opts; return windows; },
    openWindow: async (url) => { log.opened.push(url); return null; },
    claim: async () => { log.claimed += 1; },
  };
  const registration = {
    scope: `${ORIGIN}/`,
    showNotification: async (title, options) => { log.shown.push({ title, options }); },
  };
  const self = {
    addEventListener: (type, fn) => { (listeners[type] ||= []).push(fn); },
    skipWaiting: async () => { log.skipWaiting += 1; },
    registration, clients, caches, location: new URL(`${ORIGIN}/static/sw.js`),
  };
  const context = vm.createContext({ self, registration, clients, caches, URL, console, location: self.location,
                                     fetch: network, Response: { error: () => "response-error" } });
  context.self = Object.assign(context, self);   // a worker's global object is self
  vm.runInContext(SOURCE, context, { filename: "sw.js" });
  async function dispatch(type, fields = {}) {
    const waits = [];
    const event = { ...fields, responded: null,
      waitUntil: (p) => { waits.push(p); },
      respondWith: (r) => { event.responded = r; } };
    for (const fn of listeners[type] || []) fn(event);
    await Promise.all(waits);
    if (event.responded) event.response = await event.responded;
    return event;
  }
  return { dispatch, log };
}

function windowClient(url) {
  const c = { url, type: "window", focused: 0, navigated: [] };
  c.focus = async () => { c.focused += 1; return c; };
  c.navigate = async (to) => { c.navigated.push(to); return c; };
  return c;
}

function notification(data) {
  const n = { data, closed: 0 };
  n.close = () => { n.closed += 1; };
  return n;
}

const out = {};

{  // install caches exactly the shell and skips waiting; activate claims and drops other caches
  // v0.14.4: v3 adds the offline page; v0.14.6: v4, the offline page retries by itself
  const { dispatch, log } = loadWorker({ cacheNames: ["dragonos-shell-v4", "dragonos-shell-v3", "other"] });
  await dispatch("install");
  out.install_caches_shell = log.cached.length === 1 && log.cached[0].name === "dragonos-shell-v4"
    && JSON.stringify([...log.cached[0].urls].sort()) === JSON.stringify(
      ["/static/icon-192.png", "/static/icon-512.png", "/static/manifest.webmanifest", "/static/offline.html"])
    && log.skipWaiting === 1;
  await dispatch("activate");
  out.activate_claims_and_prunes = log.claimed === 1
    && JSON.stringify([...log.deleted].sort()) === JSON.stringify(["dragonos-shell-v3", "other"]);
}

{  // a well-formed payload: one notification, tagged, carrying its url
  const { dispatch, log } = loadWorker();
  const payload = { title: "DragonOS", body: "2 need you · first: Approve the deploy",
                    tag: "dragonos-needs-you", url: "/?mode=phone#item=OPS-1" };
  await dispatch("push", { data: { json: () => payload, text: () => JSON.stringify(payload) } });
  const n = log.shown[0];
  out.push_shows_one_tagged_notice = log.shown.length === 1 && n.title === "DragonOS"
    && n.options.body === payload.body && n.options.tag === "dragonos-needs-you" && n.options.renotify === true
    && n.options.icon === "/static/icon-192.png" && n.options.data.url === payload.url
    && JSON.stringify(Object.keys(n.options.data)) === JSON.stringify(["url"]);
}

{  // a payload that does not parse (and one with no data at all): the fixed fallback notice
  const { dispatch, log } = loadWorker();
  await dispatch("push", { data: { json: () => { throw new SyntaxError("bad"); }, text: () => "{bad" } });
  await dispatch("push", { data: null });
  out.push_bad_payload_fallback = log.shown.length === 2 && log.shown.every((n) =>
    n.title === "DragonOS" && n.options.body === "Something needs you" && n.options.data.url === "/?mode=phone"
    && n.options.tag === "dragonos-needs-you" && n.options.renotify === true);
}

{  // a tap with a phone window open: close, focus that window, navigate it to the resolved url
  const open = windowClient(`${ORIGIN}/?mode=phone`);
  const foreign = windowClient("https://elsewhere.example/");
  const { dispatch, log } = loadWorker({ windows: [foreign, open] });
  const n = notification({ url: "/?mode=phone#item=OPS-1" });
  await dispatch("notificationclick", { notification: n });
  out.click_focuses_and_navigates_open_client = n.closed === 1 && open.focused === 1
    && JSON.stringify(open.navigated) === JSON.stringify([`${ORIGIN}/?mode=phone#item=OPS-1`])
    && foreign.focused === 0 && foreign.navigated.length === 0 && log.opened.length === 0
    && log.matchAllOpts?.type === "window";
}

{  // a tap whose window rejects navigate() (not controlled by this worker): focus it, then open a window
  const open = windowClient(`${ORIGIN}/?mode=phone`);
  open.navigate = async () => { throw new TypeError("not controlled"); };
  const { dispatch, log } = loadWorker({ windows: [open] });
  const n = notification({ url: "/?mode=phone#item=OPS-1" });
  await dispatch("notificationclick", { notification: n });
  out.click_navigate_rejects_opens_window = n.closed === 1 && open.focused === 1
    && JSON.stringify(log.opened) === JSON.stringify([`${ORIGIN}/?mode=phone#item=OPS-1`]);
}

{  // a tap with no window open: open one at the url resolved against the scope
  const { dispatch, log } = loadWorker();
  const n = notification({ url: "/?mode=phone#item=OPS-1" });
  await dispatch("notificationclick", { notification: n });
  out.click_opens_window_when_none = n.closed === 1
    && JSON.stringify(log.opened) === JSON.stringify(["https://box.example/?mode=phone#item=OPS-1"]);
}

{  // fetch: the shell files come from the cache; anything else is left to the network (no respondWith)
  const { dispatch, log } = loadWorker();
  const api = await dispatch("fetch", { request: { url: `${ORIGIN}/api/items`, method: "GET" } });
  const page = await dispatch("fetch", { request: { url: `${ORIGIN}/?mode=phone`, method: "GET" } });
  const icon = await dispatch("fetch", { request: { url: `${ORIGIN}/static/icon-192.png`, method: "GET" } });
  out.fetch_passes_other_requests = api.responded === null && page.responded === null;
  out.fetch_serves_shell_from_cache = icon.response === "cached" && log.matched.length === 1;
}

{  // v0.14.4: a page open goes to the network; only when that fails, the cached offline page answers
  const ok = loadWorker();
  const nav = await ok.dispatch("fetch", { request: { url: `${ORIGIN}/?mode=phone`, method: "GET", mode: "navigate" } });
  const offline = loadWorker({ network: async () => { throw new TypeError("Failed to fetch"); } });
  const down = await offline.dispatch("fetch", { request: { url: `${ORIGIN}/?mode=phone#item=X-1`, method: "GET",
                                                            mode: "navigate" } });
  const api = await offline.dispatch("fetch", { request: { url: `${ORIGIN}/api/items`, method: "GET", mode: "cors" } });
  const away = await offline.dispatch("fetch", { request: { url: "https://other.example/", method: "GET",
                                                             mode: "navigate" } });
  out.navigate_network_first = nav.response === "network" && ok.log.matched.length === 0;
  out.navigate_offline_page_on_failure = down.response === "cached"
    && JSON.stringify(offline.log.matched) === JSON.stringify(["/static/offline.html"])
    && api.responded === null && away.responded === null;
}

{  // v0.14.6: the proxy's 502/503/504 for a page open (the box restarting) gets the offline page; a 500 or a 404 from
   // the desk itself goes through
  const answers = { 502: null, 503: null, 504: null, 500: null, 404: null };
  for (const code of Object.keys(answers)) {
    const w = loadWorker({ network: async () => ({ status: Number(code), tag: "network" }) });
    const r = await w.dispatch("fetch", { request: { url: `${ORIGIN}/?mode=phone`, method: "GET", mode: "navigate" } });
    answers[code] = r.response === "cached" ? "offline" : (r.response && r.response.tag) || String(r.response);
  }
  out.navigate_offline_page_on_proxy_down = answers[502] === "offline" && answers[503] === "offline"
    && answers[504] === "offline" && answers[500] === "network" && answers[404] === "network";
}

console.log(JSON.stringify(out));
process.exit(0);
