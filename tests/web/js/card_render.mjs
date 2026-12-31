// Plan 5c Task 7: card.js (fillCard, renderRow, ageText) on a tree-shaped fake DOM with no queries and no
// HTML parser. Usage: node card_render.mjs <path to card.js>. Prints one JSON line of observed facts.
import { pathToFileURL } from "node:url";
import { installRichDom, byClass, byTag, hasClass } from "./richdom.mjs";

const { el } = installRichDom();
const { fillCard, renderRow, ageText } = await import(pathToFileURL(process.argv[2]).href);

const NOW = Date.parse("2026-10-30T12:00:00Z");
Date.now = () => NOW;   // rows and the panel meta age against this clock
const slots = () => ({ title: el("h2"), meta: el("p"), why: el("p"), face: el("div"), options: el("div"),
                       details: el("div") });
const optionFacts = (b) => ({
  id: b.dataset.option, pressed: b.getAttribute("aria-pressed"), tag: b.tagName, type: b.type,
  num: byClass(b, "num").map((n) => n.textContent)[0] ?? null,
  label: byClass(b, "label").map((n) => n.textContent)[0] ?? null,
  rec: byClass(b, "tag-rec").map((n) => n.textContent),
  desc: byClass(b, "desc").map((n) => n.textContent)[0] ?? null,
  recommendedClass: hasClass(b, "recommended"),
});
const buttonsOf = (root) => byTag(root, "button").filter((b) => hasClass(b, "opt"));

// 1. A store card: three options, the recommended one second in the list; details text; no face.
const storeCard = {
  question: "Ship the October newsletter?",
  why: "by 2026-11-02 · if silent: hold",
  options: [
    { id: "reject", label: "Reject", recommended: false },
    { id: "approve", label: "Approve", description: "Send the draft as written.", recommended: true },
    { id: "hold", label: "Hold", recommended: false },
  ],
  meta: { project: "Garden ops", kind: "decision", source_label: "Decision queue", age: "3 h", major: false,
          updated: "2026-10-30T09:00:00Z", created: "2026-10-29T09:00:00Z", series: false },
  details: "[re-import 2026-10-29] raw line\nnonce 48cf4837 msgid <x@y>",
  face_details: false, rough: false, by: "parser",
};
const storeItem = { id: "OPS-12@48cf4837", source: "markdown", state: "needs-owner", needs_you: true,
                    updated: "2026-10-30T09:00:00Z",
                    body: storeCard.details, options: storeCard.options };
const s1 = slots();
const picks = [];
let changes = 0;
fillCard(s1, storeCard, storeItem, { onPick: (id) => picks.push(id), onChange: () => { changes += 1; } });
const store = {
  title: s1.title.textContent,
  why: s1.why.textContent, whyHidden: s1.why.hidden,
  meta: s1.meta.textContent,
  faceHidden: s1.face.hidden, faceText: s1.face.textContent,
  options: buttonsOf(s1.options).map(optionFacts),
  moreOptions: byClass(s1.options, "more-options").length,
  details: byTag(s1.details, "details").map((d) => ({ open: d.open,
    summary: byTag(d, "summary").map((x) => x.textContent)[0],
    pre: byTag(d, "pre").map((x) => x.textContent)[0] })),
};
// A click presses that option alone and reports its id.
const [b0, b1] = buttonsOf(s1.options);
b1.click();
const afterClick1 = buttonsOf(s1.options).map((b) => b.getAttribute("aria-pressed"));
b0.click();
store.picks = picks.slice();
store.pressedAfterClicks = [afterClick1, buttonsOf(s1.options).map((b) => b.getAttribute("aria-pressed"))];
// The details disclosure reports a toggle through onChange.
const det = byTag(s1.details, "details")[0];
for (const fn of det.listeners.toggle || []) fn({ target: det });
store.changes = changes;
// Filling again replaces, never appends.
fillCard(s1, storeCard, storeItem, {});
store.refill = { options: buttonsOf(s1.options).length, details: byTag(s1.details, "details").length };

// 2. Seven options: six buttons, the seventh inside details.more-options; numbers run on.
const many = { ...storeCard, options: Array.from({ length: 7 }, (_v, i) => ({ id: `o${i + 1}`, label: `Option ${i + 1}`,
  recommended: i === 0 })) };
const s2 = slots();
fillCard(s2, many, { ...storeItem, options: many.options }, {});
const direct = s2.options.children.filter((c) => c.tagName === "BUTTON");
const more = byClass(s2.options, "more-options");
const seven = {
  direct: direct.length,
  more: more.length,
  moreTag: more[0]?.tagName ?? null,
  moreOpen: more[0]?.open ?? null,
  moreButtons: more[0] ? buttonsOf(more[0]).map((b) => b.dataset.option) : [],
  nums: buttonsOf(s2.options).map((b) => byClass(b, "num")[0]?.textContent),
};
let morePicked = null;
fillCard(s2, many, { ...storeItem, options: many.options }, { onPick: (id) => { morePicked = id; } });
buttonsOf(byClass(s2.options, "more-options")[0])[0].click();
seven.morePicked = morePicked;
seven.pressed = buttonsOf(s2.options).map((b) => b.getAttribute("aria-pressed"));

// 3. A laptop permission card: the face is the exact command (8000 chars, untrimmed); _text is "Reply".
const command = "  " + "git push origin main && ".repeat(400).slice(0, 7994) + "end\n";
const laptopCard = {
  question: "Claude Code wants to run Bash in garden-ops",
  why: "",
  options: [
    { id: "allow", label: "Allow", recommended: false },
    { id: "deny", label: "Deny", recommended: false },
    { id: "_text", label: "Other", recommended: false },
  ],
  meta: { project: "garden-ops", kind: "ask", source_label: "Claude Code", age: "now", major: false,
          updated: "", created: "", series: false },
  details: command, face_details: true, rough: false, by: "parser",
};
const laptopItem = { id: "LAP-3", source: "laptop", state: "needs-owner", needs_you: true, body: command,
                     options: laptopCard.options };
const s3 = slots();
fillCard(s3, laptopCard, laptopItem, {});
const pres = byTag(s3.face, "pre");
const laptop = {
  faceHidden: s3.face.hidden,
  pre: pres.length,
  exact: pres.length ? hasClass(pres[0], "exact") : false,
  equal: pres.length ? pres[0].textContent === command : false,
  length: pres.length ? pres[0].textContent.length : 0,
  bodyLength: command.length,
  whyHidden: s3.why.hidden,
  labels: buttonsOf(s3.options).map((b) => byClass(b, "label")[0]?.textContent),
  reply: buttonsOf(s3.options).filter((b) => b.dataset.option === "_text").map((b) => hasClass(b, "reply")),
};
// A refill with a non-face card empties and hides the face.
fillCard(s3, storeCard, storeItem, {});
laptop.faceAfterRefill = { hidden: s3.face.hidden, text: s3.face.textContent };

// 4. A row: the question, project · kind, age, the recommended label as a chip; never the id or details.
const row = renderRow(storeCard, storeItem);
const rowFacts = {
  tag: row.tagName, type: row.type, dataId: row.dataset.id, cls: row.className,
  text: row.textContent,
  q: byClass(row, "q").map((n) => n.textContent)[0] ?? null,
  meta: byClass(row, "meta").map((n) => n.textContent)[0] ?? null,
  dot: byClass(row, "dot").length,
  chip: byClass(row, "chip").map((n) => n.textContent)[0] ?? null,
  age: byClass(row, "age").map((n) => n.textContent)[0] ?? null,
};
const quiet = renderRow({ ...storeCard, options: [], meta: { ...storeCard.meta, project: "", updated: "garbage" } },
                        { ...storeItem, needs_you: false });
rowFacts.quiet = { cls: quiet.className, chip: byClass(quiet, "chip").length, meta: byClass(quiet, "meta")[0]?.textContent ?? null,
                   age: byClass(quiet, "age")[0]?.textContent ?? null };

// 4b. v0.12.2 G3.6: the options object (`project: false` drops the project), card-only and laptop markers.
const noProject = renderRow(storeCard, storeItem, { project: false });
const cardOnlyRow = renderRow({ ...storeCard, card_only: true }, storeItem);
const lockNode = byClass(cardOnlyRow, "lock")[0];
const kids = cardOnlyRow.children;
const laptopRow = renderRow(storeCard, { ...storeItem, source: "laptop" });
rowFacts.v0122 = {
  noProjectMeta: byClass(noProject, "meta")[0]?.textContent ?? null,
  noProjectText: noProject.textContent,
  defaultCls: row.className,
  cardOnlyCls: cardOnlyRow.className,
  lock: Boolean(lockNode), lockTag: lockNode?.tagName ?? null, lockAria: lockNode?.getAttribute("aria-hidden") ?? null,
  lockUse: lockNode ? (byTag(lockNode, "use")[0]?.getAttribute("href") ?? null) : null,
  sr: byClass(cardOnlyRow, "sr-only").map((n) => n.textContent),
  lockBeforeChip: kids.indexOf(lockNode) >= 0 && kids.indexOf(lockNode) < kids.findIndex((n) => hasClass(n, "chip")),
  laptopCls: laptopRow.className,
  updated: row.getAttribute("data-updated"),
  updatedDataset: row.dataset.updated,
};

// 5. ageText: the same thresholds as dragonos.cards.age_text.
const ago = (s) => new Date(NOW - s * 1000).toISOString();
const ages = {
  now: ageText(ago(119), NOW), two_min: ageText(ago(120), NOW), m59: ageText(ago(59 * 60 + 59), NOW),
  h1: ageText(ago(3600), NOW), h23: ageText(ago(24 * 3600 - 1), NOW), d1: ageText(ago(24 * 3600), NOW),
  d9: ageText(ago(9 * 86400 + 5), NOW), naive: ageText("2026-10-30T11:48:00", NOW),
  zulu: ageText("2026-10-30T09:00:00Z", NOW), offset: ageText("2026-10-30T10:00:00+01:00", NOW),
  future: ageText("2026-10-30T13:00:00Z", NOW),
  empty: ageText("", NOW), garbage: ageText("garbage", NOW), none: ageText(undefined, NOW),
  dateOnly: ageText("2026-10-28", NOW),
};

// 6. Generic meta: pending / unfinished each a muted line of text after the meta parts.
const s6 = slots();
fillCard(s6, { ...storeCard, meta: { ...storeCard.meta, pending: "merge requested, waiting on GitHub",
                                     unfinished: "follow-up failed: <b>boom</b>" } }, storeItem, {});
const notes = {
  pending: byClass(s6.meta, "pending").map((n) => n.textContent),
  unfinished: byClass(s6.meta, "unfinished").map((n) => n.textContent),
  muted: byClass(s6.meta, "meta-note").length,
  tags: byClass(s6.meta, "meta-note").map((n) => n.tagName),
};
fillCard(s6, storeCard, storeItem, {});
notes.afterRefill = byClass(s6.meta, "meta-note").length;

console.log(JSON.stringify({ store, seven, laptop, row: rowFacts, ages, notes }));
process.exit(0);
