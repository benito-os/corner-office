// Plan 4c Task 4 / Plan 5c: a lane prompt (meta.source_label "lane", source laptop) labels
// "Lane · <project> · <kind>"; a laptop item labels "Claude Code · <session> · <age>". Neither carries the
// nonce (an ISO stamp on laptop items, a prompt uuid on lanes).
// Usage: node tv_lane_label.mjs <path to tv.js>. Prints one JSON line.
import { fakeClock, loadApp } from "./fakedom.mjs";

fakeClock();
const { els, deliver } = await loadApp(process.argv[2]);
const q = (id, kind, extra = {}) => ({ id, source: "laptop", title: "t", body: "", kind,
  options: [{ id: "deny", label: "Deny" }], artifact: { kind: "code", ref: "", text: "touch smoke.txt" },
  item_class: null, voice_approvable: true, nonce: null, ...extra });
deliver({ type: "queue", current: null, items: [
  { id: "lane:T-1:p1", source: "laptop", title: "a", label: "LANE", kind: "permission" },
  { id: "lane:T-1:q1", source: "laptop", title: "b", label: "LANE", kind: "ask" },
  { id: "lq_1", source: "laptop", title: "c", label: "LAPTOP", kind: "permission" },
] });
const labels = {};
for (const [id, kind] of [["lane:T-1:p1", "permission"], ["lane:T-1:q1", "ask"], ["lq_1", "permission"]]) {
  const lane = id.startsWith("lane");
  const nonce = lane ? "0123456789abcdef0123456789abcdef" : "2026-10-29T06:20:00Z";
  const meta = lane ? { project: "dragonos", kind, source_label: "lane", age: "", series: false }
    : { project: "garden-ops", kind, source_label: "Claude Code on the laptop", age: "2 min", series: false };
  deliver({ type: "question", question: q(id, kind, { nonce, meta }), show_seq: 1 });
  // Hearth G2 (T2 conversion): the quiet header is now the .meta span after the where-line and the pill
  labels[id] = (els.label.children.find((k) => k.className === "meta") || {}).textContent ?? "";
}
console.log(JSON.stringify({ labels }));
process.exit(0);
