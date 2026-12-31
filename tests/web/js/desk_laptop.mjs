// Plan 4c Task 4: desk.js (desk and phone) shows a laptop item's body verbatim in <pre class="exact">, a
// "laptop · kind · tool · cwd" line, the deny-only line when the TV may not allow it, and keeps the Reply
// option disabled while the answer box is blank. Usage: node desk_laptop.mjs <path to desk.js>.
import { pathToFileURL } from "node:url";
import { FakeEventSource, deepText, fakeDocument, installFakeWeb, settle, walk } from "./fakeweb.mjs";

installFakeWeb();
const { els, listeners } = fakeDocument();
const BODY = "git push origin main\n\n(Push <b>it</b> *now*)\t# exact";
// Each item carries the card /api/items sends (dragonos.cards.card_for): a permission's body is its face.
const meta = (kind, project) => ({ project, kind, source_label: "laptop", age: "", updated: "", created: "",
  major: false, series: false });
const items = [
  { id: "lq_p", title: "repo: allow Bash?", kind: "ask", state: "needs-owner", source: "laptop", body: BODY,
    options: [{ id: "allow", label: "Allow" }, { id: "deny", label: "Deny" }], updated: "u1", needs_you: true,
    extra: { laptop_kind: "permission", tool_name: "Bash", cwd: "C:/r/repo", voice_allowable: false },
    card: { question: "Allow Bash in repo?", why: "repo", meta: meta("ask", ""), details: BODY,
            face_details: true, rough: false, by: "parser",
            options: [{ id: "allow", label: "Allow", recommended: false },
                      { id: "deny", label: "Deny", recommended: false }] } },
  { id: "lq_c", title: "repo: what next?", kind: "ask", state: "needs-owner", source: "laptop", body: "Done.",
    options: [{ id: "done", label: "That's all for now" }, { id: "_text", label: "Reply" }], updated: "u2",
    needs_you: true, extra: { laptop_kind: "continue", tool_name: null, cwd: null, voice_allowable: true },
    card: { question: "Done.", why: "", meta: meta("ask", ""), details: "Done.", face_details: false,
            rough: false, by: "parser",
            options: [{ id: "done", label: "That's all for now", recommended: false },
                      { id: "_text", label: "Reply", recommended: false }] } },
  { id: "T-1", title: "routine", kind: "task", state: "needs-owner", source: "decision-queue", body: "**md**",
    options: [{ id: "yes", label: "Yes" }], updated: "u3", needs_you: true, extra: {},
    card: { question: "routine", why: "", meta: { ...meta("task", ""), source_label: "decision queue" },
            details: "**md**", face_details: false, rough: false, by: "parser",
            options: [{ id: "yes", label: "Yes", recommended: false }] } },
];
const bodies = {
  "/api/status": () => ({ store: "", counts: {}, errors: [], ledger: [] }),
  "/api/projects": () => [],
  "/api/items": () => items,
  "/api/brief": () => ({ date: null, text: "" }),
  "/api/orchestrator": () => ({ enabled: false, state: "off" }),
  "/api/hello": () => ({ device: "desk", kind: "desk", mode: "desk" }),
};
const posts = [];
globalThis.fetch = async (path, opts = {}) => {
  if (opts.method === "POST") posts.push({ path, credentials: opts.credentials });
  const lane = /^\/api\/items\/[^/]+\/lane$/.test(path);
  const body = lane ? { lane: null, offline: false, transcript: [], budget: null }
    : bodies[path] ? bodies[path]() : { error: "not found" };
  const status = lane || bodies[path] ? 200 : 404;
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
}
// The option's label (card.js: span.num, span.head > span.label, span.desc); the face is #panel-body's pre.
const label = (b) => deepText(walk(b).find((n) => String(n.className || "").split(" ").includes("label")));
const panel = () => {
  const face = (els["panel-body"].children || [])[0];
  return {
    faceClass: face ? face.className : "", face: face ? face.textContent : "",
    faceHidden: Boolean(els["panel-body"].hidden), details: deepText(els["panel-details"]).replace(/^Details/, ""),
    laptop: els["panel-laptop"].textContent, laptopHidden: els["panel-laptop"].hidden,
    note: els["panel-laptop-note"].textContent, noteHidden: els["panel-laptop-note"].hidden,
    options: walk(els.options).filter((n) => String(n.className || "").split(" ").includes("opt"))
      .map((b) => ({ label: label(b), disabled: !!b.disabled })),
  };
};
function typeAnswer(value) {
  els["answer-text"].value = value;
  for (const fn of listeners.input || []) fn({ target: els["answer-text"] });
}

await open("lq_p");
const perm = panel();
await open("lq_c");
const cont = panel();
typeAnswer("run the tests too");
const typed = panel().options;
typeAnswer("   ");
const blank = panel().options;
await open("T-1");
const routine = panel();
console.log(JSON.stringify({ perm, cont, typed, blank, routine, posts }));
process.exit(0);
