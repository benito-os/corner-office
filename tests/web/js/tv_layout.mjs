// Regular layout: layout{regular} hides #stage and embeds the desk (iframe "/?mode=desk&embed=tv"); UP/DOWN
// scroll that document; zoom/blank/back post control{quiet}; layout{quiet} removes it. The zoom key with no
// card asks for regular; with a card it is Dragon's zoom. Usage: node tv_layout.mjs <path to tv.js>.
import { loadApp } from "./fakedom.mjs";

const { els, calls, deliver, drain } = await loadApp(process.argv[2]);
const controlsSince = (n) => calls.slice(n).filter((c) => c.path === "/api/control").map((c) => c.body.action);
const frame = () => els.fit.children.find((c) => c.tagName === "IFRAME") || null;
const out = {};

let n = calls.length;
window.dragon.onKey("zoom");                       // nothing on screen: ask for the desk view
await drain();
out.zoomNoCard = controlsSince(n);

deliver({ type: "layout", name: "regular" });
const f = frame();
out.iframe = f && { src: f.src, id: f.id };
out.stageHidden = els.stage.hidden;
const scrolls = [];
f.contentWindow = { scrollBy: (x, y) => scrolls.push([x, y]) };
n = calls.length;
window.dragon.onKey("down");
window.dragon.onKey("up");
await drain();
out.scrolls = scrolls;
out.upDownControls = controlsSince(n);
n = calls.length;
window.dragon.onKey("zoom");
window.dragon.onKey("blank");
window.dragon.onKey("back");
await drain();
out.leaveControls = controlsSince(n);
out.screenInRegular = window.dragon.state.screen;
deliver({ type: "layout", name: "regular" });      // a repeat keeps one iframe
out.iframes = els.fit.children.filter((c) => c.tagName === "IFRAME").length;

deliver({ type: "layout", name: "quiet" });
out.iframeAfterQuiet = frame() === null;
out.stageHiddenAfterQuiet = els.stage.hidden;

const card = { id: "q1", source: "routine", title: "t", body: "b", item_class: "code", voice_approvable: true,
  nonce: null, artifact: { kind: "none", ref: "", text: "" }, options: [{ id: "approve", label: "Approve" }] };
deliver({ type: "question", question: card, show_seq: 1 });
n = calls.length;
window.dragon.onKey("zoom");                       // a card on screen: Dragon's zoom
await drain();
out.zoomWithCard = controlsSince(n);
out.zoomed = window.dragon.state.zoomed;
console.log(JSON.stringify(out));
process.exit(0);
