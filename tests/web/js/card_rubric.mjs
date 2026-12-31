// v0.12.0 D3: card.js draws the rubric block for the desk and the phone: "Done when: 1 of 2 met" on the face (a
// meta note) and one line per criterion (✓ / ✗ / · with its evidence) under Details.
// Usage: node card_rubric.mjs <path to card.js>. Prints one JSON line of observed facts.
import { pathToFileURL } from "node:url";
import { installRichDom, byClass, byTag } from "./richdom.mjs";

const { el } = installRichDom();
const { fillCard } = await import(pathToFileURL(process.argv[2]).href);

const slots = (details) => ({ title: el("h2"), meta: el("p"), why: el("p"), face: el("div"), options: el("div"),
                              details });
const card = {
  question: "Ship the engine log?", why: "", options: [{ id: "yes", label: "Approve", recommended: true }],
  meta: { project: "P", kind: "task", updated: "", created: "" }, details: "raw line", face_details: false,
  rough: false, by: "parser",
  rubric: { met: 1, total: 2, lines: [
    { id: "r1", text: "a log line in docs/log/engine.md", met: true, evidence: "abc123 docs/log/engine.md:4" },
    { id: "r2", text: "branch pushed", met: null, evidence: "" },
  ] },
};
const item = { id: "X-1", state: "needs-owner", body: "raw line", options: card.options };

function facts(s) {
  const box = byTag(s.details, "details")[0] || s.details;
  return {
    face: byClass(s.meta, "rubric").map((n) => n.textContent),
    lines: byClass(box, "rubric-line").map((n) => n.textContent),
    pre: byTag(box, "pre").map((n) => n.textContent),
    detailsHidden: s.details.hidden,
  };
}

const div = slots(el("div"));
fillCard(div, card, item, {});
const panel = slots(el("details"));
fillCard(panel, card, item, {});
const onlyRubric = slots(el("div"));
fillCard(onlyRubric, { ...card, details: "" }, item, {});
const none = slots(el("div"));
fillCard(none, { ...card, rubric: null }, item, {});
const failed = slots(el("div"));
fillCard(failed, { ...card, rubric: { met: 0, total: 1, lines: [{ id: "r1", text: "x", met: false, evidence: "" }] } },
         item, {});
console.log(JSON.stringify({ div: facts(div), panel: facts(panel), onlyRubric: facts(onlyRubric), none: facts(none),
                             failed: facts(failed) }));
process.exit(0);
