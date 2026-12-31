// v0.13.0 Task 18: desk.js on the phone composes the one list: Needs you = items first, then session rows;
// a Sessions group (pinned Dragon first) sits in the same list (no tabs); a session change frame re-reads both
// routes; #session=<sid> opens the thread; an inline answer posts to /api/sessions/<sid>/reply.
// Usage: node sessions_phone.mjs <path to desk.js>. Prints one JSON line.
import { pathToFileURL } from "node:url";
import { FakeEventSource, deepText, fakeDocument, fire, installFakeWeb, settle, walk } from "./fakeweb.mjs";

const { clock } = installFakeWeb();
const { els, listeners } = fakeDocument();
globalThis.document.documentElement = { dataset: { mode: "phone" } };
globalThis.localStorage = { getItem: () => null, setItem: () => {}, removeItem: () => {} };
globalThis.location = { hash: "#session=S-3", pathname: "/", search: "", href: "http://x/" };
globalThis.history = { replaceState() {} };

function card(question, project, kind) {
  return { question, why: "", options: [], details: "", face_details: false, rough: false, by: "parser",
           meta: { project, kind, source_label: "decision queue", age: "", updated: "", created: "", major: false,
                   series: false } };
}
const items = [
  { id: "OPS-1", title: "OPS-1 · Ship it", kind: "approval", state: "needs-owner", project: "garden-ops",
    source: "decision-queue", body: "", needs_you: true, options: [{ id: "yes", label: "Approve" }],
    updated: "2026-10-30T09:00:00Z", created: "2026-10-30T09:00:00Z", extra: {}, card: card("Ship it?", "Garden Ops", "approval") },
];
const TICK = new Date(Date.now() - 60 * 1000).toISOString();
let sessionsView = { pinned: { sid: "S-0", name: "Dragon", host: "box", folder: "", mode: "ask", state: "idle",
    item_id: null, last_line: "hello", age: 60, waits_on_owner: false },
  live: [], recent: [], more: 0, memory_line: "memory: 1 conflict kept" };
let sessionsNeeds = [{ ref: "S-2", sid: "S-2", name: "Ops sweep",
  card: { id: "p1", kind: "permission", tool: "Bash", created: "2026-11-07T08:00:00Z" } },
  { ref: "OPS-1", item_id: "OPS-1", name: "Ship it",
    card: { id: "p0", kind: "permission", tool: "Edit", created: "2026-11-07T07:00:00Z" } }];
const hits = [];
const posts = [];
const bodies = {
  "/api/status": () => ({ store: "/s", counts: {}, errors: [], ledger: [], hosts: { box: { connected: false }, laptop: { connected: false } }, lanes: { remote: {} } }),
  "/api/projects": () => [{ slug: "garden-ops", name: "Garden Ops", host: "vps" }],
  "/api/items": () => items,
  "/api/brief": () => ({ date: "2026-10-30", text: "" }),
  "/api/orchestrator": () => ({ enabled: true, state: "idle", last_tick: TICK }),
  "/api/hello": () => ({ device: "phone", kind: "phone", mode: "phone" }),
  "/api/sessions": () => sessionsView,
  "/api/sessions?needs=owner": () => sessionsNeeds,
  "/api/sessions/S-3": () => ({ session: { sid: "S-3", name: "Laptop fix", host: "laptop", folder: "x", mode: "ask",
    state: "idle", item_id: "", pinned: false, ring_anyway: false, pending: null, end_cards: [] },
    entries: [{ n: 1, kind: "text", text: "Ready." }], partial: null }),
};
globalThis.fetch = async (path, opts = {}) => {
  if (opts.method === "POST") {
    posts.push([path, JSON.parse(opts.body)]);
    if (path === "/api/sessions") return { status: 201, ok: true, json: async () => ({ sid: "S-9", state: "starting" }) };
    if (path.endsWith("/mode")) return { status: 200, ok: true, json: async () => ({ lane_mode: "auto" }) };
    return { status: 200, ok: true, json: async () => ({ answer: {} }) };
  }
  hits.push(path);
  const body = bodies[path] ? bodies[path]() : { error: "not found" };
  const status = bodies[path] ? 200 : 404;
  return { status, ok: status === 200, json: async () => body };
};

// Task 19 converted this: desk.js registers the real thread screen, so the thread that opened is the one watched
const threads = () => posts.filter(([p]) => /^\/api\/sessions\/[^/]+\/watch$/.test(p)).map(([p]) => p.split("/")[3]);
await import(pathToFileURL(process.argv[2]).href);
for (let i = 0; i < 8; i++) await settle();
FakeEventSource.instances[0].open();
for (let i = 0; i < 6; i++) await settle();
clock.advance(0);

const hasClass = (n, c) => String(n.className || "").split(/\s+/).includes(c);
const list = () => els["phone-list"];
const band = () => walk(list()).find((n) => hasClass(n, "needs-band"));
const bandRows = () => walk(band()).filter((n) => hasClass(n, "row")).map((r) => ({
  id: r.dataset.id || null, sid: r.dataset.sid || null }));
const sectionsOf = () => (list().children || []).map((n) => n.className);
// v0.14.5: the Dragon is a button on the glance bar (#glance), not a strip in the list
const dragonBtn = () => walk(els["glance"]).find((n) => hasClass(n, "gl-dragon"));
const first = { status: deepText(els["phone-status"]), strip: deepText(dragonBtn()),
   foot: deepText(els["foot-status"]), hosts: deepText(els["glance-hosts"]),
   band: bandRows(), sections: sectionsOf(), sessionsText: deepText(walk(list()).find((n) => hasClass(n, "sessions-group"))),
  hits: hits.filter((h) => h.startsWith("/api/sessions")).length, threads: threads(),
  threadRead: hits.includes("/api/sessions/S-3"), screen: globalThis.document.documentElement.dataset.screen };

// a record card raised with no frame: a session change frame brings it in
sessionsNeeds = [...sessionsNeeds, { ref: "S-4", sid: "S-4", name: "Pebble", card: { id: "r1", kind: "record",
  title: "Record Pebble?", options: ["record_all", "record_none"] } }];
FakeEventSource.instances[0].message({ type: "change", kind: "session", key: "S-4" });
for (let i = 0; i < 4; i++) await settle();
clock.advance(400);
for (let i = 0; i < 8; i++) await settle();
const afterFrame = bandRows();

// inline answer
const chip = walk(band()).find((n) => hasClass(n, "answer") && deepText(n) === "Allow");
fire(chip, "click");
for (let i = 0; i < 6; i++) await settle();

const answerPosts = posts.slice();

// v0.13.1 H7: the list is inert while the thread is open; Back frees it; the sheet makes it inert again and a
// tap on the scrim (the layer itself) cancels
const group = () => walk(list()).find((n) => hasClass(n, "sessions-group"));
const listScreen = els["list-screen"];
const inert = { thread: listScreen.inert, threadAria: listScreen.attrs["aria-hidden"] };
fire(walk(els["thread-screen"]).find((n) => n.tagName === "BUTTON" && deepText(n) === "Back"), "click");
for (let i = 0; i < 4; i++) await settle();
inert.list = listScreen.inert;
fire(walk(group()).find((n) => hasClass(n, "new-session")), "click");
inert.sheet = listScreen.inert;
inert.sheetAria = listScreen.attrs["aria-hidden"];
fire(els["session-sheet"], "click");
inert.scrim = { hidden: els["session-sheet"].hidden, inert: listScreen.inert };

// Task 19: "New session" opens the sheet; Start posts /api/sessions and opens the new thread (no /send)
fire(walk(group()).find((n) => hasClass(n, "new-session")), "click");
const sheetLayer = els["session-sheet"];
const sheetShown = !sheetLayer.hidden;
// H7: the sheet opens on a known folder; a new one is the "New folder…" chip
fire(walk(sheetLayer).find((n) => hasClass(n, "folder-chip") && deepText(n) === "New folder…"), "click");
const folderInput = walk(sheetLayer).find((n) => hasClass(n, "new-folder"));
folderInput.value = "pebble";
fire(folderInput, "input");
fire(walk(sheetLayer).find((n) => n.tagName === "BUTTON" && deepText(n) === "Start"), "click");
for (let i = 0; i < 8; i++) await settle();
const sheet = { shown: sheetShown, closed: sheetLayer.hidden, threads: threads(),
  start: posts.filter(([p]) => p === "/api/sessions"), sends: posts.filter(([p]) => p.endsWith("/send")).length };

// Task 19: the item card's lane mode chip posts /api/items/<id>/mode
const row = walk(band()).find((n) => n.tagName === "BUTTON" && n.dataset && n.dataset.id === "OPS-1");
for (const fn of listeners.click || []) fn({ target: { closest: () => row } });   // the page's row delegate
for (let i = 0; i < 6; i++) await settle();
const modeBox = els["lane-mode"];
const modeChips = walk(modeBox).filter((n) => n.tagName === "BUTTON").map(deepText);
fire(walk(modeBox).find((n) => n.tagName === "BUTTON" && deepText(n) === "auto"), "click");
for (let i = 0; i < 6; i++) await settle();
const mode = { chips: modeChips, posts: posts.filter(([p]) => p.endsWith("/mode")) };

// final review I-3: /api/status says the Dragon host is silent past the lease window: the next load's strip says
// offline; a poll again brings the state word back
const statusOf = bodies["/api/status"];
const stripOf = dragonBtn;
const offline = {};
for (const [key, dragon] of [["off", { polled_s: 95, offline: true, silence_s: 90 }],
                             ["back", { polled_s: 3, offline: false, silence_s: 90 }]]) {
  bodies["/api/status"] = () => ({ ...statusOf(), dragon });
  FakeEventSource.instances[0].message({ type: "change", kind: "item", key: "OPS-1" });
  clock.advance(400);
  for (let i = 0; i < 8; i++) await settle();
  offline[key] = { cls: stripOf().className, text: deepText(stripOf()) };
}

console.log(JSON.stringify({ first, afterFrame, posts: answerPosts, sheet, mode, inert, offline }));
process.exit(0);
