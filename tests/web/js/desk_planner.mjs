// v0.18.0: the planner in desk.js (desk layout): with /api/planner on, the #planner fold shows each project's row and its
// Pause posts to /api/projects/<slug>/pause; the #status-filter pills narrow the needs list to decisions (Actionable)
// or to the rest (Not actionable). With the planner off (or its read failing) both stay hidden and the lists are
// as before. Usage: node desk_planner.mjs <path to desk.js> <on|off>. Prints one JSON line.
import { pathToFileURL } from "node:url";
import { FakeEventSource, deepText, fakeDocument, fire, installFakeWeb, settle, walk } from "./fakeweb.mjs";

const { clock } = installFakeWeb();
const { els } = fakeDocument();
globalThis.document.documentElement = { dataset: {} };
globalThis.localStorage = { getItem: () => null, setItem: () => {}, removeItem: () => {} };
const ON = process.argv[3] === "on";

function card(question, options, project, kind) {
  return { question, why: "", options, details: "", face_details: false, rough: false, by: "parser",
           meta: { project, kind, source_label: "decision queue", age: "", updated: "", created: "",
                   major: false, series: false } };
}
const YESNO = [{ id: "yes", label: "Yes", recommended: true }, { id: "no", label: "No", recommended: false }];
const OK = [{ id: "ok", label: "OK", recommended: true }];
const items = [
  { id: "OPS-1", title: "OPS-1", kind: "approval", state: "needs-owner", project: "garden-ops", source: "decision-queue",
    body: "", needs_you: true, options: YESNO, updated: "2026-11-27T09:00:00Z", created: "2026-11-27T08:00:00Z",
    extra: {}, card: card("Ship it?", YESNO, "Garden Ops", "approval") },
  { id: "N-1", title: "N-1", kind: "flag", state: "needs-owner", project: "garden-ops", source: "decision-queue",
    body: "", needs_you: true, options: OK, updated: "2026-11-27T10:00:00Z", created: "2026-11-27T08:00:00Z",
    extra: {}, card: card("Backup ran late", OK, "Garden Ops", "flag") },
  { id: "OPS-2", title: "OPS-2", kind: "task", state: "open", project: "garden-ops", source: "orchestrator",
    body: "", needs_you: false, options: [], updated: "2026-11-27T11:00:00Z", created: "2026-11-27T08:00:00Z",
    extra: {}, card: card("Tidy the runbook", [], "Garden Ops", "task") },
];
const planner = { enabled: true, active_days: 7, projects: [
  { slug: "garden-ops", name: "Garden Ops", status: "waiting on you", reason: "1 open card", as_of: "2026-11-27T09:00:00Z",
    paused: false, sources: {}, unknown: ["commit"], cards: 1, sessions: 0 },
  { slug: "nova", name: "Nova", status: "paused", reason: "paused by you", as_of: null, paused: true,
    sources: {}, unknown: ["commit"], cards: 0, sessions: 0 },
] };
const bodies = {
  "/api/status": () => ({ store: "/s", counts: { "needs-owner": 2, open: 1 }, errors: [], ledger: [],
                          planner: ON }),
  "/api/projects": () => [{ slug: "garden-ops", name: "Garden Ops", host: "vps", paused: false },
                          { slug: "nova", name: "Nova", host: "vps", paused: true }],
  "/api/items": () => items,
  "/api/brief": () => ({ date: null, text: "" }),
  "/api/orchestrator": () => ({ enabled: false, state: "off", last_tick: null }),
  "/api/hello": () => ({ device: "desk", kind: "desk", mode: "desk" }),
  "/api/projects/garden-ops/pause": () => ({ slug: "garden-ops", paused: true, changed: true }),
  "/api/planner": () => planner,   // served either way: with the planner off the page must not ask
};
const posts = [];
const gets = [];
let plannerDown = false;   // the planner read fails (a blip)
let pauseRefused = false;  // the pause POST answers 409
globalThis.fetch = async (path, opts = {}) => {
  if ((opts.method || "GET") === "POST" && path !== "/api/hello") posts.push([path, JSON.parse(opts.body || "{}")]);
  else gets.push(path);
  if (path === "/api/planner" && plannerDown) return { status: 500, ok: false, json: async () => ({}) };
  if (path.endsWith("/pause") && pauseRefused) {
    return { status: 409, ok: false, json: async () => ({ error: "project.yml not changed: x" }) };
  }
  const lane = /^\/api\/items\/[^/]+\/lane$/.test(path);
  const body = lane ? { lane: null, offline: false, transcript: [], budget: null }
    : bodies[path] ? bodies[path]() : { error: "not found" };
  const status = lane || bodies[path] ? 200 : 404;
  return { status, ok: status === 200, json: async () => body };
};

await import(pathToFileURL(process.argv[2]).href);
for (let i = 0; i < 6; i++) await settle();
FakeEventSource.instances[0].open();
for (let i = 0; i < 3; i++) await settle();

const hasClass = (n, c) => String(n.className || "").split(/\s+/).includes(c);
const ids = (id) => walk(els[id]).filter((n) => hasClass(n, "row")).map((r) => r.dataset.id);
const pills = () => walk(els["status-filter"]).filter((n) => n.tagName === "BUTTON");
const pill = (name) => pills().find((b) => deepText(b) === name);
const out = {
  plannerHidden: Boolean(els.planner.hidden), filterHidden: Boolean(els["status-filter"].hidden),
  rows: walk(els.planner).filter((n) => hasClass(n, "planner-row")).map((r) => deepText(r)),
  pills: pills().map((b) => [deepText(b), b.attrs["aria-pressed"]]),
  needsAll: ids("needs"),
};
if (ON) {
  fire(pill("Actionable"), "click");
  for (let i = 0; i < 2; i++) await settle();
  out.needsActionable = ids("needs");
  out.flowActionable = ids("flow");
  out.pressed = pill("Actionable").attrs["aria-pressed"];
  fire(pill("Not actionable"), "click");
  for (let i = 0; i < 2; i++) await settle();
  out.needsNot = ids("needs");
  out.flowNot = ids("flow");
  fire(pill("All"), "click");
  for (let i = 0; i < 2; i++) await settle();
  out.needsBack = ids("needs");
  const pause = walk(els.planner).find((n) => n.tagName === "BUTTON" && deepText(n) === "Pause");
  fire(pause, "click");
  for (let i = 0; i < 6; i++) await settle();
  out.posts = posts;
  // a failed planner read keeps the last view and the chosen status filter
  fire(pill("Actionable"), "click");
  for (let i = 0; i < 2; i++) await settle();
  plannerDown = true;
  const before = gets.filter((p) => p === "/api/planner").length;
  FakeEventSource.instances[0].message({ type: "change", kind: "item", key: "OPS-1", state: "needs-owner" });
  clock.advance(300);
  for (let i = 0; i < 8; i++) await settle();
  out.blipRead = gets.filter((p) => p === "/api/planner").length - before;
  out.afterBlip = { pressed: pill("Actionable").attrs["aria-pressed"], needs: ids("needs"),
                    plannerHidden: Boolean(els.planner.hidden) };
  plannerDown = false;
  // a refused pause says so in the fold
  pauseRefused = true;
  const again = walk(els.planner).find((n) => n.tagName === "BUTTON" && deepText(n) === "Pause");
  fire(again, "click");
  for (let i = 0; i < 6; i++) await settle();
  out.pauseError = walk(els.planner).filter((n) => hasClass(n, "planner-error")).map((n) => deepText(n));
}
out.plannerGets = gets.filter((p) => p === "/api/planner").length;
console.log(JSON.stringify(out));
