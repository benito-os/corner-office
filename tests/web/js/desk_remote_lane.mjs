// Plan 5 Task 5: desk.js shows a remote lane host's lanes and the status band line per remote host:
// a requested lane reads "waiting for the laptop", a stale request says the laptop never took it, and the
// band says "laptop: away (last seen HH:MM)" and "laptop: n starts today".
// Usage: node desk_remote_lane.mjs <path to desk.js>. Prints one JSON line.
import { pathToFileURL } from "node:url";
import { FakeEventSource, fakeDocument, installFakeWeb, settle } from "./fakeweb.mjs";

process.env.TZ = "UTC";   // last_seen is UTC; the band shows local HH:MM
installFakeWeb();
const { els, listeners } = fakeDocument();
const items = [
  { id: "X-1", title: "t1", kind: "task", state: "open", project: "p", options: [], updated: "u1" },
  { id: "X-2", title: "t2", kind: "task", state: "open", project: "p", options: [], updated: "u2" },
];
const lanes = {
  "X-1": { lane: { item_id: "X-1", host: "laptop", cwd: "", state: "requested", turns: 0, pending: null },
           offline: true, transcript: [], budget: null },
  "X-2": { lane: { item_id: "X-2", host: "laptop", cwd: "", state: "stopped", turns: 0, pending: null },
           offline: true, budget: null,
           transcript: [{ kind: "note", text: "lane request stale: the laptop did not pick it up in 24 h" }] },
};
const bodies = {
  "/api/status": () => ({
    store: "", counts: {}, errors: [], ledger: [],
    lanes: { host: "vps", live: 0, max: 2, today: 0, ceiling: 15,
             remote: { laptop: { connected: false, last_seen: "2026-10-29T09:15:42Z", today: 2 } } },
    hosts: { laptop: { connected: false, last_seen: "2026-10-29T09:15:42Z" } },
  }),
  "/api/projects": () => [{ slug: "p", name: "P", host: "laptop", needs_input: 0 }],
  "/api/items": () => items,
  "/api/brief": () => ({ date: null, text: "" }),
  "/api/orchestrator": () => ({ enabled: false, state: "off" }),
  "/api/hello": () => ({ device: "desk", kind: "desk", mode: "desk" }),
};
globalThis.fetch = async (path) => {
  const lane = /^\/api\/items\/([^/]+)\/lane$/.exec(path);
  const body = lane ? lanes[lane[1]] : bodies[path] ? bodies[path]() : { error: "not found" };
  const status = body && !body.error ? 200 : 404;
  return { status, ok: status === 200, json: async () => body };
};

await import(pathToFileURL(process.argv[2]).href);
for (let i = 0; i < 5; i++) await settle();
FakeEventSource.instances[0].open();
for (let i = 0; i < 3; i++) await settle();

async function open(id) {
  const row = { dataset: { id } };
  for (const fn of listeners.click || []) fn({ target: { closest: (sel) => (sel === ".row" ? row : null) } });
  for (let i = 0; i < 3; i++) await settle();
  return { status: els["lane-status"].textContent, startHidden: Boolean(els["lane-start"].hidden),
           stopHidden: Boolean(els["lane-stop"].hidden) };
}

const band = (els.hosts.children || []).map((c) => (c.children || []).map((x) => x.textContent).join(""));
const requested = await open("X-1");
const stale = await open("X-2");
console.log(JSON.stringify({ band, bandHidden: Boolean(els.hosts.hidden), requested, stale }));
process.exit(0);
