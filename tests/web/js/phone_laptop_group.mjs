// Plan 5c polish: on the phone list, a laptop item (project null; meta.project is its session label, which may
// equal a project's name) gets its own heading after the project groups, never a second "Garden Ops".
// Usage: node phone_laptop_group.mjs <path to desk.js>. Prints one JSON line.
import { pathToFileURL } from "node:url";
import { FakeEventSource, deepText, fakeDocument, installFakeWeb, settle, walk } from "./fakeweb.mjs";

const { clock } = installFakeWeb();
const { els } = fakeDocument();
globalThis.document.documentElement = { dataset: { mode: "phone" } };
globalThis.localStorage = { getItem: () => null, setItem: () => {}, removeItem: () => {} };

function card(question, project, sourceLabel, kind) {
  return { question, why: "", options: [], details: "", face_details: false, rough: false, by: "parser",
           meta: { project, kind, source_label: sourceLabel, age: "", updated: "", created: "", major: false,
                   series: false } };
}
const PERM = [{ id: "allow", label: "Allow", recommended: false }, { id: "deny", label: "Deny", recommended: false }];
const items = [
  { id: "OPS-1", title: "OPS-1 · Ship it", kind: "approval", state: "needs-owner", project: "garden-ops",
    source: "decision-queue", body: "", needs_you: true, options: [{ id: "yes", label: "Approve" }],
    updated: "2026-10-30T09:00:00Z", created: "2026-10-30T09:00:00Z", extra: {},
    card: card("Ship it?", "Garden Ops", "decision queue", "approval") },
  { id: "lq_1", title: "Garden Ops: allow Bash?", kind: "ask", state: "needs-owner", project: null, source: "laptop",
    body: "ls", needs_you: true, options: PERM, updated: "2026-10-30T10:00:00Z", created: "2026-10-30T10:00:00Z",
    extra: { laptop_kind: "permission", tool_name: "Bash", session: { label: "Garden Ops" } },
    card: card("Allow Bash in Garden Ops?", "Garden Ops", "Claude Code on the laptop", "ask") },
];
const TICK = new Date(Date.now() - 60 * 1000).toISOString();
const bodies = {
  "/api/status": () => ({ store: "/s", counts: { "needs-owner": 2 }, errors: [], ledger: [],
                          hosts: { laptop: { connected: true, last_seen: TICK } }, lanes: { remote: {} } }),
  "/api/projects": () => [{ slug: "garden-ops", name: "Garden Ops", host: "vps" }],
  "/api/items": () => items,
  "/api/brief": () => ({ date: "2026-10-30", text: "" }),
  "/api/orchestrator": () => ({ enabled: true, state: "idle", last_tick: TICK }),
  "/api/hello": () => ({ device: "phone", kind: "phone", mode: "phone" }),
};
globalThis.fetch = async (path) => {
  const body = bodies[path] ? bodies[path]() : { error: "not found" };
  const status = bodies[path] ? 200 : 404;
  return { status, ok: status === 200, json: async () => body };
};

await import(pathToFileURL(process.argv[2]).href);
for (let i = 0; i < 6; i++) await settle();
FakeEventSource.instances[0].open();
for (let i = 0; i < 3; i++) await settle();
clock.advance(0);

const hasClass = (n, c) => String(n.className || "").split(/\s+/).includes(c);
const groups = walk(els["phone-list"]).filter((n) => hasClass(n, "group")).map((g) => {
  const h = walk(g).find((n) => n.tagName === "H2");
  return { name: deepText(walk(h).find((n) => hasClass(n, "name"))),
           ids: walk(g).filter((n) => hasClass(n, "row")).map((r) => r.dataset.id) };
});
// Hearth G3: needs-you rows sit in one band; a laptop row with no project says its source where a row names its
// project, never "Garden Ops" twice.
const band = walk(els["phone-list"]).find((n) => hasClass(n, "needs-band"));
const needs = band ? walk(band).filter((n) => hasClass(n, "row")).map((r) => ({
  id: r.dataset.id, meta: deepText(walk(r).find((n) => hasClass(n, "meta"))) })) : null;
console.log(JSON.stringify({ groups, needs }));
process.exit(0);
