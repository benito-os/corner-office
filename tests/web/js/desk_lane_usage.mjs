// v0.12.0 D6: the desk's lane line adds "usage $a of $b" (API-equivalent) when the project has a usage
// ceiling; ceiling 0 (off) or no usage figure leaves the line as before.
// Usage: node desk_lane_usage.mjs <path to desk.js>. Prints one JSON line.
import { pathToFileURL } from "node:url";
import { FakeEventSource, fakeDocument, installFakeWeb, settle } from "./fakeweb.mjs";

installFakeWeb();
const { els, listeners } = fakeDocument();
const items = ["X-1", "X-2", "X-3", "X-4"].map((id, n) => (
  { id, title: `t${n}`, kind: "task", state: "open", project: "p", options: [], updated: `u${n}` }));
const budget = { host: "vps", live: 1, max: 2, today: 3, ceiling: 15 };
const lane = (id) => ({ item_id: id, host: "vps", cwd: "", state: "idle", turns: 1, pending: null });
const lanes = {
  "X-1": { lane: lane("X-1"), offline: false, transcript: [], budget, usage: { today: 0.031, ceiling: 0.05 } },
  "X-2": { lane: lane("X-2"), offline: false, transcript: [], budget, usage: { today: 0.5, ceiling: 0 } },
  "X-3": { lane: lane("X-3"), offline: false, transcript: [], budget },
  "X-4": { lane: lane("X-4"), offline: true, transcript: [], budget: null, usage: { today: 1.2, ceiling: 2 } },
};
const bodies = {
  "/api/status": () => ({ store: "", counts: {}, errors: [], ledger: [], lanes: budget, hosts: {} }),
  "/api/projects": () => [{ slug: "p", name: "P", host: "vps", needs_input: 0 }],
  "/api/items": () => items,
  "/api/brief": () => ({ date: null, text: "" }),
  "/api/orchestrator": () => ({ enabled: false, state: "off" }),
  "/api/hello": () => ({ device: "desk", kind: "desk", mode: "desk" }),
};
globalThis.fetch = async (path) => {
  const m = /^\/api\/items\/([^/]+)\/lane$/.exec(path);
  const body = m ? lanes[m[1]] : bodies[path] ? bodies[path]() : { error: "not found" };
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
  return { text: els["lane-budget"].textContent, hidden: Boolean(els["lane-budget"].hidden) };
}

const cases = {};
cases.lane_usage_line = { set: await open("X-1"), off: await open("X-2"), none: await open("X-3"),
                          remote: await open("X-4") };
console.log(JSON.stringify({ cases }));
process.exit(0);
