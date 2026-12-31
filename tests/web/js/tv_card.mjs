// Plan 5c Task 6: the card on the TV. The title shows once on the payload, the body is the why (muted), the
// hint is the server's line, OK on the last "details" chip posts /api/control {action: "details"} (never
// /api/choose), a details frame fills #body without resetting the read-to-end state (A1) and the next
// question restores the face. Queue rows show the card question (<= 48 chars, "…") with the source label,
// and "and N more" is a pill. Usage: node tv_card.mjs <path to tv.js>. Prints one JSON line.
import { loadApp } from "./fakedom.mjs";

const { els, calls, deliver, drain } = await loadApp(process.argv[2]);
const out = {};
const bodies = (path) => calls.filter((c) => c.path === path).map((c) => c.body);
const text = (k) => (k && k.children && k.children.length ? k.children.map(text).join("") : String(k?.textContent ?? ""));

const TITLE = "Order the blue paint?";
const WHY = "Past its deadline, so hold applies until you answer.";
const HINT = 'say "ship it" and the number · "later" puts it away · "help"';
const titles = [TITLE, "Claude Code wants to run git push origin main in garden-ops",
  "Which blue goes in the set?", "Lane paused: redo the photo import or skip it?",
  "Do the drafts go to print this week?", "Move the shed before the submit?", "Seven?", "Eight?", "Nine?"];
const labels = ["OPS", "LAPTOP", "NOVA", "LANE", "OPS", "OPS", "OPS", "OPS", "OPS"];
const items = titles.map((title, i) => ({ id: i === 0 ? "q1" : `i${i}`, source: i === 1 ? "laptop" : "routine",
  title, label: labels[i] }));
deliver({ type: "queue", items, current: "q1" });

const card = { id: "q1", source: "routine", title: TITLE, body: WHY, why: WHY, hint: HINT,
  meta: { project: "Bike co-op", kind: "approval", source_label: "decision queue", age: "47 days", series: false },
  item_class: "code", voice_approvable: true, nonce: null, artifact: { kind: "none", ref: "", text: "" },
  options: [{ id: "approve", label: "Approve proposed", recommended: true, locked: true },
            { id: "reject", label: "Reject", locked: true }, { id: "hold", label: "Hold", locked: false }] };
deliver({ type: "question", question: card, show_seq: 1, digest: "d1" });
await drain();

// the payload: label, title, body, options, hint
const payload = [els.label, els.title, els.body, els.options, els.hint].map(text).join("\n");
out.title = els.title.textContent;
out.titleCount = payload.split(TITLE).length - 1;
out.body = els.body.textContent;
out.bodyWhy = els.body.className.split(/\s+/).includes("why") || els.body.classList.contains("why");
out.hint = text(els.hint);

// queue rows
const rows = els.queue.children.filter((li) => li.className !== "more" && !String(li.className).includes("more"));
out.rows = rows.map((li) => text(li.children.find((k) => k.className === "t")));
out.srcs = rows.map((li) => text(li.children.find((k) => k.className === "src")));
const more = els.queue.children.find((li) => li.className === "more");
out.more = more ? { className: more.className, text: text(more).trim(),
  pill: more.children.some((k) => String(k.className).split(/\s+/).includes("pill")) } : null;

// OK on the details chip (the last one): RIGHT x4 focuses it (the card fits, so RIGHT moves the focus)
for (let i = 0; i < 4; i++) window.dragon.onKey("right");
window.dragon.onKey("ok");
await drain();
out.detailsPosts = bodies("/api/control").filter((b) => b.action === "details");
out.choosePosts = bodies("/api/choose");

// the server answers with a details frame
deliver({ type: "details", text: "Item BIK-001\nIf silent: hold" });
out.detailsBody = els.body.textContent;
out.detailsClass = els.body.classList.contains("details");
deliver({ type: "details", text: "   " });
out.emptyDetailsBody = els.body.textContent;

// A1: the card was read to the end at once (it fits); the details frame does not reset that, so the same card
// shown again (same digest) reports seen_end at once, even with long text now in the scroller
els.scroller.scrollHeight = 1000; els.scroller.clientHeight = 400;
const seenBefore = bodies("/api/seen").length;
deliver({ type: "question", question: card, show_seq: 2, digest: "d1" });
await drain();
out.seenKept = bodies("/api/seen").slice(seenBefore).some((b) => b.shown_id === "q1" && b.show_seq === 2);
out.restoredBody = els.body.textContent;
out.restoredClass = els.body.classList.contains("details");
els.scroller.scrollHeight = 0; els.scroller.clientHeight = 0;

// OK on chip 1 still chooses option 1 by id
window.dragon.onKey("right");
window.dragon.onKey("ok");
await drain();
out.chooseFirst = bodies("/api/choose");

// nothing on screen: a details frame is ignored
deliver({ type: "wipe" });
deliver({ type: "details", text: "x" });
out.noQuestionDetails = els.body.textContent;

console.log(JSON.stringify(out));
process.exit(0);
