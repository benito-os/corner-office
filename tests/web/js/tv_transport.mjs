// tv.js on client.js: hello first with the URL token, the token leaves the address bar, frames out are POSTs
// (utterance/audio carry the show_seq of the question frame on screen), controls before the stream is open
// are queued and sent after it, a busy refusal is a banner, window.dragon keeps Dragon's shape.
// Usage: node tv_transport.mjs <path to tv.js>. Prints one JSON line.
import { loadApp } from "./fakedom.mjs";
import { log } from "./fakeweb.mjs";

const { els, calls, sent, replaced, deliver, drain } = await loadApp(process.argv[2], {
  search: "?mode=tv&token=tok-9",
  responses: { "/api/audio": [200, 429] },
  beforeOpen: () => {
    window.dragon.onKey("star");             // the shell's launch star, before the stream is open
    globalThis.starBeforeOpen = log.filter((l) => l === "fetch POST /api/control").length;
  },
});
const out = {};
const posts = calls.filter((c) => c.method === "POST");
out.firstPost = posts[0].path;
out.helloBody = posts[0].body;
out.replaced = replaced;
out.searchAfter = location.search;
out.starBeforeOpen = globalThis.starBeforeOpen;
const controls = calls.filter((c) => c.path === "/api/control");
out.starsAfterOpen = controls.map((c) => c.body);
out.starAfterHello = calls.findIndex((c) => c.path === "/api/control") > calls.findIndex((c) => c.path === "/api/hello");

const card = (id) => ({ id, source: "routine", title: "t", body: "b", item_class: "code", voice_approvable: true,
  nonce: null, artifact: { kind: "none", ref: "", text: "" },
  options: [{ id: "approve", label: "Approve", locked: true }, { id: "hold", label: "Hold", locked: false }] });
const bodyOf = (path) => calls.filter((c) => c.path === path).map((c) => c.body);

deliver({ type: "config", phrase: "ship it" });
deliver({ type: "question", question: card("q1"), show_seq: 3, digest: "d1", label: "OPS" });
await drain();
out.seen = bodyOf("/api/seen");
window.dragon.onMicText("ship it 1");
await drain();
out.utterance = bodyOf("/api/utterance");
// A replay after a reconnect may restart the server's count: the latest question frame is the truth.
deliver({ type: "question", question: card("q1"), show_seq: 1, digest: "d1" });
window.dragon.onMicText("ship it 2");
await drain();
out.utteranceLowerSeq = bodyOf("/api/utterance").slice(-1)[0];

window.dragon.onKey("right");              // the card fits: RIGHT focuses the first chip
out.wantsOk = window.dragon.wantsOk;
window.dragon.onKey("ok");
await drain();
out.choose = bodyOf("/api/choose");

window.dragon.onMicAudio("AAAA", 16000);
await drain();
window.dragon.onMicAudio("BBBB", "x");     // the second answers 429 busy
await drain();
out.audio = bodyOf("/api/audio");
out.bannerOnBusy = els.banner.textContent;

deliver({ type: "wipe" });
window.dragon.onMicText("anything");
await drain();
out.utteranceNothingShown = bodyOf("/api/utterance").slice(-1)[0];

deliver({ type: "change", kind: "item", key: "q1", state: "done" });   // the desk's hint: ignored
out.dragonKeys = Object.keys(window.dragon).sort();
out.stateKeys = Object.keys(window.dragon.state).sort();
out.connected = window.dragon.state.connected;
out.sentTypes = [...new Set(sent.map((m) => m.type))].sort();
console.log(JSON.stringify(out));
process.exit(0);
