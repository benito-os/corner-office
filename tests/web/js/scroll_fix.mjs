// Scroll review round 1 (client): late images, hidden states, long cards vs the idle wipe, the seen cache,
// RIGHT at the end, the "(read to end)" default-locked chips. argv[3] == "reduced" runs with
// prefers-reduced-motion. Prints one JSON line.
// Ported from an earlier version: frames out come from the fetch recorder, so
// each read of `sent` first lets the queued POSTs go out (drain).
import { fakeClock, images, loadApp } from "./fakedom.mjs";

const reduced = process.argv[3] === "reduced";
const clock = fakeClock();
const { els, sent, deliver, drain } = await loadApp(process.argv[2], { reducedMotion: reduced });
const s = els.scroller;
const seens = () => sent.filter((m) => m.type === "seen_end");
const controls = (a) => sent.filter((m) => m.type === "control" && m.action === a).length;
// Plan 5c: the option chips only (the last chip, data-action details, is never locked)
const locks = () => els.options.children.filter((c) => c.dataset.action !== "details").map((c) => c.children.some((k) => k.className === "lock"));
const card = (id, extra = {}) => ({
  id, source: "routine", title: "t", body: "b", options: [{ id: "approve", label: "Approve", locked: true }, { id: "hold", label: "Hold", locked: false }],
  artifact: { kind: "none", ref: "", text: "" }, item_class: "code", voice_approvable: true, nonce: null, ...extra,
});
const out = {};
deliver({ type: "control" });  // ignored; keeps the harness honest about unknown frames

if (reduced) {
  s.scrollHeight = 1000; s.clientHeight = 400;
  deliver({ type: "question", question: card("r1"), show_seq: 1 });
  clock.advance(30_000);
  out.reducedTop = s.scrollTop;
  await drain();
  out.reducedSeenBefore = seens().length;
  window.dragon.onKey("right"); window.dragon.onKey("right"); window.dragon.onKey("right");
  await drain();
  out.reducedSeenAfterKeys = seens();
  console.log(JSON.stringify(out));
  process.exit(0);
}

// 1. late image: fits before it loads, overflows after
s.scrollHeight = 300; s.clientHeight = 400;
deliver({ type: "question", question: card("img1", { artifact: { kind: "image", ref: "/artifacts/a.svg", text: "" } }), show_seq: 2 });
clock.advance(100);
await drain();
out.imgSeenBeforeLoad = seens().length;
s.scrollHeight = 1000;
images[images.length - 1].onload();
clock.advance(100);
await drain();
out.imgSeenRightAfterLoad = seens().length;
clock.advance(30_000);
await drain();
out.imgSeenAfterScroll = seens().map((m) => m.shown_id);

// 2. image that fails: the note is final, the card fits -> seen
s.scrollHeight = 300; s.clientHeight = 400;
deliver({ type: "question", question: card("img2", { artifact: { kind: "image", ref: "/artifacts/b.svg", text: "" } }), show_seq: 3 });
clock.advance(100);
await drain();
const nErr = seens().length;
images[images.length - 1].onerror();
clock.advance(100);
await drain();
out.imgErrorSeen = seens().slice(nErr).map((m) => m.shown_id);

// 3. hidden: a long card goes to the mark; nothing scrolls or unlocks while hidden
s.scrollHeight = 1000; s.clientHeight = 400;
deliver({ type: "question", question: card("h1"), show_seq: 4 });
clock.advance(500);
deliver({ type: "screen", state: "mark" });
await drain();
const nHidden = seens().length;
const topAtMark = s.scrollTop;
clock.advance(60_000);
await drain();
out.hiddenMoved = s.scrollTop !== topAtMark;
out.hiddenSeen = seens().length - nHidden;
deliver({ type: "question", question: card("h1"), show_seq: 5 });   // star re-show after the mark
await drain();
out.reshowAfterMarkSeen = seens().length - nHidden;
out.reshowAfterMarkTop = s.scrollTop;

// 4. 4000 px overflow: auto-scroll keeps the client (and server) awake until the end
s.scrollHeight = 4400; s.clientHeight = 400;
deliver({ type: "question", question: card("long"), show_seq: 6 });
await drain();
const wipedBefore = controls("wiped");
clock.advance(110_000);
await drain();
out.longWiped = controls("wiped") - wipedBefore;
out.longScrolling = controls("scrolling");
out.longSeen = seens().filter((m) => m.shown_id === "long").length;
out.longScreen = window.dragon.state.screen;

// 5. RIGHT at the end moves chip focus
window.dragon.onKey("right");
out.rightAtEndSelected = window.dragon.state.selected;

// 6. seen cache: A read, B shown, A again -> seen_end at once with the new seq, chip unlocked
s.scrollHeight = 300; s.clientHeight = 400;
deliver({ type: "question", question: card("B"), show_seq: 7 });
deliver({ type: "question", question: card("long"), show_seq: 8 });
s.scrollHeight = 4400;
await drain();
out.cacheSeen = seens().slice(-1)[0];
out.cacheLocks = locks();

// 8. a cached image is settled at once: a card that fits is seen without waiting for onload
s.scrollHeight = 300; s.clientHeight = 400;
const nCached = seens().length;
deliver({ type: "question", question: card("cached", { artifact: { kind: "image", ref: "/artifacts/cached.svg", text: "" } }), show_seq: 10 });
await drain();
out.cachedImageSeen = seens().slice(nCached).map((m) => m.shown_id);

// 9. the server digest keys the cache: same id and fields but a new digest (image file re-rendered) is unread
s.scrollHeight = 300;
deliver({ type: "question", question: card("D"), show_seq: 11, digest: "d1" });
deliver({ type: "question", question: card("E"), show_seq: 12, digest: "e1" });
s.scrollHeight = 1000;
await drain();
const nDigest = seens().length;
deliver({ type: "question", question: card("D"), show_seq: 13, digest: "d2" });
await drain();
out.newDigestSeen = seens().slice(nDigest).length;
out.newDigestLocks = locks();

// 10. laptop ask/continue: every chip is locked, whatever the poster called it
deliver({ type: "question", question: card("ask2", { source: "laptop", kind: "ask",
  options: [{ id: "skip", label: "Skip it", locked: true }, { id: "deny", label: "No", locked: true }] }), show_seq: 14 });
out.posterLocks = locks();

// 7. default-locked chips: an unknown option id says "(read to end)", a never-locked one does not
s.scrollHeight = 1000;
deliver({ type: "question", question: card("ask", { options: [{ id: "Red", label: "Red", locked: true }, { id: "deny", label: "Deny", locked: false }] }), show_seq: 9 });
out.askLocks = locks();
deliver({ type: "question", question: card("fixit", { options: [{ id: "fix", label: "Fix", locked: true }, { id: "skip", label: "Skip", locked: false }] }), show_seq: 15 });
out.fixLocks = locks();

console.log(JSON.stringify(out));
process.exit(0);
