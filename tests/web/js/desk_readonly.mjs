// Hubs build Phase 7b: desk.js's panel for a read-only card (a gmail-nightly question, card.read_only): its options
// show but are disabled, the result line says how to answer, no confirm hint, and a tap posts nothing. An ordinary
// card opened after it is answerable again. Usage: node desk_readonly.mjs <path to desk.js> <desk|phone>.
import { pathToFileURL } from "node:url";
import { FakeEventSource, deepText, fakeDocument, fire, installFakeWeb, settle, walk } from "./fakeweb.mjs";

const [, , DESK_JS, MODE = "desk"] = process.argv;
installFakeWeb();
const { els, listeners } = fakeDocument();
globalThis.document.documentElement = { dataset: MODE === "phone" ? { mode: "phone" } : {} };
globalThis.localStorage = { getItem: () => null, setItem: () => {}, removeItem: () => {} };

const THREAD = "https://mail.google.com/mail/u/0/#all/19aa00000000a003";
const meta = { project: "mail-routine", kind: "ask", source_label: "Gmail question", age: "", updated: "u1",
  created: "u1", major: false, series: false, class: "other" };
const G_OPTIONS = [{ id: "archive", label: "Archive", recommended: true }, { id: "keep", label: "Keep", recommended: false },
  { id: "always-archive", label: "Always archive sender", recommended: false },
  { id: "remind", label: "Remind", recommended: false }];
const gmail = { id: "G-140@df983492", title: "Weekly deals", kind: "ask", class: "other", state: "needs-owner",
  project: "mail-routine", source: "gmail-queue", body: "", needs_you: true, options: G_OPTIONS, updated: "u1",
  created: "u1", extra: {}, card: { question: "Weekly deals", why: "by 2026-12-09 · if silent: keep",
    options: G_OPTIONS, details: "", face_details: false, rough: false, by: "parser", meta, card_only: true,
    read_only: true, links: [{ label: "Open in Gmail", url: THREAD }] } };
const ORD_OPTIONS = [{ id: "yes", label: "Yes", recommended: true }, { id: "no", label: "No", recommended: false }];
const ordinary = { id: "ORD-1", title: "Ship it?", kind: "ask", class: null, state: "needs-owner", project: "",
  source: "decision-queue", body: "", needs_you: true, options: ORD_OPTIONS, updated: "u1", created: "u1", extra: {},
  card: { question: "Ship it?", why: "", options: ORD_OPTIONS, details: "", face_details: false, rough: false,
    by: "parser", meta: { ...meta, class: undefined, source_label: "decision queue" }, card_only: false } };
const posts = [];
const bodies = {
  "/api/status": () => ({ store: "/s", counts: {}, errors: [], ledger: [] }),
  "/api/projects": () => [],
  "/api/items": () => [gmail, ordinary],
  "/api/brief": () => ({ date: null, text: "" }),
  "/api/orchestrator": () => ({ enabled: false, state: "off" }),
  "/api/hello": () => ({ device: MODE, kind: MODE, mode: MODE }),
};
globalThis.fetch = async (path, opts = {}) => {
  if (opts.method === "POST") {
    posts.push(path);
    return { status: 409, ok: false, json: async () => ({ error: "read-only" }) };
  }
  const lane = /^\/api\/items\/[^/]+\/lane$/.test(path);
  const body = lane ? { lane: null, offline: false, transcript: [], budget: null }
    : bodies[path] ? bodies[path]() : { error: "not found" };
  const status = lane || bodies[path] ? 200 : 404;
  return { status, ok: status === 200, json: async () => body };
};

await import(pathToFileURL(DESK_JS).href);
for (let i = 0; i < 6; i++) await settle();
FakeEventSource.instances[0].open();
for (let i = 0; i < 3; i++) await settle();

const hasClass = (n, c) => String(n.className || "").split(/\s+/).includes(c);
const opts = () => walk(els.options).filter((n) => hasClass(n, "opt"));
async function open(id) {
  const row = { dataset: { id } };
  for (const fn of listeners.click || []) fn({ target: { closest: (sel) => (sel === ".row" ? row : null) } });
  for (let i = 0; i < 3; i++) await settle();
}
const facts = () => ({
  options: opts().length,
  disabled: opts().map((b) => Boolean(b.disabled)),
  fieldsetDisabled: Boolean(els["panel-options"].disabled),
  fieldsetHidden: Boolean(els["panel-options"].hidden),
  result: deepText(els["panel-result"]),
  hintHidden: Boolean(els["note-hint"].hidden),
  links: walk(els["panel-links"]).filter((n) => String(n.tagName || "").toUpperCase() === "A")
    .map((a) => (a.attrs || {}).href || a.href || null),
});

const out = {};
await open("G-140@df983492");
out.gmail = facts();
fire(opts()[0], "click");
fire(els["answer-form"], "submit");
for (let i = 0; i < 6; i++) await settle();
out.gmail.posts = posts.filter((p) => p !== "/api/hello");
await open("ORD-1");
out.ordinary = facts();
console.log(JSON.stringify(out));
