// v0.16.0: a card's images on the TV (question.meta.images): large tiles in the dragon's place (#tv-images), same-origin
// /api/images/ only, label · caption under each; a card without images brings the dragon back.
// Usage: node tv_images.mjs <path to tv.js>. Prints one JSON line.
import { fakeClock, loadApp, images } from "./fakedom.mjs";

fakeClock();
const { els, deliver } = await loadApp(process.argv[2]);
const A = "a".repeat(64), B = "b".repeat(64);
const q = (id, meta, artifact = { kind: "none", ref: "", text: "" }) => ({ id, source: "nova", title: "NOVA · kite",
  body: "", kind: "approval", options: [{ id: "approve", label: "Approve", recommended: true }], artifact,
  item_class: "design", voice_approvable: true, nonce: "n1", why: "", meta });
deliver({ type: "queue", current: null, items: [{ id: "M-1", source: "nova", title: "a", label: "NOVA", kind: "approval" }] });
deliver({ type: "question", show_seq: 1, question: q("M-1", { project: "nova", kind: "approval", images: [
  { url: `/api/images/${A}.svg`, label: "Draft", alt: "Draft kite", caption: "standard", width: 512, height: 512 },
  { url: `/api/images/${B}.png`, label: "Source", alt: "Sample", caption: "Sample 1", width: 129, height: 62 },
  { url: "https://evil.example/x.png", label: "Bad", alt: "" },
] }) });
const art = els["tv-images"];
const wrap = art.children[0] || { children: [] };
const figs = wrap.children || [];
const tiles = figs.map((f) => f.children[0]);
const imgs = tiles.map((t) => t.children[0]);
const caps = figs.map((f) => (f.children[1] || {}).textContent);
const shown = { hidden: art.hidden, artifact: els.artifact.children.length, withImages: document.body.classList.contains("with-images"), wrap: wrap.className, n: figs.length, srcs: imgs.map((i) => i.src),
                alts: imgs.map((i) => i.alt), caps, sizes: imgs.map((i) => [i.width, i.height]) };
deliver({ type: "question", show_seq: 2, question: q("M-1", { project: "nova", images: [
  { url: `/api/images/${A}.svg`, label: "Draft", alt: "" }] }, { kind: "image", ref: "/artifacts/x.png", text: "" }) });
const withArtifact = { artifact: els.artifact.children.length, images: art.hidden ? 0 : art.children.length };
deliver({ type: "question", show_seq: 3, question: q("M-1", { project: "nova" }) });
const plain = { hidden: art.hidden, withImages: document.body.classList.contains("with-images") };
console.log(JSON.stringify({ shown, withArtifact, plain, created: images.length }));
process.exit(0);
