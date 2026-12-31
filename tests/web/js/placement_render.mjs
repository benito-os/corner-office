// Plan 5e Task 9: card.js fillPlacement (where the lane runs and why, needs chips with an edit button, the
// move button, the unpushed chip) on the tree-shaped fake DOM. Usage: node placement_render.mjs <card.js>.
import { pathToFileURL } from "node:url";
import { installRichDom, byClass, byTag, hasClass } from "./richdom.mjs";

const { el } = installRichDom();
const { fillPlacement, roleWord } = await import(pathToFileURL(process.argv[2]).href);

const out = {};
const facts = (slot) => ({
  hidden: slot.hidden, place: hasClass(slot, "place"),
  reason: byClass(slot, "place-reason").map((n) => n.textContent),
  needs: byClass(slot, "need").map((n) => n.textContent),
  edit: byClass(slot, "needs-edit").map((n) => [n.tagName, n.type, n.textContent]),
  move: byClass(slot, "move").map((n) => [n.tagName, n.type, n.textContent, n.dataset.role]),
  unpushed: byClass(slot, "unpushed").map((n) => n.textContent),
  chipClass: byClass(slot, "unpushed").map((n) => hasClass(n, "chip")),
  nofit: byClass(slot, "nofit").length,
  results: byClass(slot, "result").map((n) => [n.tagName, n.textContent]),
  buttons: byTag(slot, "button").length,
});

// 1. A fixed laptop item: the reason, no needs, the edit button, no move, no unpushed.
const s1 = el("div");
const calls = [];
const c1 = fillPlacement(s1, { role: "laptop", where: "laptop", reason: "laptop · fixed", needs: [], pinned: false,
                               fits: true, move_to: null, unpushed: null },
                         { onEditNeeds: (n) => calls.push(["edit", n]), onMove: (r) => calls.push(["move", r]) });
out.fixed = { ...facts(s1), move: c1.move, hasResult: c1.result !== null };
c1.edit.click();

// 2. An auto item with needs, a lane record (move to the box) and an unpushed flag; the box has none.
const s2 = el("div");
const c2 = fillPlacement(s2, { role: "laptop", where: "laptop", reason: "laptop · needs plotter, desktop",
                               needs: ["plotter", "desktop"], pinned: false, fits: false, move_to: "vps",
                               unpushed: "push failed: no origin" },
                         { onEditNeeds: (n) => calls.push(["edit", n]), onMove: (r) => calls.push(["move", r]) });
out.auto = facts(s2);
c2.move.click();
c2.edit.click();
c2.move.disabled = true;
c2.move.click();   // a disabled button does nothing
out.calls = calls;

// 3. No placement (an item without a project): emptied and hidden; a refill replaces, never appends.
fillPlacement(s2, null, {});
out.none = facts(s2);
const s3 = el("div");
fillPlacement(s3, { role: "vps", reason: "box · needs nothing", needs: [], move_to: "laptop" }, {});
fillPlacement(s3, { role: "vps", reason: "box · pinned", needs: [], move_to: "laptop" }, {});
out.refill = facts(s3);
out.words = [roleWord("vps"), roleWord("laptop"), roleWord("gpu"), roleWord("box")];

console.log(JSON.stringify(out));
