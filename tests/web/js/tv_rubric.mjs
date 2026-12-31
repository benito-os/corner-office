// v0.12.0 D3: the TV reads the rubric count only, in the where-line meta ("<project> · <kind> · <age> · 1 of 2
// met"); a card without one is unchanged. Usage: node tv_rubric.mjs <path to tv.js>. Prints one JSON line.
import { fakeClock, loadApp } from "./fakedom.mjs";

fakeClock();
const { els, deliver } = await loadApp(process.argv[2]);
const q = (id, meta) => ({ id, source: "conversation", title: "Ship it?", body: "", kind: "task",
  options: [{ id: "yes", label: "Approve", recommended: true }], artifact: { kind: "none", ref: "", text: "" },
  item_class: null, voice_approvable: true, nonce: "n1", why: "", meta });
deliver({ type: "queue", current: null, items: [
  { id: "A-1", source: "conversation", title: "a", label: "TASK", kind: "task" },
  { id: "A-2", source: "conversation", title: "b", label: "TASK", kind: "task" },
] });
const metaOf = () => (els.label.children.find((k) => k.className === "meta") || {}).textContent ?? "";
deliver({ type: "question", question: q("A-1", { project: "P", kind: "task", source_label: "decision queue",
  age: "3 h", series: false, rubric: "1 of 2" }), show_seq: 1 });
const withRubric = metaOf();
deliver({ type: "question", question: q("A-2", { project: "P", kind: "task", source_label: "decision queue",
  age: "3 h", series: false }), show_seq: 2 });
const without = metaOf();
console.log(JSON.stringify({ withRubric, without }));
process.exit(0);
