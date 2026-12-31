// The shared card for the desk and the phone (Plan 5c). An ES module with no DOM queries: it fills the slot
// elements the page passes in and creates list rows. Every node is built with createElement and its text
// set through textContent; store text is never parsed as HTML.
//
//   fillCard(slots, card, item, handlers) -> {buttons, reply, press(id), details, more}
//     slots    = {title, meta, why, face, options, details, images?} (elements owned by the page)
//     card     = item.card from /api/items; item = the /api/items row (body, source, state, id)
//     handlers = {onPick(optionId), onChange(), onZoom(images, index)?}: onPick after an option is pressed (its
//                aria-pressed is already set), onChange when the details or "more options" disclosure opens or
//                closes, onZoom when an image (v0.16.0, slots.images) is tapped.
//     details / more: the Details and "more options" <details> it filled (or null), so a page that redraws the
//                card can keep them open.
//     slots.links (optional): the card's Gmail links (card.links, Hubs build Phase 7b) go there; a card with a
//                mail_brief block (a mail-brief notice) shows it in slots.face.
//   gmailLink(url) -> bool: the client allowlist (dragonos.maillinks): a Gmail thread or search link, nothing else
//   linksOf(list) -> [{label, url}]: the entries that pass gmailLink, at most four
//   fillLinks(slot, card) -> [a]: <a target=_blank rel="noopener noreferrer"> per link; the slot hidden when none
//   renderMailBrief(view) -> div.mail-brief: the mail brief's sections, rows and fold (card.mail_brief)
//   fillPlacement(slot, placement, handlers) -> {edit, move, result}
//     placement = item.placement from /api/items (Plan 5e) or null (the slot is then emptied and hidden)
//     handlers  = {onEditNeeds(needs), onMove(role)}: the needs edit button and the "Move to ..." button.
//     result: the line under it for the page's error text (class "result" / "result error").
//   renderRow(card, item, {project = true}) -> button.row[data-id][data-updated] (.card-only + lock, .laptop)
//   ageText(iso, now = Date.now()) -> "now" | "12 m" | "3 h" | "2 d" | "" (dragonos.cards.age_text)

const TEXT_OPTION = "_text";   // the free-text answer; its button reads "Reply"
const REPLY_LABEL = "Reply";
const CLOSED = new Set(["done", "dropped"]);   // rows of closed items read struck through
const MAX_BUTTONS = 6;         // B10: up to six option buttons, the rest under "more options"

function make(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

// className, not classList: the page's node tests run on fake elements that only keep className.
function addClass(node, cls) {
  const have = String(node.className || "").split(/\s+/).filter(Boolean);
  if (!have.includes(cls)) node.className = [...have, cls].join(" ");
}

function str(v) {
  return typeof v === "string" ? v : "";
}

// Python's datetime.fromisoformat, as dragonos.cards reads stamps: a stamp without an offset is UTC.
function parseStamp(stamp) {
  if (typeof stamp !== "string" || !stamp.trim()) return null;
  let text = stamp.trim();
  const m = /^(\d{4}-\d{2}-\d{2})(?:[T ](\d{2}:\d{2}(?::\d{2}(?:[.,]\d{1,6})?)?)([Zz]|[+-]\d{2}:?\d{2})?)?$/.exec(text);
  if (!m) return null;
  const [, day, time, zone] = m;
  text = `${day}T${time ? time.replace(",", ".") : "00:00"}${zone ? zone.replace("z", "Z") : "Z"}`;
  const when = Date.parse(text);
  return Number.isNaN(when) ? null : when;
}

// Under this many seconds an age reads "now" (dragonos.cards.age_text; fmtAge shares it)
const NOW_SECS = 120;

export function ageText(iso, now = Date.now()) {
  const when = parseStamp(iso);
  if (when === null) return "";
  const seconds = (now - when) / 1000;
  if (seconds < NOW_SECS) return "now";
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes} m`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours} h`;
  return `${Math.floor(hours / 24)} d`;
}

// v0.13.1 H7: seconds -> the words item rows use (ageText's: "now" under NOW_SECS, "N m", "N h", "N d"); "" for no age.
export function fmtAge(secs) {
  if (typeof secs !== "number" || !Number.isFinite(secs) || secs < 0) return "";
  if (secs < NOW_SECS) return "now";
  if (secs < 3600) return `${Math.floor(secs / 60)} m`;
  if (secs < 86400) return `${Math.floor(secs / 3600)} h`;
  return `${Math.floor(secs / 86400)} d`;
}

// The age the card shows: how long a question has waited, else how old the item is (as cards._meta).
function cardAge(card, item) {
  const meta = (card && card.meta) || {};
  return ageText(item && item.state === "needs-owner" ? meta.updated : meta.created);
}

// Recommended first, the item's order otherwise (the card is already in this order; sorting is a no-op).
function ordered(options) {
  const list = Array.isArray(options) ? options.filter((o) => o && typeof o.id === "string") : [];
  return list.map((o, i) => [o, i]).sort((a, b) => (b[0].recommended ? 1 : 0) - (a[0].recommended ? 1 : 0)
    || a[1] - b[1]).map(([o]) => o);
}

function labelOf(option) {
  return option.id === TEXT_OPTION ? REPLY_LABEL : (str(option.label) || option.id);
}

function optionButton(option, n) {
  const cls = ["opt", option.recommended ? "recommended" : "", option.id === TEXT_OPTION ? "reply" : ""]
    .filter(Boolean).join(" ");
  const btn = make("button", cls);
  btn.type = "button";
  btn.setAttribute("data-option", option.id);
  btn.dataset.option = option.id;
  btn.setAttribute("aria-pressed", "false");
  const head = make("span", "head");
  head.append(make("span", "label", labelOf(option)));
  if (option.recommended) head.append(make("span", "tag-rec", "recommended"));
  btn.append(make("span", "num", String(n)), head);
  if (str(option.description)) btn.append(make("span", "desc", option.description));
  return btn;
}

function metaParts(card, item) {
  const meta = (card && card.meta) || {};
  const parts = [];
  const kind = str(meta.kind);
  if (kind) parts.push(make("span", `pill kind-${kind.replace(/[^a-z0-9-]/gi, "")}`, kind));
  if (str(meta.class)) parts.push(make("span", "pill class-badge", meta.class));
  if (str(meta.project)) parts.push(make("span", "project", meta.project));
  const age = cardAge(card, item);
  if (age) parts.push(make("span", "age", age));
  const source = str(meta.source_label);
  if (source && source !== meta.project) parts.push(make("span", "source", source));
  // An adapter follow-up in flight / one that failed (Plan 5a): one muted line each.
  for (const key of ["pending", "unfinished"]) {
    if (str(meta[key])) parts.push(make("span", `meta-note ${key}`, meta[key]));
  }
  // v0.12.0 D3: the outcome rubric's count on the face.
  const rub = rubricOf(card);
  if (rub) parts.push(make("span", "meta-note rubric", `Done when: ${rub.met} of ${rub.total} met`));
  return parts;
}

// card.rubric = {met, total, lines: [{id, text, met, evidence}]} or null (dragonos.rubric.summary).
const RUBRIC_MARKS = { true: "✓", false: "✗" };   // anything else (ungraded) reads "·"

function rubricOf(card) {
  const r = card && card.rubric && typeof card.rubric === "object" ? card.rubric : null;
  if (!r || !Array.isArray(r.lines) || !r.lines.length) return null;
  return { met: Number(r.met) || 0, total: Number(r.total) || r.lines.length,
           lines: r.lines.filter((l) => l && typeof l === "object") };
}

// One line per criterion under Details: "✓ <text> (<evidence>)", "✗ <text>", "· <text>".
function rubricList(card) {
  const rub = rubricOf(card);
  if (!rub) return null;
  const list = make("ul", "rubric");
  for (const l of rub.lines) {
    const li = make("li", "rubric-line");
    li.append(make("span", "mark", RUBRIC_MARKS[String(l.met)] || "·"), " ", make("span", "text", str(l.text)));
    if (str(l.evidence)) li.append(" ", make("span", "evidence", `(${l.evidence})`));
    list.append(li);
  }
  return list;
}

function disclosure(cls, summary, onChange) {
  const box = make("details", cls);
  box.open = false;
  box.append(make("summary", null, summary));
  if (onChange) box.addEventListener("toggle", () => onChange());
  return box;
}

// v0.16.0: the card's images (card.images from /api/items: {url, label, alt, caption, width, height}), above the
// question. Same-origin /api/images/ urls only; lazy; each a button that asks for the zoom (handlers.onZoom(list, i)).
// Two sit side by side ("Draft" beside "Source"); option images read "A", "B" from their role.
export function imagesOf(card) {
  const list = card && Array.isArray(card.images) ? card.images : [];
  return list.filter((i) => i && typeof i.url === "string" && /^\/api\/images\/[0-9a-f]{64}\.(png|jpg|webp|svg)$/.test(i.url))
    .slice(0, 4);
}

export function fillImages(slot, card, handlers = {}) {
  const list = imagesOf(card);
  addClass(slot, "card-images");
  slot.className = String(slot.className || "").replace(/\bn[1-4]\b/g, "").trim() + (list.length ? ` n${list.length}` : "");
  const onZoom = typeof handlers.onZoom === "function" ? handlers.onZoom : null;
  const figs = list.map((im, i) => {
    const fig = make("figure", "card-image");
    const btn = make("button", "img-btn");
    btn.type = "button";
    const alt = str(im.alt) || str(im.label) || "Image";
    btn.setAttribute("aria-label", `Zoom: ${alt}`);
    const img = make("img");
    img.setAttribute("src", im.url);
    img.setAttribute("alt", alt);
    img.setAttribute("loading", "lazy");
    img.setAttribute("decoding", "async");
    if (im.width > 0 && im.height > 0) {
      img.setAttribute("width", String(im.width));
      img.setAttribute("height", String(im.height));
    }
    btn.append(img);
    btn.addEventListener("click", () => { if (onZoom) onZoom(list, i); });
    fig.append(btn);
    const words = [str(im.label), str(im.caption)].filter(Boolean);
    if (words.length) {
      const cap = make("figcaption");
      if (str(im.label)) cap.append(make("span", "img-label", im.label));
      if (str(im.label) && str(im.caption)) cap.append(" · ");
      if (str(im.caption)) cap.append(make("span", "img-caption", im.caption));
      fig.append(cap);
    }
    return fig;
  });
  slot.replaceChildren(...figs);
  slot.hidden = !figs.length;
  return figs;
}

// Hubs build Phase 7b: outside links. Only Gmail's all-mail thread form and its search form, on exactly
// https://mail.google.com, account u/0, matched over the whole string (the same test as dragonos.maillinks; the
// server already filtered, this is the second check). Anything else never becomes an <a>.
const GMAIL_THREAD = /^https:\/\/mail\.google\.com\/mail\/u\/0\/#all\/[0-9a-f]{12,20}$/;
const GMAIL_SEARCH = /^https:\/\/mail\.google\.com\/mail\/u\/0\/#search\/(?:[A-Za-z0-9._~-]|%[0-9A-Fa-f]{2}){1,300}$/;
const CONTROL_ESCAPE = /%(?:[01][0-9A-Fa-f]|7[Ff])/;
const MAX_LINKS = 4;
const LINK_LABEL_MAX = 40;

export function gmailLink(url) {
  if (typeof url !== "string") return false;
  return GMAIL_THREAD.test(url) || (GMAIL_SEARCH.test(url) && !CONTROL_ESCAPE.test(url));
}

export function linksOf(list) {
  const out = [];
  const seen = new Set();
  for (const l of Array.isArray(list) ? list : []) {
    if (out.length >= MAX_LINKS) break;
    if (!l || typeof l !== "object" || !gmailLink(l.url) || seen.has(l.url)) continue;
    seen.add(l.url);
    let label = str(l.label).replace(/\s+/g, " ").trim();
    if (label.length > LINK_LABEL_MAX) label = `${label.slice(0, LINK_LABEL_MAX - 1).trimEnd()}…`;
    out.push({ label: label || "Open in Gmail", url: l.url });
  }
  return out;
}

function linkNode(link) {
  const a = make("a", "mail-link", link.label);
  a.setAttribute("href", link.url);
  a.setAttribute("target", "_blank");
  a.setAttribute("rel", "noopener noreferrer");
  return a;
}

export function fillLinks(slot, card) {
  const anchors = linksOf(card && card.links).map(linkNode);
  addClass(slot, "card-links");
  slot.replaceChildren(...anchors);
  slot.hidden = !anchors.length;
  return anchors;
}

// One <ul> of brief rows: a topic line where the group changes (news), then per row its text, a muted line and its
// links. data-id keeps the brief's stable item id (for the later "lines opened" count).
function mailRows(rows) {
  const list = make("ul", "mail-rows");
  let group = "";
  for (const r of rows) {
    const g = str(r.group);
    if (g && g !== group) list.append(make("li", "mail-group", g));
    group = g;
    const li = make("li", "mail-row");
    li.setAttribute("data-id", str(r.id));
    li.dataset.id = str(r.id);
    li.append(make("span", "mail-text", str(r.text)));
    if (str(r.sub)) li.append(make("span", "mail-sub", r.sub));
    const links = linksOf(r.links);
    if (links.length) {
      const box = make("span", "mail-links");
      box.append(...links.map(linkNode));
      li.append(box);
    }
    list.append(li);
  }
  return list;
}

export function renderMailBrief(view) {
  const box = make("div", "mail-brief");
  const sections = view && Array.isArray(view.sections) ? view.sections : [];
  for (const s of sections) {
    if (!s || typeof s !== "object") continue;
    const sec = make("section", "mail-section");
    sec.setAttribute("data-section", str(s.key));
    sec.append(make("h3", null, str(s.title)));
    const rows = Array.isArray(s.rows) ? s.rows.filter((r) => r && typeof r === "object") : [];
    const shown = rows.filter((r) => r.shown !== false);
    const folded = rows.filter((r) => r.shown === false);
    if (!rows.length) sec.append(make("p", "mail-empty", "nothing"));
    if (shown.length) sec.append(mailRows(shown));
    if (folded.length) {
      const more = make("details", "mail-more");
      more.open = false;
      more.append(make("summary", null, `${folded.length} more`), mailRows(folded));
      sec.append(more);
    }
    box.append(sec);
  }
  return box;
}

export function fillCard(slots, card, item, handlers = {}) {
  const c = card || {};
  const it = item || {};
  const onPick = typeof handlers.onPick === "function" ? handlers.onPick : null;
  const onChange = typeof handlers.onChange === "function" ? handlers.onChange : null;
  if (slots.images) fillImages(slots.images, c, handlers);

  addClass(slots.title, "card-q");
  slots.title.textContent = str(c.question) || str(it.title);

  addClass(slots.meta, "meta");
  slots.meta.replaceChildren(...metaParts(c, it));

  addClass(slots.why, "why");
  slots.why.textContent = str(c.why);
  slots.why.hidden = !str(c.why);

  if (slots.links) fillLinks(slots.links, c);

  // The face: a laptop permission's exact tool input, verbatim (no trim, up to the store's 8000 chars); a mail
  // brief's sections (Hubs build Phase 7b).
  addClass(slots.face, "face");
  if (c.face_details) {
    slots.face.replaceChildren(make("pre", "exact", typeof it.body === "string" ? it.body : ""));
    slots.face.hidden = false;
  } else if (c.mail_brief && typeof c.mail_brief === "object") {
    slots.face.replaceChildren(renderMailBrief(c.mail_brief));
    slots.face.hidden = false;
  } else {
    slots.face.replaceChildren();
    slots.face.hidden = true;
  }

  // Options: up to six buttons, then the rest inside a collapsed "more options".
  const options = ordered(c.options);
  const buttons = options.map((o, i) => optionButton(o, i + 1));
  const press = (id) => {
    for (const b of buttons) b.setAttribute("aria-pressed", String(b.dataset.option === id));
  };
  for (const b of buttons) {
    b.addEventListener("click", () => {
      if (b.disabled) return;
      press(b.dataset.option);
      if (onPick) onPick(b.dataset.option);
    });
  }
  addClass(slots.options, "options");
  const shown = buttons.slice(0, MAX_BUTTONS);
  const rest = buttons.slice(MAX_BUTTONS);
  let more = null;
  if (rest.length) {
    more = disclosure("more-options", `${rest.length} more option${rest.length === 1 ? "" : "s"}`, onChange);
    more.append(...rest);
    slots.options.replaceChildren(...shown, more);
  } else {
    slots.options.replaceChildren(...shown);
  }

  // Details: the rubric lines (v0.12.0 D3), then the raw text, collapsed. Never on a row (C12).
  const details = str(c.details);
  const rubric = rubricList(c);
  const inside = [...(rubric ? [rubric] : []), ...(details || !rubric ? [make("pre", null, details)] : [])];
  const any = !!details || !!rubric;
  const box = typeof slots.details.tagName === "string" && slots.details.tagName.toUpperCase() === "DETAILS"
    ? slots.details : null;
  let detailsBox = null;
  if (box) {
    detailsBox = any ? box : null;
    addClass(box, "details");
    box.open = false;
    box.replaceChildren(make("summary", null, "Details"), ...inside);
    box.hidden = !any;
  } else {
    if (any) {
      const d = disclosure("details", "Details", onChange);
      d.append(...inside);
      detailsBox = d;
      slots.details.replaceChildren(d);
    } else {
      slots.details.replaceChildren();
    }
    slots.details.hidden = !any;
  }

  return { buttons, reply: buttons.find((b) => b.dataset.option === TEXT_OPTION) || null, press,
           details: detailsBox, more };
}

// The lock glyph of a card-only row: an SVG <use> of the page's #lock sprite symbol. An SVG node's className is
// read-only in a browser, so the class goes through setAttribute (and onto className where it is a plain string).
const SVG_NS = "http://www.w3.org/2000/svg";
function lockGlyph() {
  const svg = typeof document.createElementNS === "function"
    ? document.createElementNS(SVG_NS, "svg") : document.createElement("svg");
  svg.setAttribute("class", "lock");
  if (typeof svg.className === "string") svg.className = "lock";
  svg.setAttribute("aria-hidden", "true");
  const use = typeof document.createElementNS === "function"
    ? document.createElementNS(SVG_NS, "use") : document.createElement("use");
  use.setAttribute("href", "#lock");
  svg.append(use);
  return svg;
}

// opts.project (default true): false drops the project from the meta (the phone's quiet rows sit under a heading
// that names it). A card_only card gets class card-only and a lock glyph with visually hidden words before its
// chip; a laptop-source item gets class laptop; data-updated carries the item's stamp (v0.12.2 G3.6).
export function renderRow(card, item, { project = true } = {}) {
  const c = card || {};
  const it = item || {};
  const meta = c.meta || {};
  const cardOnly = c.card_only === true;
  const row = make("button", ["row", it.needs_you ? "needs" : "", CLOSED.has(it.state) ? "done" : "",
    cardOnly ? "card-only" : "", it.source === "laptop" ? "laptop" : ""].filter(Boolean).join(" "));
  row.type = "button";
  row.setAttribute("data-id", str(it.id));
  row.dataset.id = str(it.id);
  row.setAttribute("data-updated", str(it.updated));
  row.dataset.updated = str(it.updated);
  const where = [project ? str(meta.project) : "", str(meta.kind)].filter(Boolean).join(" · ");
  // The id lives in data-id only; the question, where it is from, its age and the recommended answer (a
  // ghost chip) are all the row says.
  const age = make("span", "age", cardAge(c, it));
  age.setAttribute("data-stamp", str(it.state === "needs-owner" ? meta.updated : meta.created));   // 0.14.5
  row.append(make("span", "dot"), make("span", "q", str(c.question) || str(it.title)), age, make("span", "meta", where));
  if (cardOnly) row.append(lockGlyph(), make("span", "sr-only", "card only"));
  const rec = ordered(c.options).find((o) => o.recommended);
  if (rec) row.append(make("span", "chip", labelOf(rec)));
  return row;
}

// The display word for a host role (dragonos.lanes.hosts.display_host): "box" for vps and box.
export function roleWord(role) {
  return role === "vps" || role === "box" ? "box" : str(role);
}

// Plan 5e: where the item's lane runs and why, its needs as chips with an edit button, the move button and
// a red "unpushed: <reason>" chip.
export function fillPlacement(slot, placement, handlers = {}) {
  const p = placement && typeof placement === "object" ? placement : null;
  addClass(slot, "place");
  if (!p) {
    slot.replaceChildren();
    slot.hidden = true;
    return { edit: null, move: null, result: null };
  }
  const line = make("p", ["place-line", p.fits === false ? "nofit" : ""].filter(Boolean).join(" "));
  line.append(make("span", "place-reason", str(p.reason) || roleWord(p.role)));
  const needs = Array.isArray(p.needs) ? p.needs.filter((w) => typeof w === "string") : [];
  const chips = make("span", "needs");
  for (const w of needs) chips.append(make("span", "chip need", w));
  const edit = make("button", "needs-edit", "Edit needs");
  edit.type = "button";
  edit.addEventListener("click", () => {
    if (!edit.disabled && typeof handlers.onEditNeeds === "function") handlers.onEditNeeds(needs.slice());
  });
  chips.append(edit);
  line.append(chips);
  if (str(p.unpushed)) line.append(make("span", "chip unpushed", `unpushed: ${p.unpushed}`));
  let move = null;
  if (str(p.move_to)) {
    move = make("button", "move", `Move to ${roleWord(p.move_to)}`);
    move.type = "button";
    move.dataset.role = p.move_to;
    move.setAttribute("data-role", p.move_to);
    move.addEventListener("click", () => {
      if (!move.disabled && typeof handlers.onMove === "function") handlers.onMove(p.move_to);
    });
    line.append(move);
  }
  const result = make("p", "result");
  result.setAttribute("role", "status");
  slot.replaceChildren(line, result);
  slot.hidden = false;
  return { edit, move, result };
}
