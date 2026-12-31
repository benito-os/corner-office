// UX-10 / Plan 5c: the quiet header comes from question.meta ("Nova · 2 of 3" for a series, counted among the
// queue items with the same label; "Ops Seven · approval · 3 h"; "Claude Code · garden-ops · now" for the
// laptop; never an id, a nonce or "fresh session") and the client idle wipe: 180 s while a question is on
// screen in a session, then the mark if items wait.
// Ported from an earlier version: frames out come from the fetch recorder.
import { fakeClock, loadApp } from "./fakedom.mjs";

const clock = fakeClock();
const { els, sent, deliver, drain } = await loadApp(process.argv[2]);
const q = (id, source, extra = {}) => ({ id, source, title: "t", body: "b", options: [{ id: "approve", label: "Approve" }],
  artifact: { kind: "none", ref: "", text: "" }, item_class: "design", voice_approvable: true, nonce: null, ...extra });
const items = [
  { id: "NOVA-a", source: "routine", title: "a", label: "NOVA" }, { id: "NOVA-b", source: "routine", title: "b", label: "NOVA" },
  { id: "NOVA-c", source: "routine", title: "c", label: "NOVA" }, { id: "OPS-7", source: "routine", title: "o", label: "OPS" },
  { id: "lq_1", source: "laptop", title: "l", label: "LAPTOP", kind: "permission" },
];
deliver({ type: "queue", items, current: null });
const meta = (project, kind, source_label, age, series = false) => ({ project, kind, source_label, age, series });
const labels = {};
for (const [id, src, extra] of [
  ["NOVA-b", "routine", { meta: meta("nova-icon-pack", "review", "Nova", "2 d", true) }],
  ["OPS-7", "routine", { nonce: "K3QX", meta: meta("Ops Seven", "approval", "orchestrator", "3 h") }],
  ["lq_1", "laptop", { kind: "permission", meta: meta("garden-ops", "permission", "Claude Code on the laptop", "now") }],
]) {
  deliver({ type: "question", question: q(id, src, extra), show_seq: 1 });
  // Hearth G2 (T2 conversion): the quiet header is now the .meta span after the where-line and the pill
  labels[id] = (els.label.children.find((k) => k.className === "meta") || {}).textContent ?? "";
}
// idle: the launch star made the session live and a question is on screen
const wiped = () => sent.filter((m) => m.type === "control" && m.action === "wiped").length;
clock.advance(61_000);
await drain();
const at61 = { wiped: wiped(), screen: window.dragon.state.screen };
clock.advance(120_000);
await drain();
const at181 = { wiped: wiped(), screen: window.dragon.state.screen };
console.log(JSON.stringify({ labels, at61, at181 }));
process.exit(0);
