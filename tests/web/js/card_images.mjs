// v0.16.0: card.js draws a card's images above the question for the desk and the phone: one figure per image (a
// button holding a lazy <img> with its alt, the label and caption under it), only same-origin /api/images/ urls, at
// most four; a tap asks for the zoom (handlers.onZoom(list, index)).
// Usage: node card_images.mjs <path to card.js>. Prints one JSON line of observed facts.
import { pathToFileURL } from "node:url";
import { installRichDom, byClass, byTag } from "./richdom.mjs";

const { el } = installRichDom();
const { fillCard, fillImages } = await import(pathToFileURL(process.argv[2]).href);

const A = "a".repeat(64), B = "b".repeat(64);
const card = {
  question: "NOVA · kite (icon) · draft", why: "", options: [{ id: "approve", label: "Approve", recommended: true }],
  meta: { project: "nova", kind: "approval", updated: "", created: "" }, details: "", face_details: false,
  rough: false, by: "parser", rubric: null,
  images: [
    { id: `${A}.svg`, url: `/api/images/${A}.svg`, role: "draft", label: "Draft", alt: "Draft kite icon",
      caption: "icon set", width: 512, height: 512 },
    { id: `${B}.png`, url: `/api/images/${B}.png`, role: "source", label: "Source", alt: "Sample picture",
      caption: "Sample 1, frame 1", width: 129, height: 62 },
    { id: "x", url: "https://evil.example/x.png", label: "Bad", alt: "" },
    { id: "y", url: "/api/images/../store.db", label: "Bad2", alt: "" },
  ],
};
const item = { id: "NOVA-r8new.kite.std", state: "needs-owner", body: "", options: card.options };
const slots = () => ({ title: el("h2"), meta: el("p"), why: el("p"), face: el("div"), options: el("div"),
                       details: el("div"), images: el("div") });

const zooms = [];
const s = slots();
fillCard(s, card, item, { onZoom: (list, i) => zooms.push([list.length, i, list[i].label]) });
const figs = byClass(s.images, "card-image");
const imgs = byTag(s.images, "img");
const btns = byTag(s.images, "button");
btns[1].click();

const none = slots();
fillCard(none, { ...card, images: [] }, item, {});
const noSlot = { title: el("h2"), meta: el("p"), why: el("p"), face: el("div"), options: el("div"), details: el("div") };
fillCard(noSlot, card, item, {});   // a page without the slot: nothing breaks

const many = el("div");
fillImages(many, { images: Array.from({ length: 6 }, (_, n) => ({ url: `/api/images/${String(n).repeat(64)}.png`,
                                                                    label: `${n}`, alt: "" })) });

console.log(JSON.stringify({
  count: figs.length,
  hidden: s.images.hidden,
  cls: s.images.className,
  srcs: imgs.map((i) => i.getAttribute("src")),
  alts: imgs.map((i) => i.getAttribute("alt")),
  lazy: imgs.map((i) => i.getAttribute("loading")),
  sizes: imgs.map((i) => [i.getAttribute("width"), i.getAttribute("height")]),
  captions: byTag(s.images, "figcaption").map((n) => n.textContent),
  labels: btns.map((b) => b.getAttribute("aria-label")),
  types: btns.map((b) => b.type),
  zooms,
  noneHidden: none.images.hidden,
  noneCount: byClass(none.images, "card-image").length,
  manyCount: byClass(many, "card-image").length,
}));
process.exit(0);
