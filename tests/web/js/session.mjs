// Final review (client): I6 star with an empty queue keeps the session (no star before every utterance), I5
// a hidden page never plays speech, M4 the chip phrase comes from config{phrase}, M2 the lock note follows
// options[].locked (missing = locked). Prints one JSON line.
// Ported from an earlier version: frames out are read from the fetch recorder,
// so each read of `sent` first lets the queued POSTs go out (drain).
import { loadApp } from "./fakedom.mjs";

const { els, sent, audio, fire, deliver, drain } = await loadApp(process.argv[2]);
const starsAfter = async (fn) => { await drain(); const n = sent.length; fn(); await drain(); return sent.slice(n).filter((m) => m.type === "control" && m.action === "star").length; };
const tick = () => new Promise((r) => setTimeout(r, 20));
const out = {};

// I6: the server's answer to star with an empty queue
window.dragon.onKey("star");
deliver({ type: "wipe" }); deliver({ type: "screen", state: "pending", live: true });
out.starsBeforeFirst = await starsAfter(() => window.dragon.onMicText("hello"));
deliver({ type: "say", text: "hi there", wav_b64: "" });
out.starsBeforeSecond = await starsAfter(() => window.dragon.onMicText("and again"));
deliver({ type: "screen", state: "black" });
out.starsAfterBlack = await starsAfter(() => window.dragon.onMicText("after black"));

// I5: hidden page: caption only, no audio
const wav = Buffer.from("RIFF0000WAVE").toString("base64");
deliver({ type: "say", text: "visible line", wav_b64: wav });
await tick();
out.decodedVisible = audio.decoded;
document.visibilityState = "hidden";
fire("visibilitychange");
deliver({ type: "say", text: "New from the laptop: needs permission.", wav_b64: wav });
await tick();
out.decodedHidden = audio.decoded - out.decodedVisible;
out.captionHidden = els.caption.textContent;
document.visibilityState = "visible";
fire("visibilitychange");

// N1: a hidden page never reports seen_end; it goes out once the page is visible again
const seens = () => sent.filter((m) => m.type === "seen_end");
document.visibilityState = "hidden";
fire("visibilitychange");
deliver({ type: "question", show_seq: 5, digest: "h", question: {
  id: "hid", source: "routine", title: "t", body: "fits", item_class: "code", voice_approvable: true, nonce: null,
  artifact: { kind: "none", ref: "", text: "" }, options: [{ id: "approve", label: "Approve", locked: true }],
} });
await tick();
await drain();
out.hiddenSeen = seens().filter((m) => m.shown_id === "hid").length;
document.visibilityState = "visible";
fire("visibilitychange");
await drain();
out.visibleSeen = seens().filter((m) => m.shown_id === "hid");

// Plan 5c chips + M2: numbered "1 · Approve ★" (no phrase: the config phrase lives in the server's hint), a
// last unnumbered "details" chip, the lock note from options[].locked
els.scroller.scrollHeight = 1000; els.scroller.clientHeight = 400;  // long: the lock notes stay
deliver({ type: "config", phrase: "make it so" });
deliver({ type: "question", show_seq: 1, digest: "d", question: {
  id: "q", source: "routine", title: "t", body: "b", item_class: "code", voice_approvable: true, nonce: null,
  artifact: { kind: "none", ref: "", text: "" },
  options: [{ id: "approve", label: "Approve", locked: true, recommended: true },
            { id: "reject", label: "Reject", locked: false }, { id: "hold", label: "Hold" }],
} });
const chips = els.options.children;
// The chip's visible text: every child but the lock note (textContent of spans and text nodes, in order).
const text = (k) => (k.children && k.children.length ? k.children.map(text).join("") : String(k.textContent ?? ""));
out.chipText = chips.map((c) => (c.children.length
  ? c.children.filter((k) => k.className !== "lock").map(text).join("") : c.textContent));
out.chipLocks = chips.map((c) => c.children.some((k) => k.className === "lock"));
out.detailsAction = chips.map((c) => c.dataset.action || "");

console.log(JSON.stringify(out));
process.exit(0);
