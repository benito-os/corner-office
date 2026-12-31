// Hearth v0.11.0 Task 2: the TV page. B1 (the first RIGHT lands on the recommended stone), OK still talks until a
// stone has focus, the held strip and window.dragon.state.undoable, BACK = undo inside the window (blank after
// it), the blank key always blanks, the card-only dragon line, four queue rows, the clear line, and the drawn
// dragon with a raster override. argv[3] == "raster" serves assets.json naming dragon-head.png and reports only
// the artwork. Usage: node tv_hearth.mjs <path to tv.js> [raster]. Prints one JSON line.
import { fakeClock, loadApp } from "./fakedom.mjs";

const raster = process.argv[3] === "raster";
const clock = fakeClock();
const setUA = (ua) => Object.defineProperty(globalThis, "navigator", { value: { userAgent: ua }, configurable: true,
                                                                       writable: true });
setUA("Mozilla/5.0 (Linux; Android 11) AppleWebKit/537.36 Chrome/120 Safari/537.36");
const assets = raster ? { head: "dragon-head.png", mark: null } : { head: null, mark: null };
const { els, sent, created, deliver, drain } = await loadApp(process.argv[2], {
  responses: { "/static/assets.json": [200] }, bodies: { "/static/assets.json": assets } });
await drain();
const out = {};
const st = () => window.dragon.state;
const imgs = () => created.filter((e) => e.tagName === "IMG");

// --- the drawn dragon by default, a raster name overrides it ----------------------------------------------
const art = els["dragon-art"];
const mark = els.mark;
out.art = { svgShown: art.style.display !== "none", markShown: mark.style.display !== "none",
            imgs: imgs().map((i) => ({ className: i.className, src: i.src, hidden: !!i.hidden })),
            artNext: art.next ? art.next.src : null, markNext: mark.next ? mark.next.src : null };
if (raster) {
  console.log(JSON.stringify(out));
  process.exit(0);
}

const controls = () => sent.filter((m) => m.type === "control").map((m) => m.action);
const card = (id, options, extra = {}) => ({
  id, source: "routine", title: `Card ${id}`, body: "why", item_class: "code", voice_approvable: true,
  nonce: null, artifact: { kind: "none", ref: "", text: "" }, options, ...extra });
const opts3 = (rec) => ["a", "b", "c"].map((id, i) => ({ id, label: id.toUpperCase(), locked: false,
                                                          ...(i === rec ? { recommended: true } : {}) }));

// --- B1 ----------------------------------------------------------------------------------------------------
deliver({ type: "question", question: card("q1", opts3(1)), show_seq: 1, digest: "d1" });
await drain();
out.okTalks = st().wantsOk;                                   // nothing focused: OK = talk
window.dragon.onKey("right");
out.firstRight = { selected: st().selected, wantsOk: st().wantsOk };
window.dragon.onKey("right");
out.secondRight = st().selected;
deliver({ type: "question", question: card("q2", opts3(-1)), show_seq: 2, digest: "d2" });
out.okTalksAgain = st().wantsOk;
window.dragon.onKey("right");
out.noRecommended = st().selected;
deliver({ type: "question", question: card("q2", opts3(-1)), show_seq: 3, digest: "d2" });
window.dragon.onKey("left");
out.leftFromNothing = st().selected;                          // the last stone: details
out.chips = els.options.children.length;

// --- the held strip ------------------------------------------------------------------------------------------
deliver({ type: "held", label: "Merge", title: "PR #212", ms: 20000 });
out.held = { hidden: els.held.hidden, text: els["held-text"].textContent, undoable: st().undoable };
clock.advance(5_100);
out.heldLater = { text: els["held-text"].textContent, bar: els["held-bar"].style.width };
deliver({ type: "held", label: null });
out.heldEnd = { hidden: els.held.hidden, undoable: st().undoable };
setUA("Mozilla/5.0 (Linux; Android 11) Chrome/120 Safari/537.36 DragonShell/0.3.0");
deliver({ type: "held", label: "Merge", title: "PR #212", ms: 20000 });
out.heldShell = els["held-text"].textContent;
setUA("Mozilla/5.0 (Linux; Android 11) Chrome/120 Safari/537.36 DragonShell/0.2.9");
deliver({ type: "held", label: "Merge", title: "PR #212", ms: 20000 });
out.heldOldShell = els["held-text"].textContent;
setUA("Mozilla/5.0 (Linux; Android 11) Chrome/120 Safari/537.36");

// --- BACK inside the window sends undo; after it, BACK blanks ---------------------------------------------
await drain();
let before = controls().length;
window.dragon.onKey("back");
await drain();
out.backInWindow = { sent: controls().slice(before), screen: st().screen };
clock.advance(20_001);
out.afterDeadline = { undoable: st().undoable, hidden: els.held.hidden };
before = controls().length;
window.dragon.onKey("back");
await drain();
out.backAfter = { sent: controls().slice(before), screen: st().screen };

// --- the blank key always blanks ---------------------------------------------------------------------------
deliver({ type: "held", label: "Hold", title: "x", ms: 20000 });
await drain();
before = controls().length;
window.dragon.onKey("blank");
await drain();
out.blankInWindow = { sent: controls().slice(before), undoable: st().undoable, screen: st().screen };
deliver({ type: "held", label: null });

// --- the card-only dragon line -----------------------------------------------------------------------------
const LINE = "This one needs your card, not your voice. Choose here, then confirm the exact words on your phone or desk.";
deliver({ type: "question", question: card("c1", opts3(0), { voice_approvable: false, source: "store" }),
          show_seq: 4, digest: "c1" });
out.cardOnly = st().caption;
deliver({ type: "say", text: "Say it on your phone.", wav_b64: "" });
clock.advance(1_100);
out.cardOnlySay = st().caption;                               // a spoken caption wins
deliver({ type: "question", question: card("l1", opts3(0), { voice_approvable: false, source: "laptop" }),
          show_seq: 5, digest: "l1" });
clock.advance(1_100);
out.laptop = st().caption;
deliver({ type: "wipe" });
clock.advance(1_100);                                         // the caption fades out
deliver({ type: "question", question: card("l2", opts3(0), { voice_approvable: false, source: "laptop" }),
          show_seq: 6, digest: "l2" });
out.laptopFresh = st().caption;
out.line = LINE;

// --- the read note: a locked card read to the end ----------------------------------------------------------
deliver({ type: "question", question: card("r1", [{ id: "a", label: "A", locked: true }]), show_seq: 7, digest: "r1" });
clock.advance(50);
out.readNote = els.readnote.classList.contains("on");

// --- four queue rows ---------------------------------------------------------------------------------------
const items = [1, 2, 3, 4, 5, 6].map((n) => ({ id: `i${n}`, source: "routine", title: `Item ${n}`, label: "OPS" }));
deliver({ type: "queue", items, current: "i1" });
const isMore = (li) => String(li.className).includes("more");
out.queueRows = els.queue.children.filter((li) => !isMore(li)).length;
out.queueMore = els.queue.children.filter(isMore).map((li) => li.children.map((k) => k.textContent).join(""));

// --- the clear line ----------------------------------------------------------------------------------------
deliver({ type: "screen", state: "clear", live: true });
out.clear = els.allclear.textContent;

// --- the where-line: "Needs you, i of n" and the class pill (G2) ----------------------------------------------
const kids = () => els.label.children.map((k) => ({ className: k.className, text: k.textContent }));
const four = ["w1", "w2", "w3", "w4"].map((id) => ({ id, source: "routine", title: id, label: "OPS" }));
deliver({ type: "queue", items: four, current: "w1" });
deliver({ type: "question", show_seq: 8, digest: "w1", question: card("w1", opts3(0), {
  voice_approvable: false, item_class: "legal", nonce: "K3QX",
  meta: { project: "Juniper", kind: "approval", source_label: "decision queue", age: "2 d", series: false } }) });
out.whereCardOnly = kids();
deliver({ type: "question", show_seq: 9, digest: "w2", question: card("w2", opts3(0), { item_class: "customer-text" }) });
out.whereVoice = kids();
deliver({ type: "queue", items: four.slice(1), current: "w2" });   // the strip moved: so does the count
out.whereAfterQueue = kids().find((k) => k.className === "where").text;
deliver({ type: "question", show_seq: 10, digest: "x9", question: card("x9", opts3(0), { item_class: null }) });
out.whereOffStrip = kids();

// --- regular layout: BACK undoes inside the window, quiets after it; zoom and blank still quiet -------------
const regularSent = async (name) => {
  const b = controls().length;
  window.dragon.onKey(name);
  await drain();
  return sent.filter((m) => m.type === "control").slice(b);
};
deliver({ type: "layout", name: "regular" });
await drain();
deliver({ type: "held", label: "Merge", title: "x", ms: 20000 });
await drain();
out.regularBackInWindow = await regularSent("back");
clock.advance(20_001);
out.regularBackAfter = await regularSent("back");
deliver({ type: "held", label: "Merge", title: "x", ms: 20000 });
out.regularZoom = await regularSent("zoom");
out.regularBlank = await regularSent("blank");

console.log(JSON.stringify(out));
process.exit(0);
