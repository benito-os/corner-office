// N-B1: screen{clear, live:true} keeps the session (no extra star before the next utterance); live:false or
// missing drops it. Prints one JSON line.
// Ported from an earlier version: frames out come from the fetch recorder.
import { loadApp } from "./fakedom.mjs";

const { sent, deliver, drain } = await loadApp(process.argv[2]);
const starsAfter = async (fn) => { await drain(); const n = sent.length; fn(); await drain(); return sent.slice(n).filter((m) => m.type === "control" && m.action === "star").length; };

deliver({ type: "screen", state: "clear", live: true });
const liveStars = await starsAfter(() => window.dragon.onMicText("hello"));
deliver({ type: "screen", state: "clear", live: false });
const deadStars = await starsAfter(() => window.dragon.onMicText("hello again"));
deliver({ type: "screen", state: "clear" });
const missingStars = await starsAfter(() => window.dragon.onMicText("and again"));

console.log(JSON.stringify({ liveStars, deadStars, missingStars, screen: window.dragon.state.screen }));
process.exit(0);
