// Plan 5c Task 9 (Ruling R19, from the Task 8 review): (a) a change frame whose only news is the card's
// meta.age tick does not redraw the open panel, and a real redraw keeps a Details disclosure the owner opened;
// (b) after a successful answer the pressed state is cleared but the result line stays, so a later change
// frame for that item redraws the panel (C13); (c) cardOf's fallback (an item with no card) puts the body on
// the face only for a laptop permission / relay, never for other laptop items.
// Usage: node desk_redraw.mjs <path to desk.js>. Prints one JSON line.
import { pathToFileURL } from "node:url";
import { FakeEventSource, deepText, fakeDocument, fire, installFakeWeb, settle, walk } from "./fakeweb.mjs";

const { clock } = installFakeWeb();
const { els, listeners } = fakeDocument();
globalThis.document.documentElement = { dataset: {} };
globalThis.localStorage = { getItem: () => null, setItem: () => {}, removeItem: () => {} };

const RAW = "OPS-1 raw body · nonce ZZ14";
const OPTIONS = [{ id: "yes", label: "Approve", recommended: true }, { id: "no", label: "Reject", recommended: false }];
let why = "First why.";
let updated = "2026-10-30T09:00:00Z";
let age = "1 m";
let state = "needs-owner";
const ops1 = () => ({
  id: "OPS-1", title: "OPS-1 ship", kind: "approval", state, project: "garden-ops", source: "decision-queue",
  body: RAW, needs_you: state === "needs-owner", options: OPTIONS, updated, created: "2026-10-01T09:00:00Z", extra: {},
  card: { question: "Ship it?", why, options: OPTIONS, details: RAW, face_details: false, rough: false, by: "parser",
          meta: { project: "Garden Ops", kind: "approval", source_label: "decision queue", age, updated,
                  created: "2026-10-01T09:00:00Z", major: false, series: false } } });
// No card (an older server): the fallback decides the face from extra.laptop_kind.
const bare = (id, kind, body) => ({ id, title: `${id} title`, kind: "ask", state: "needs-owner", project: "",
  source: "laptop", body, needs_you: true, options: [{ id: "ok", label: "OK" }], updated: "u", created: "u",
  extra: { laptop_kind: kind, tool_name: "Bash", cwd: "C:/r" } });
// OPS-5: answered with a note (R19b fix round 1: the sent note must not freeze the panel).
let why5 = "Five why.";
let updated5 = "2026-10-30T09:00:00Z";
let state5 = "needs-owner";
const ops5 = () => ({
  id: "OPS-5", title: "OPS-5 note", kind: "approval", state: state5, project: "garden-ops", source: "decision-queue",
  body: "raw five", needs_you: state5 === "needs-owner", options: OPTIONS, updated: updated5,
  created: "2026-10-01T09:00:00Z", extra: {},
  card: { question: "Note it?", why: why5, options: OPTIONS, details: "raw five", face_details: false, rough: false,
          by: "parser", meta: { project: "Garden Ops", kind: "approval", source_label: "decision queue", age: "1 m",
                                updated: updated5, created: "2026-10-01T09:00:00Z", major: false, series: false } } });
const items = () => [ops1(), ops5(), bare("lq_perm", "permission", "rm -rf build"), bare("lq_relay", "relay", "relay text"),
                     bare("lq_ask", "ask", "Which branch?"), bare("lq_cont", "continue", "Done for now.")];
const posts = [];
const bodies = {
  "/api/status": () => ({ store: "/s", counts: {}, errors: [], ledger: state === "done"
    ? ["2026-10-30 12:00 OPS-1 answered yes via desk"] : [] }),
  "/api/projects": () => [{ slug: "garden-ops", name: "Garden Ops", host: "vps" }],
  "/api/items": () => items(),
  "/api/brief": () => ({ date: null, text: "" }),
  "/api/orchestrator": () => ({ enabled: false, state: "off" }),
  "/api/hello": () => ({ device: "desk", kind: "desk", mode: "desk" }),
};
globalThis.fetch = async (path, opts = {}) => {
  if (opts.method === "POST" && path === "/api/items/OPS-5/answer") {
    posts.push(JSON.parse(opts.body));
    state5 = "done";
    updated5 = "2026-10-30T12:00:00Z";
    const { card, ...plain } = ops5();
    return { status: 200, ok: true, json: async () => plain };
  }
  if (opts.method === "POST" && path === "/api/items/OPS-1/answer") {
    posts.push(JSON.parse(opts.body));
    state = "done";
    updated = "2026-10-30T12:00:00Z";
    const { card, ...plain } = ops1();   // the POST answer carries no card
    return { status: 200, ok: true, json: async () => plain };
  }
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

const hasClass = (n, c) => String(n.className || "").split(/\s+/).includes(c);
const opts = () => walk(els.options).filter((n) => hasClass(n, "opt"));
const detailsBox = () => walk(els["panel-details"]).find((n) => n.tagName === "DETAILS") || null;
async function open(id) {
  const row = { dataset: { id } };
  for (const fn of listeners.click || []) fn({ target: { closest: (sel) => (sel === ".row" ? row : null) } });
  for (let i = 0; i < 3; i++) await settle();
}
async function changeFrame(key) {
  es.message({ type: "change", kind: "item", key, state: "needs-owner" });
  clock.advance(300);
  for (let i = 0; i < 10; i++) await settle();
}

// (a) an age tick alone: no redraw; a real change: redraw, the opened Details stays open
await open("OPS-1");
const firstButton = opts()[0];
const box0 = detailsBox();
box0.open = true;                       // the owner opens Details
age = "2 m";
await changeFrame("OPS-1");
const tick = { sameButtons: opts()[0] === firstButton, sameDetails: detailsBox() === box0,
               why: deepText(els["panel-why"]) };
why = "Second why.";
updated = "2026-10-30T10:00:00Z";
await changeFrame("OPS-1");
const real = { redrawn: opts()[0] !== firstButton, why: deepText(els["panel-why"]),
               detailsOpen: Boolean(detailsBox() && detailsBox().open), newBox: detailsBox() !== box0 };
await open("OPS-1");                    // re-opening is a fresh card: Details collapsed again
const reopened = { detailsOpen: Boolean(detailsBox() && detailsBox().open) };

// (b) answer, then a later change frame for the item redraws the panel and keeps the result line
fire(opts()[0], "click");
fire(els["answer-form"], "submit");
for (let i = 0; i < 12; i++) await settle();
const answered = { posted: posts.map((p) => p.option_id), result: deepText(els["panel-result"]),
                   pressed: opts().map((b) => b.attrs["aria-pressed"]) };
why = "Third why, after the answer.";
updated = "2026-10-30T12:30:00Z";
await changeFrame("OPS-1");
answered.after = { why: deepText(els["panel-why"]), result: deepText(els["panel-result"]),
                   pressed: opts().map((b) => b.attrs["aria-pressed"]) };

// (b2) answer with a note: the note is cleared, the label reset, and a later change frame redraws
await open("OPS-5");
fire(opts()[1], "click");
els["answer-text"].value = "ship it after lunch";
for (const fn of listeners.input || []) fn({ target: els["answer-text"] });
fire(els["answer-form"], "submit");
for (let i = 0; i < 12; i++) await settle();
const noted = { posted: posts[posts.length - 1], note: els["answer-text"].value,
                label: deepText(els["answer-btn"]) };
why5 = "Five, changed after the answer.";
updated5 = "2026-10-30T12:30:00Z";
await changeFrame("OPS-5");
noted.after = { why: deepText(els["panel-why"]), pressed: opts().map((b) => b.attrs["aria-pressed"]),
                result: deepText(els["panel-result"]) };

// (c) the fallback card's face
const faces = {};
for (const id of ["lq_perm", "lq_relay", "lq_ask", "lq_cont"]) {
  await open(id);
  const pre = walk(els["panel-body"]).find((n) => n.tagName === "PRE");
  faces[id] = { face: pre ? pre.textContent : null, faceHidden: Boolean(els["panel-body"].hidden),
                details: deepText(els["panel-details"]).replace(/^Details/, "") };
}

console.log(JSON.stringify({ tick, real, reopened, answered, noted, faces }));
process.exit(0);
