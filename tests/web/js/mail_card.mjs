// Hubs build Phase 7b: card.js's Gmail links and mail brief on the tree-shaped fake DOM (no queries, no HTML parser).
// Usage: node mail_card.mjs <path to card.js> <path to a JSON file {brief: item row, gmail: item row}>.
// Prints one JSON line of observed facts.
import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";
import { installRichDom, byClass, byTag, hasClass } from "./richdom.mjs";

const { el } = installRichDom();
const { fillCard, gmailLink, linksOf, renderRow } = await import(pathToFileURL(process.argv[2]).href);
const rows = JSON.parse(readFileSync(process.argv[3], "utf-8"));

const slots = () => ({ title: el("h2"), meta: el("p"), why: el("p"), face: el("div"), options: el("div"),
                       details: el("div"), links: el("p") });
const anchors = (root) => byTag(root, "a").map((a) => ({ href: a.getAttribute("href"), text: a.textContent,
  target: a.getAttribute("target"), rel: a.getAttribute("rel"), cls: a.className }));

// 1. The mail brief notice, as the server sends it.
const b = slots();
fillCard(b, rows.brief.card, rows.brief);
const sections = byClass(b.face, "mail-section").map((s) => ({
  key: s.getAttribute("data-section"),
  title: byTag(s, "h3").map((h) => h.textContent)[0],
  shown: byClass(s, "mail-rows")[0] ? byClass(s, "mail-rows")[0].children.filter((c) => hasClass(c, "mail-row")).length : 0,
  folded: byClass(s, "mail-more").map((d) => ({ open: d.open, summary: byTag(d, "summary")[0].textContent,
    rows: byClass(d, "mail-row").length })),
  groups: byClass(s, "mail-group").map((g) => g.textContent),
  ids: byClass(s, "mail-row").map((r) => r.getAttribute("data-id")),
}));
const brief = { title: b.title.textContent, why: b.why.textContent, faceHidden: b.face.hidden, sections,
                anchors: anchors(b.face), linksHidden: b.links.hidden, firstRow: byClass(b.face, "mail-row")[0].textContent };

// 2. A gmail-nightly question: its one thread link in the links slot.
const g = slots();
fillCard(g, rows.gmail.card, rows.gmail);
const gmail = { links: anchors(g.links), linksHidden: g.links.hidden, faceHidden: g.face.hidden,
                why: g.why.textContent };

// 3. The client allowlist: a card JSON carrying bad links (as if the server had not filtered) renders none of them.
const bad = ["https://mail.google.com.evil.example/mail/u/0/#all/19aa00000000a003",
  "https://user@mail.google.com/mail/u/0/#all/19aa00000000a003", "javascript:alert(1)",
  "https://mail.google.com/mail/u/1/#all/19aa00000000a003", "http://mail.google.com/mail/u/0/#all/19aa00000000a003",
  "https://mail.google.com/mail/u/0/#all/19aa00000000a003\n", "https://mail.google.com/mail/u/0/#search/a%0Ab",
  "https://mail.google.com/mail/u/0/#search/from:a@b.c", 42, null];
const forged = { ...rows.gmail.card, links: bad.map((url) => ({ label: "x", url })) };
forged.mail_brief = { sections: [{ key: "news", title: "News", rows: [{ id: "x", text: "t", shown: true,
  links: bad.map((url) => ({ label: "y", url })) }] }] };
const f = slots();
fillCard(f, forged, rows.gmail);
const client = { links: anchors(f.links).length, face: anchors(f.face).length, linksHidden: f.links.hidden,
                 refused: bad.filter((u) => gmailLink(u)).length,
                 capped: linksOf(Array.from({ length: 6 }, (_, i) => ({ url: `https://mail.google.com/mail/u/0/#all/19aa00000000a00${i}` }))).length };

// 4. Rows never carry links.
const row = renderRow(rows.gmail.card, rows.gmail);
const rowLinks = byTag(row, "a").length;

// 5. A card without links leaves the slot empty and hidden (an older card reads as before).
const p = slots();
fillCard(p, { question: "q", why: "", options: [], meta: {}, details: "" }, { id: "X-1", state: "needs-owner" });
const plain = { linksHidden: p.links.hidden, links: p.links.children.length, faceHidden: p.face.hidden };

console.log(JSON.stringify({ brief, gmail, client, rowLinks, plain }));
