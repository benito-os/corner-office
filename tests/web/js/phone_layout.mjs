// Plan 5c Task 9: the phone layout. The list
// screen groups renderRow cards by project name (needs-you first in each group, groups with a needs-you item
// first); a tap opens the card full screen (fillCard into the same panel slots) with a back bar; the Answer
// button reads "Answer: <label>" once an option is picked; a laptop permission shows its command in pre.exact;
// "Brief" opens the brief as its own screen (the list screen has none); the status is one quiet line.
// Usage: node phone_layout.mjs <path to desk.js>. Prints one JSON line.
import { pathToFileURL } from "node:url";
import { FakeEventSource, deepText, fakeDocument, fire, installFakeWeb, settle, walk } from "./fakeweb.mjs";

const { clock } = installFakeWeb();
const { els, listeners } = fakeDocument();
const root = { dataset: { mode: "phone" } };
globalThis.document.documentElement = root;
globalThis.localStorage = { getItem: () => null, setItem: () => {}, removeItem: () => {} };

const RAW = "OPS-1 · Ship the triage fix · proposed: approve · nonce: ZZ14";
const CMD = "git push origin main  # exact";
function card(question, why, options, details, project, kind = "approval", face = false) {
  return { question, why, options, details, face_details: face, rough: false, by: "parser",
           meta: { project, kind, source_label: "decision queue", age: "", updated: "", created: "",
                   major: false, series: false } };
}
const OPS1_OPTIONS = [
  { id: "yes", label: "Approve", description: "Ship it today.", recommended: false },
  { id: "hold", label: "Hold", description: "Keep it as is.", recommended: true },
  { id: "no", label: "Reject", recommended: false },
];
const PERM_OPTIONS = [{ id: "allow", label: "Allow", recommended: false }, { id: "deny", label: "Deny", recommended: false }];
const items = [
  { id: "OPS-1", title: "OPS-1 · Ship the triage fix", kind: "approval", state: "needs-owner", project: "garden-ops",
    source: "decision-queue", body: RAW, needs_you: true, options: OPS1_OPTIONS, updated: "2026-10-30T09:00:00Z",
    created: "2026-10-01T09:00:00Z", extra: {},
    card: card("Ship the triage fix?", "Tests are green.", OPS1_OPTIONS, RAW, "Garden Ops") },
  { id: "OPS-2", title: "OPS-2 tidy", kind: "task", state: "open", project: "garden-ops", source: "orchestrator",
    body: "", needs_you: false, options: [], updated: "2026-10-30T11:00:00Z", created: "2026-10-30T08:00:00Z",
    extra: {}, card: card("Tidy the runbook", "", [], "", "Garden Ops", "task") },
  { id: "lq_p", title: "repo: allow Bash?", kind: "ask", state: "needs-owner", project: "garden-ops", source: "laptop",
    body: CMD, needs_you: true, options: PERM_OPTIONS, updated: "2026-10-30T08:00:00Z",
    created: "2026-10-30T08:00:00Z",
    extra: { laptop_kind: "permission", tool_name: "Bash", cwd: "C:/r/repo", voice_allowable: true },
    card: card("Allow Bash in repo?", "repo", PERM_OPTIONS, CMD, "Garden Ops", "ask", true) },
  { id: "OPS-9", title: "OPS-9 old", kind: "task", state: "done", project: "garden-ops", source: "orchestrator",
    body: "", needs_you: false, options: [], updated: "2026-10-30T12:00:00Z", created: "2026-10-30T08:00:00Z",
    extra: {}, card: card("Closed one", "", [], "", "Garden Ops", "task") },
  { id: "NOVA-s6", title: "NOVA-s6", kind: "ask", state: "needs-owner", project: "nova", source: "nova",
    body: "raw nova", needs_you: true, options: [{ id: "a", label: "light blue", recommended: true }],
    updated: "2026-10-30T10:00:00Z", created: "2026-10-29T09:00:00Z", extra: {},
    card: { ...card("Which blue goes in the set?", "Two versions.", [{ id: "a", label: "light blue", recommended: true }],
      "raw nova", "Nova icon pack", "ask"), card_only: true } },   // v0.12.2 G3.6: a card-only row
  { id: "LIB-3", title: "LIB-3 proposal", kind: "proposal", state: "open", project: "rec", source: "decision-queue",
    body: "", needs_you: false, options: [], updated: "2026-10-29T11:00:00Z", created: "2026-10-29T08:00:00Z",
    extra: {}, card: card("Move the shed first?", "", [], "", "Town library", "proposal") },
];
const TICK = new Date(Date.now() - 4 * 60 * 1000).toISOString();
const bodies = {
  "/api/status": () => ({ store: "/s", counts: { "needs-owner": 3 }, errors: [], ledger: [],
                          hosts: { laptop: { connected: true, last_seen: TICK } }, lanes: { remote: {}, live: 2, today: 11, ceiling: 40 } }),
  // Town library first in /api/projects: still after the groups that have a needs-you item
  "/api/projects": () => [{ slug: "rec", name: "Town library", host: "vps" },
                          { slug: "garden-ops", name: "Garden Ops", host: "vps" },
                          { slug: "nova", name: "Nova icon pack", host: "vps" }],
  "/api/items": () => items,
  "/api/brief": () => ({ date: "2026-10-30", text: "# Overnight\n- shipped **OPS-1** fine\n\nAll `calm`." }),
  "/api/orchestrator": () => ({ enabled: true, state: "idle", last_tick: TICK }),
  "/api/hello": () => ({ device: "phone", kind: "phone", mode: "phone" }),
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
FakeEventSource.instances[0].open();
for (let i = 0; i < 3; i++) await settle();
clock.advance(0);

const hasClass = (n, c) => String(n.className || "").split(/\s+/).includes(c);
const find = (node, c) => walk(node).find((n) => hasClass(n, c));
const screens = () => ({ list: Boolean(els["list-screen"].hidden), card: Boolean(els["card-screen"].hidden),
                         brief: Boolean(els["brief-screen"].hidden) });
async function tap(id) {
  const row = walk(els["phone-list"]).find((n) => hasClass(n, "row") && n.dataset.id === id) || { dataset: { id } };
  for (const fn of listeners.click || []) fn({ target: { closest: (sel) => (sel === ".row" ? row : null) } });
  for (let i = 0; i < 3; i++) await settle();
}

// -- list screen -------------------------------------------------------------------------------------
const groups = walk(els["phone-list"]).filter((n) => hasClass(n, "group")).map((g) => {
  const h = walk(g).find((n) => n.tagName === "H2");
  return { name: deepText(find(h, "name")), n: deepText(find(h, "n")),
           rows: walk(g).filter((n) => hasClass(n, "row")).map((r) => ({ id: r.dataset.id, needs: hasClass(r, "needs"),
             text: deepText(r), right: deepText(find(r, "meta")) })) };
});
// Hearth G3: one needs-you band across every project (rows newest first), apart from the quiet groups
const bandNode = walk(els["phone-list"]).find((n) => hasClass(n, "needs-band"));
const bandH = bandNode && walk(bandNode).find((n) => n.tagName === "H2");
const needsBand = bandNode ? { name: deepText(find(bandH, "name")), n: deepText(find(bandH, "n")),
  ids: walk(bandNode).filter((n) => hasClass(n, "row")).map((r) => r.dataset.id),
  needs: walk(bandNode).filter((n) => hasClass(n, "row")).map((r) => hasClass(r, "needs")),
  first: (els["phone-list"].children || [])[0] === bandNode } : null;
const bandRows = bandNode ? walk(bandNode).filter((n) => hasClass(n, "row")) : [];
const bandTexts = Object.fromEntries(bandRows.map((r) => [r.dataset.id, deepText(r)]));
// v0.12.2 G3.6: the markers the swipe tasks read (classes, the lock glyph with its hidden words, data-updated)
const marks = Object.fromEntries(bandRows.map((r) => {
  const lock = walk(r).find((n) => hasClass(n, "lock"));
  const sr = walk(r).find((n) => hasClass(n, "sr-only"));
  const kids = r.children || [];
  return [r.dataset.id, { cardOnly: hasClass(r, "card-only"), laptop: hasClass(r, "laptop"), lock: Boolean(lock),
    lockHidden: lock ? (lock.attrs || {})["aria-hidden"] ?? null : null,
    lockBeforeChip: lock ? kids.indexOf(lock) < kids.findIndex((n) => hasClass(n, "chip")) : null,
    sr: sr ? deepText(sr) : null }];
}));
const updated = Object.fromEntries(bandRows.map((r) => [r.dataset.id, (r.attrs || {})["data-updated"] ?? null]));
const list = { groups, screens: screens(), needsBand, bandTexts, marks, updated };
const strip = { hidden: Boolean(els["brief-strip"].hidden), line: deepText(els["brief-strip-line"]),
                barHidden: Boolean(els["brief-strip-bar"].hidden), startsHidden: Boolean(els["brief-strip-starts"].hidden),
                dockHidden: Boolean(els["list-dock"].hidden), talkHidden: Boolean(els["list-talk"].hidden),
                today: deepText(els["glance-today"]) };

// -- status line ---------------------------------------------------------------------------------------
const status = { text: deepText(els["phone-status"]), hidden: Boolean(els["phone-status"].hidden) };

// -- card screen -----------------------------------------------------------------------------------------
await tap("OPS-1");
const opts = () => walk(els.options).filter((n) => hasClass(n, "opt"));
const detailsBox = walk(els["panel-details"]).find((n) => n.tagName === "DETAILS");
const cardView = {
  screens: screens(), title: deepText(els["panel-title"]), why: deepText(els["panel-why"]),
  labels: opts().map((b) => deepText(find(b, "label"))), answer0: deepText(els["answer-btn"]),
  answerDisabled0: Boolean(els["answer-btn"].disabled), detailsOpen: detailsBox ? Boolean(detailsBox.open) : null,
  details: deepText(els["panel-details"]),
};
fire(opts().find((b) => deepText(find(b, "label")) === "Hold"), "click");
cardView.answer1 = deepText(els["answer-btn"]);
cardView.answerDisabled1 = Boolean(els["answer-btn"].disabled);
fire(opts().find((b) => deepText(find(b, "label")) === "Reject"), "click");
cardView.answer2 = deepText(els["answer-btn"]);
fire(els["card-back"], "click");
for (let i = 0; i < 2; i++) await settle();
cardView.back = screens();
await tap("NOVA-s6");
cardView.reopened = { answer: deepText(els["answer-btn"]), title: deepText(els["panel-title"]) };
fire(els["card-back"], "click");

// laptop permission: the command on the face, verbatim, in pre.exact
await tap("lq_p");
const face = walk(els["panel-body"]).find((n) => n.tagName === "PRE");
const laptop = { faceClass: face ? face.className : null, face: face ? face.textContent : null,
                 faceHidden: Boolean(els["panel-body"].hidden), screens: screens() };
fire(els["card-back"], "click");
for (let i = 0; i < 2; i++) await settle();

// -- brief screen ------------------------------------------------------------------------------------------
const listBrief = { bandHidden: Boolean(els["brief-band"].hidden), bodyKids: ((els["brief-body"] || {}).children || []).length };
const before = screens();
fire(els["brief-link"], "click");
for (let i = 0; i < 2; i++) await settle();
const nodes = walk(els["brief-screen-body"]);
const brief = { before, after: screens(), tags: [...new Set(nodes.map((n) => n.tagName).filter(Boolean))],
                text: deepText(els["brief-screen-body"]), linkHidden: Boolean(els["brief-link"].hidden), listBrief };
const link = nodes.find((n) => hasClass(n, "item-link"));
if (link) fire(link, "click");
for (let i = 0; i < 3; i++) await settle();
brief.linkOpened = { title: deepText(els["panel-title"]), screens: screens() };
fire(els["card-back"], "click");
fire(els["brief-link"], "click");
fire(els["brief-back"], "click");
brief.backed = screens();

const barNode = els["brief-strip-bar"];
strip.bar = { max: barNode.max, value: barNode.value };
strip.starts = deepText(els["brief-strip-starts"]);
console.log(JSON.stringify({ list, status, card: cardView, laptop, brief, strip }));
process.exit(0);
