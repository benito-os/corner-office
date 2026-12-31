// Hubs Phase 6: a card's text_options (a release card's Ask for changes) behave like Reply: the tap sends no probe,
// Answer waits for text, then the usual 409 confirm raises the sheet. Publish on the same card still probes.
// Usage: node release_text_option.mjs <path to desk.js>. Prints one JSON line.
import { pathToFileURL } from "node:url";
import { FakeEventSource, fakeDocument, fire, installFakeWeb, settle, walk } from "./fakeweb.mjs";

const [, , DESK_JS] = process.argv;
installFakeWeb();
const { els, listeners } = fakeDocument();
globalThis.document.documentElement = { dataset: {} };
globalThis.localStorage = { getItem: () => null, setItem: () => {}, removeItem: () => {} };

const OPTIONS = [{ id: "publish", label: "Publish", recommended: false }, { id: "hold", label: "Hold", recommended: true },
  { id: "changes", label: "Ask for changes", recommended: false }];
const meta = { project: "", kind: "approval", source_label: "release", age: "", updated: "u1", created: "u1",
  major: false, series: false, class: "release" };
const rel = { id: "REL-1", title: "Publish app v1.0.0?", kind: "approval", klass: "release", state: "needs-owner",
  project: "", source: "release", body: "RELEASE app v1.0.0", needs_you: true, options: OPTIONS, updated: "u1",
  created: "u1", extra: {},
  card: { question: "Publish app v1.0.0?", why: "3 PRs", options: OPTIONS, text_options: ["changes"], details: "",
          face_details: true, rough: false, by: "parser", card_only: true, meta } };
const posts = [];
const bodies = {
  "/api/status": () => ({ store: "/s", counts: {}, errors: [], ledger: [] }),
  "/api/projects": () => [], "/api/items": () => [rel], "/api/brief": () => ({ date: null, text: "" }),
  "/api/orchestrator": () => ({ enabled: false, state: "off" }),
  "/api/hello": () => ({ device: "desk", kind: "desk", mode: "desk" }),
};
globalThis.fetch = async (path, opts = {}) => {
  if (opts.method === "POST" && /\/answer$/.test(path)) {
    const body = JSON.parse(opts.body);
    posts.push(body);
    return { status: 409, ok: false, json: async () => ({ error: "confirm", payload: `${body.option_id}: x`,
                                                           confirm_text: `Q\n\n${body.option_id}: x` }) };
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
const flush = async () => { for (let i = 0; i < 15; i++) await settle(); };
const hasClass = (n, c) => String(n.className || "").split(/\s+/).includes(c);
const opts = () => walk(els.options).filter((n) => hasClass(n, "opt"));
const row = { dataset: { id: "REL-1" } };
for (const fn of listeners.click || []) fn({ target: { closest: (sel) => (sel === ".row" ? row : null) } });
await flush();

const out = {};
const changes = opts().find((b) => b.dataset.option === "changes");
fire(changes, "click");
await flush();
out.afterTap = { posts: posts.length, answerDisabled: Boolean(els["answer-btn"].disabled) };
fire(els["answer-form"], "submit");
await flush();
out.emptySubmit = { posts: posts.length };
els["answer-text"].value = "split the migration";
for (const fn of listeners.input || []) fn({ target: els["answer-text"] });
out.afterText = { answerDisabled: Boolean(els["answer-btn"].disabled) };
fire(els["answer-form"], "submit");
await flush();
out.submitted = posts.map((p) => ({ option_id: p.option_id, text: p.text, confirm: p.confirm ?? null }));
const publish = opts().find((b) => b.dataset.option === "publish");
fire(publish, "click");
await flush();
out.publishProbe = posts.slice(1).map((p) => ({ option_id: p.option_id, text: p.text }));
console.log(JSON.stringify(out));
