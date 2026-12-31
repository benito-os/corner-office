// Long cards: auto-scroll after 2 s at ~40 px/s, seen_end once at the bottom, "(read to end)" on the Allow chip
// until then; no overflow -> seen_end at once; RIGHT/LEFT and scroll{dir} scroll and pause; a same-card re-show
// re-sends seen_end with the new show_seq. Prints one JSON line.
// Ported from an earlier version: frames out come from the fetch recorder, so each
// read of `sent` first lets the queued POSTs go out (drain).
import { fakeClock, loadApp } from "./fakedom.mjs";

const clock = fakeClock();
const { els, sent, deliver, drain } = await loadApp(process.argv[2]);
const seens = () => sent.filter((m) => m.type === "seen_end");
// Plan 5c: the option chips only (the last chip, data-action details, is never locked)
const chipLocks = () => els.options.children.filter((c) => c.dataset.action !== "details").map((c) => c.children.some((k) => k.className === "lock"));
const card = (id, body) => ({
  id, source: "laptop", title: "t", body, options: [{ id: "allow", label: "Allow", locked: true }, { id: "deny", label: "Deny", locked: false }],
  artifact: { kind: "none", ref: "", text: "" }, item_class: "code", voice_approvable: true, nonce: null, kind: "permission",
});
const out = {};
const s = els.scroller;

// A: overflowing card
s.scrollHeight = 1000; s.clientHeight = 400;
deliver({ type: "question", question: card("q1", "long"), show_seq: 7 });
out.lockedChips = chipLocks();
out.moreOn = els.more.classList.contains("on");
clock.advance(1900);
out.topBeforeStart = s.scrollTop;
await drain();
out.seenBefore = seens().length;
clock.advance(2100);                         // 2 s running at 40 px/s
out.afterTwoSeconds = Math.round(s.scrollTop);
window.dragon.onKey("right");                // manual: +240, auto pauses 3 s
out.afterRight = Math.round(s.scrollTop);
clock.advance(2900);
out.duringPause = Math.round(s.scrollTop);
window.dragon.onKey("left");
out.afterLeft = Math.round(s.scrollTop);
deliver({ type: "scroll", dir: "down" });
out.afterSpokenDown = Math.round(s.scrollTop);
clock.advance(30_000);
out.end = Math.round(s.scrollTop);
await drain();
out.seen = seens();
out.unlockedChips = chipLocks();
out.moreAtEnd = els.more.classList.contains("on");
clock.advance(10_000);
await drain();
out.seenCountLater = seens().length;
deliver({ type: "question", question: card("q1", "long"), show_seq: 9 });   // same card re-shown
await drain();
out.reshowSeen = seens().slice(-1)[0];
out.reshowTop = Math.round(s.scrollTop);

// B: card that fits
s.scrollHeight = 300; s.clientHeight = 400;
const n = seens().length;
deliver({ type: "question", question: card("q2", "short"), show_seq: 12 });
await drain();
out.shortSeen = seens().slice(n);

console.log(JSON.stringify(out));
process.exit(0);
