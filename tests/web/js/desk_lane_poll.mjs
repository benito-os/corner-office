// desk.js: with the stream up, the open panel polls its lane only while the lane is busy
// (running, or a pending prompt); an idle lane polls only while the stream is down.
// Usage: node desk_lane_poll.mjs <path to desk.js>. Prints one JSON line.
import { pathToFileURL } from "node:url";
import { FakeEventSource, fakeDocument, installFakeWeb, settle } from "./fakeweb.mjs";

const { clock } = installFakeWeb();
const { listeners } = fakeDocument();
const item = { id: "X-1", title: "t", kind: "task", state: "open", options: [], updated: "u1" };
let lane = { item_id: "X-1", state: "idle", host: "laptop", turns: 1, pending: null };
let laneGets = 0;
const bodies = {
  "/api/status": () => ({ store: "", counts: {}, errors: [], ledger: [] }),
  "/api/projects": () => [],
  "/api/items": () => [item],
  "/api/brief": () => ({ date: null, text: "" }),
  "/api/orchestrator": () => ({ enabled: false, state: "off" }),
  "/api/hello": () => ({ device: "desk", kind: "desk", mode: "desk" }),
  "/api/items/X-1/lane": () => { laneGets += 1; return { lane, offline: false, transcript: [], budget: null }; },
};
globalThis.fetch = async (path) => {
  const body = bodies[path] ? bodies[path]() : { error: "not found" };
  const status = bodies[path] ? 200 : 404;
  return { status, ok: status === 200, json: async () => body };
};

await import(pathToFileURL(process.argv[2]).href);
for (let i = 0; i < 5; i++) await settle();
const es = FakeEventSource.instances[0];
es.open();
for (let i = 0; i < 3; i++) await settle();

// Open the panel for X-1 (a click on its row).
const row = { dataset: { id: "X-1" } };
for (const fn of listeners.click || []) fn({ target: { closest: (sel) => (sel === ".row" ? row : null) } });
for (let i = 0; i < 3; i++) await settle();

async function gets(ms) {
  const before = laneGets;
  for (let t = 0; t < ms; t += 1000) {
    clock.advance(1000);
    for (let i = 0; i < 3; i++) await settle();
  }
  return laneGets - before;
}

const opened = laneGets;                // the panel's first GET
const idleUp = await gets(9000);        // idle lane, stream up: no polling
lane = { ...lane, state: "running" };
es.message({ type: "change", kind: "lane", key: "X-1", state: "running" });   // refreshLane
for (let i = 0; i < 3; i++) await settle();
const runningUp = await gets(9000);     // running lane, stream up: 3 polls
lane = { ...lane, state: "idle", pending: { id: "p1", kind: "permission", tool: "Bash", input: {} } };
await gets(3000);                       // one poll picks up the pending prompt
const pendingUp = await gets(9000);
lane = { ...lane, pending: null };
await gets(3000);                       // one poll sees the prompt answered
const idleUpAgain = await gets(9000);
es.error(false);                        // the stream is down (browser retrying)
await settle();
const idleDown = await gets(9000);

console.log(JSON.stringify({ opened, idleUp, runningUp, pendingUp, idleUpAgain, idleDown }));
process.exit(0);
