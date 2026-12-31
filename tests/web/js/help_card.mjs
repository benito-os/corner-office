// UX-11: help{lines} shows the help card (body/options hidden via body.helping); a key closes it and does
// nothing else; a new question closes it. Prints one JSON line.
// Ported from an earlier version: frames out come from the fetch recorder.
import { loadApp } from "./fakedom.mjs";

const { els, sent, deliver, drain } = await loadApp(process.argv[2]);
// Plan 5c: the hint line is the server's (question.hint, set at frame time)
const card = { id: "q1", source: "routine", title: "t", body: "b", options: [{ id: "approve", label: "Approve" }],
  hint: 'say "ship it" and the number · "later" puts it away · "help"',
  artifact: { kind: "none", ref: "", text: "" }, item_class: "code", voice_approvable: true, nonce: null };
deliver({ type: "question", question: card, show_seq: 1 });
const hint = els.hint.textContent;
deliver({ type: "help", lines: ["a", "b", 3] });
const shown = { on: els.help.classList.contains("on"), helping: document.body.classList.contains("helping"),
  lines: els.help.children[0].children.map((li) => li.textContent) };
await drain();
const before = sent.length;
window.dragon.onKey("down");
await drain();
const afterKey = { on: els.help.classList.contains("on"), sentOnKey: sent.slice(before).filter((m) => m.type === "control").length };
deliver({ type: "help", lines: ["a"] });
deliver({ type: "question", question: { ...card, id: "q2" }, show_seq: 2 });
const afterQuestion = els.help.classList.contains("on");
console.log(JSON.stringify({ hint, shown, afterKey, afterQuestion }));
process.exit(0);
