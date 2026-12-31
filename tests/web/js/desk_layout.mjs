// Plan 5c Task 8: the minimal desk. Rows show card questions (never ids), needs-you first then newest; the
// project filter pills narrow every list; the card panel renders through card.js (recommended first with its
// tag, #panel-why = card.why, the raw body only inside #panel-details); option picks go through card.js, not
// a document delegate; a change frame re-renders the open panel only while it is untouched (C13); the brief
// renders as nodes in #brief-band (open on its day) and its item links open the card; the theme toggle
// persists inside try/catch. Usage: node desk_layout.mjs <path to desk.js>. Prints one JSON line.
import { pathToFileURL } from "node:url";
import { FakeEventSource, deepText, fakeDocument, fire, installFakeWeb, settle, walk } from "./fakeweb.mjs";

const { clock } = installFakeWeb();
const { els, listeners } = fakeDocument();
const root = { dataset: {} };
globalThis.document.documentElement = root;
const store = new Map();
let storageBroken = false;
globalThis.localStorage = {
  getItem: (k) => { if (storageBroken) throw new Error("denied"); return store.has(k) ? store.get(k) : null; },
  setItem: (k, v) => { if (storageBroken) throw new Error("denied"); store.set(k, String(v)); },
  removeItem: (k) => { store.delete(k); },
};

const pad = (n) => String(n).padStart(2, "0");
const now = new Date();
const TODAY = `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`;
const RAW = "OPS-1 · Ship the triage fix · proposed: approve · nonce: ZZ14";

function card(question, why, options, details, project, kind = "approval") {
  return { question, why, options, details, face_details: false, rough: false, by: "parser",
           meta: { project, kind, source_label: "decision queue", age: "", updated: "", created: "",
                   major: false, series: false } };
}
const OPS1_OPTIONS = [
  { id: "yes", label: "Approve", description: "Ship it today.", recommended: false },
  { id: "hold", label: "Hold", description: "Keep it as is.", recommended: true },
  { id: "no", label: "Reject", recommended: false },
];
let ops1Why = "Tests are green; the routine waits on you.";
let ops1Updated = "2026-10-30T09:00:00Z";
const items = () => [
  { id: "OPS-1", title: "OPS-1 · Ship the triage fix · proposed: approve", kind: "approval",
    state: "needs-owner", project: "garden-ops", source: "decision-queue", body: RAW, needs_you: true,
    options: OPS1_OPTIONS, updated: ops1Updated, created: "2026-10-01T09:00:00Z", extra: {},
    card: card("Ship the triage fix?", ops1Why, OPS1_OPTIONS, RAW, "Garden Ops") },
  { id: "NOVA-s6-q-blue", title: "NOVA-s6-q-blue", kind: "ask", state: "needs-owner", project: "nova",
    source: "nova", body: "raw nova body", needs_you: true, updated: "2026-10-30T10:00:00Z",
    created: "2026-10-29T09:00:00Z", extra: {},
    options: [{ id: "a", label: "light blue", recommended: true }, { id: "b", label: "dark blue" }],
    card: card("Which blue goes in the set?", "Photo 6 has two versions.",
      [{ id: "a", label: "light blue", recommended: true }, { id: "b", label: "dark blue", recommended: false }],
      "raw nova body", "Nova icon pack", "ask") },
  { id: "OPS-2", title: "OPS-2 tidy", kind: "task", state: "open", project: "garden-ops", source: "orchestrator",
    body: "", needs_you: false, options: [], updated: "2026-10-30T11:00:00Z", created: "2026-10-30T08:00:00Z",
    extra: {}, card: card("Tidy the runbook", "", [], "", "Garden Ops", "task") },
  { id: "LIB-3", title: "LIB-3 proposal", kind: "proposal", state: "open", project: "rec", source: "decision-queue",
    body: "", needs_you: false, options: [], updated: "2026-10-29T11:00:00Z", created: "2026-10-29T08:00:00Z",
    extra: {}, card: card("Move the shed first?", "", [], "", "Town library", "proposal") },
];
const bodies = {
  "/api/status": () => ({ store: "/s", counts: { "needs-owner": 2, open: 2 }, errors: [], ledger: [] }),
  "/api/projects": () => [{ slug: "garden-ops", name: "Garden Ops", host: "vps" },
                          { slug: "nova", name: "Nova icon pack", host: "vps" },
                          { slug: "rec", name: "Town library", host: "vps" },
                          { slug: "idle", name: "Idle project", host: "vps" }],
  "/api/items": () => items(),
  "/api/brief": () => ({ date: TODAY, text: "# Overnight\n- shipped **OPS-1** fine\n- quiet\n\nAll `calm` here." }),
  "/api/orchestrator": () => ({ enabled: true, state: "idle", last_tick: null }),
  "/api/hello": () => ({ device: "desk", kind: "desk", mode: "desk" }),
};
globalThis.fetch = async (path) => {
  const lane = /^\/api\/items\/[^/]+\/lane$/.test(path);
  const body = lane ? { lane: null, offline: false, transcript: [], budget: null }
    : bodies[path] ? bodies[path]() : { error: "not found" };
  const status = lane || bodies[path] ? 200 : 404;
  return { status, ok: status === 200, json: async () => body };
};

await import(pathToFileURL(process.argv[2]).href);
for (let i = 0; i < 6; i++) await settle();
const es = FakeEventSource.instances[0];
es.open();
for (let i = 0; i < 3; i++) await settle();

const rowsOf = (id) => walk(els[id]).filter((n) => String(n.className || "").split(" ").includes("row"));
const listView = (id) => rowsOf(id).map((r) => ({ id: r.dataset.id, text: deepText(r) }));
const hasClass = (n, c) => String(n.className || "").split(/\s+/).includes(c);
const find = (node, c) => walk(node).find((n) => hasClass(n, c));
const optionButtons = () => walk(els.options).filter((n) => hasClass(n, "opt"));
const optView = () => optionButtons().map((b) => ({
  id: b.dataset.option, num: deepText(find(b, "num")), label: deepText(find(b, "label")),
  tag: find(b, "tag-rec") ? deepText(find(b, "tag-rec")) : null, pressed: b.attrs["aria-pressed"] }));
async function openRow(id) {
  const row = rowsOf("needs").concat(rowsOf("flow"), rowsOf("proposals")).find((r) => r.dataset.id === id)
    || { dataset: { id } };
  for (const fn of listeners.click || []) fn({ target: { closest: (sel) => (sel === ".row" ? row : null) } });
  for (let i = 0; i < 3; i++) await settle();
}
async function changeFrame(key) {
  es.message({ type: "change", kind: "item", key, state: "needs-owner" });
  clock.advance(300);
  for (let i = 0; i < 8; i++) await settle();
}

// -- list ------------------------------------------------------------------------------------------
const list = {
  needs: listView("needs"), flow: listView("flow"), proposals: listView("proposals"),
  counts: deepText(els.counts), needsN: deepText(els["needs-n"]),
  pills: walk(els.filter).filter((n) => n.tagName === "BUTTON").map((b) => deepText(b)),
};

// -- filter ----------------------------------------------------------------------------------------
const pill = (name) => walk(els.filter).find((n) => n.tagName === "BUTTON" && deepText(n) === name);
fire(pill("Garden Ops"), "click");
for (let i = 0; i < 2; i++) await settle();
const filtered = { needs: listView("needs").map((r) => r.id), flow: listView("flow").map((r) => r.id),
  proposals: listView("proposals").map((r) => r.id), pressed: pill("Garden Ops").attrs["aria-pressed"],
  allPressed: pill("All projects").attrs["aria-pressed"], needsN: deepText(els["needs-n"]) };
fire(pill("All projects"), "click");
for (let i = 0; i < 2; i++) await settle();
const unfiltered = { needs: listView("needs").map((r) => r.id), flow: listView("flow").map((r) => r.id) };

// -- panel -----------------------------------------------------------------------------------------
await openRow("OPS-1");
const outside = ["panel-title", "panel-why", "panel-meta", "options", "panel-body"].map((id) => deepText(els[id]));
const panel = {
  hidden: Boolean(els.panel.hidden), title: deepText(els["panel-title"]), why: deepText(els["panel-why"]),
  options: optView(), details: deepText(els["panel-details"]), rawOutside: outside.some((t) => t.includes(RAW)),
  answerDisabled: Boolean(els["answer-btn"].disabled),
  current: rowsOf("needs").find((r) => r.dataset.id === "OPS-1").attrs["aria-current"] ?? null,
};
// A document click on an option is not a pick (card.js owns option clicks: no double pick).
const stray = optionButtons()[1];
for (const fn of listeners.click || []) {
  fn({ target: { closest: (sel) => (sel === ".opt" ? stray : sel === "#options" ? els.options : null) } });
}
panel.afterStray = Boolean(els["answer-btn"].disabled);
fire(optionButtons()[1], "click");
panel.afterPick = { disabled: Boolean(els["answer-btn"].disabled), pressed: optView().map((o) => o.pressed) };

// -- C13: change frames for the open item ------------------------------------------------------------
await openRow("OPS-1");                     // fresh panel, nothing pressed or typed
ops1Why = "First change.";
ops1Updated = "2026-10-30T12:00:00Z";
await changeFrame("OPS-1");
const untouched = deepText(els["panel-why"]);
fire(optionButtons()[2], "click");          // the owner picks
ops1Why = "Second change.";
ops1Updated = "2026-10-30T12:05:00Z";
await changeFrame("OPS-1");
const picked = { why: deepText(els["panel-why"]), pressed: optView().map((o) => o.pressed),
                 answerDisabled: Boolean(els["answer-btn"].disabled) };
await openRow("OPS-1");                     // re-open: fresh again; now type a note
els["answer-text"].value = "a thought";
for (const fn of listeners.input || []) fn({ target: els["answer-text"] });
ops1Why = "Third change.";
ops1Updated = "2026-10-30T12:10:00Z";
await changeFrame("OPS-1");
const typed = { why: deepText(els["panel-why"]), note: els["answer-text"].value };
els["answer-text"].value = "";
for (const fn of listeners.input || []) fn({ target: els["answer-text"] });
await changeFrame("NOVA-s6-q-blue");       // another item's change leaves this panel alone
const other = deepText(els["panel-why"]);
await changeFrame("OPS-1");                 // untouched again: picks up the latest
const again = deepText(els["panel-why"]);
const rerender = { untouched, picked, typed, other, again };

// -- brief -----------------------------------------------------------------------------------------
const briefNodes = walk(els["brief-body"]);
const brief = {
  tags: [...new Set(briefNodes.map((n) => n.tagName).filter(Boolean))],
  text: deepText(els["brief-body"]), open: Boolean(els["brief-band"].open), date: deepText(els["brief-date"]),
  hidden: Boolean(els["brief-band"].hidden), briefText: "brief-text" in els,
};
const link = briefNodes.find((n) => hasClass(n, "item-link"));
brief.link = link ? deepText(link) : null;
await openRow("NOVA-s6-q-blue");
if (link) fire(link, "click");
for (let i = 0; i < 3; i++) await settle();
brief.opened = deepText(els["panel-title"]);

// -- theme toggle ------------------------------------------------------------------------------------
const theme = { label0: deepText(els.theme) };
fire(els.theme, "click");
theme.after = { theme: root.dataset.theme ?? null, stored: store.get("dragonos_theme") ?? null,
                label: deepText(els.theme) };
storageBroken = true;
fire(els.theme, "click");
theme.broken = { theme: root.dataset.theme ?? null, label: deepText(els.theme) };

console.log(JSON.stringify({ list, filtered, unfiltered, panel, rerender, brief, theme }));
process.exit(0);
