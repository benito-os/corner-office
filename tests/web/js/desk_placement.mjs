// Plan 5e Task 9: desk.js fills #panel-placement from item.placement; "Edit needs" prompts for a comma list
// (cancel / empty = no POST) and POSTs /needs; "Move to box" POSTs /handoff {to}; a refusal shows the
// server's error text. Usage: node desk_placement.mjs <path to desk.js>.
import { pathToFileURL } from "node:url";
import { FakeEventSource, deepText, fakeDocument, fire, installFakeWeb, settle, walk } from "./fakeweb.mjs";

installFakeWeb();
const { els, listeners } = fakeDocument();
const meta = { project: "AU", kind: "task", source_label: "", age: "", updated: "", created: "", major: false,
               series: false };
let placement = { role: "laptop", where: "laptop", reason: "laptop · needs plotter", needs: ["plotter"], pinned: false,
                  fits: true, move_to: "vps", unpushed: "push failed: no origin" };
const item = () => ({ id: "X-2", title: "Do X-2", kind: "task", state: "open", source: "", body: "", options: [],
                      updated: "u1", needs_you: false, project: "au", extra: {}, placement,
                      card: { question: "Do X-2", why: "", meta, details: "", face_details: false, rough: false,
                              by: "parser", options: [] } });
const bodies = {
  "/api/status": () => ({ store: "", counts: {}, errors: [], ledger: [], capability_words: ["a", "b"] }),
  "/api/projects": () => [],
  "/api/items": () => [item()],
  "/api/brief": () => ({ date: null, text: "" }),
  "/api/orchestrator": () => ({ enabled: false, state: "off" }),
  "/api/hello": () => ({ device: "desk", kind: "desk", mode: "desk" }),
};
const posts = [];
let refuse = null;
let hang = null;
globalThis.fetch = async (path, opts = {}) => {
  if (opts.method === "POST" && path !== "/api/hello") {
    const body = JSON.parse(opts.body || "{}");
    posts.push({ path, body });
    if (hang) await hang;
    if (refuse) return { status: 409, ok: false, json: async () => ({ error: refuse }) };
    if (path.endsWith("/needs")) placement = { ...placement, needs: body.needs, reason: `laptop · needs ${body.needs.join(", ")}` };
    if (path.endsWith("/handoff")) placement = { ...placement, role: body.to, reason: "box · pinned", pinned: true, move_to: "laptop" };
    return { status: 200, ok: true, json: async () => ({}) };
  }
  const lane = /^\/api\/items\/[^/]+\/lane$/.test(path);
  const body = lane ? { lane: null, offline: false, transcript: [], budget: null }
    : bodies[path] ? bodies[path]() : { error: "not found" };
  const status = lane || bodies[path] ? 200 : 404;
  return { status, ok: status === 200, json: async () => body };
};
let answer = null;
const prompts = [];
globalThis.prompt = (q, d) => { prompts.push([q, d]); return answer; };

await import(pathToFileURL(process.argv[2]).href);
for (let i = 0; i < 5; i++) await settle();
FakeEventSource.instances[0].open();
for (let i = 0; i < 3; i++) await settle();

const row = { dataset: { id: "X-2" } };
for (const fn of listeners.click || []) fn({ target: { closest: (sel) => (sel === ".row" ? row : null) } });
for (let i = 0; i < 3; i++) await settle();

const has = (n, c) => String(n.className || "").split(/\s+/).includes(c);
const find = (c) => walk(els["panel-placement"]).find((n) => has(n, c));
const facts = () => ({
  hidden: els["panel-placement"].hidden,
  reason: deepText(find("place-reason")),
  needs: walk(els["panel-placement"]).filter((n) => has(n, "need")).map((n) => deepText(n)),
  move: find("move") ? deepText(find("move")) : null,
  unpushed: find("unpushed") ? deepText(find("unpushed")) : null,
  result: find("result") ? [find("result").className, deepText(find("result"))] : null,
});
const flush = async () => { for (let i = 0; i < 6; i++) await settle(); };

const out = { first: facts() };
answer = null; fire(find("needs-edit"), "click"); await flush();          // cancel: no POST
answer = "   "; fire(find("needs-edit"), "click"); await flush();         // empty: no POST
out.noPost = posts.length;
answer = " browser, plotter ,browser"; fire(find("needs-edit"), "click"); await flush();
out.afterNeeds = facts();
fire(find("move"), "click"); await flush();
out.afterMove = facts();
refuse = "lane already runs on laptop";
fire(find("move"), "click"); await flush();
out.refused = facts();
out.posts = posts.slice();
refuse = null;
let unhang;
hang = new Promise((r) => { unhang = r; });
fire(find("move"), "click"); await flush();                                  // a POST in flight: buttons disabled
out.inFlightDisabled = find("move").disabled;
for (const fn of listeners.click || []) fn({ target: { closest: (sel) => (sel === ".row" ? row : null) } });
await flush();                                                               // a card opens meanwhile
out.newCardEnabled = [find("move").disabled, find("needs-edit").disabled];
unhang();
await flush();
out.prompts = prompts;
console.log(JSON.stringify(out));
process.exit(0);
