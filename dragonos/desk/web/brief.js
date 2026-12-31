// The orchestrator's brief, rendered as DOM nodes (Plan 5c). A small markdown subset, no HTML parsing:
// "#", "##", "###" headings -> h2, h3, h4; "- " lines -> ul > li; blank-line separated paragraphs -> p;
// **bold** -> strong; `code` -> code; item ids (OPS-12, BIK-014r, OPS-12@48cf4837) -> a.item-link that calls
// onItem(id). Anything else (HTML-looking text, an unclosed marker) stays literal text.
//
//   renderBrief(text, onItem) -> DocumentFragment

const ITEM_ID = /\b[A-Z]{2,6}-\d+[a-z]?(?:@[0-9a-f]{8})?\b/g;   // v0.15.1: one letter suffix (BIK-014r)
const CODE = /`([^`]+)`/g;
const BOLD = /\*\*(.+?)\*\*/g;
const HEADING = /^(#{1,3})\s+(.*)$/;
const BULLET = /^\s*-\s+(.*)$/;

// Split text on a pattern: plain runs go through `plain`, matches through `hit`.
function split(text, pattern, hit, plain) {
  const out = [];
  let last = 0;
  pattern.lastIndex = 0;
  for (let m = pattern.exec(text); m; m = pattern.exec(text)) {
    if (m.index > last) out.push(...plain(text.slice(last, m.index)));
    out.push(hit(m));
    last = m.index + m[0].length;
  }
  if (last < text.length) out.push(...plain(text.slice(last)));
  return out;
}

function inline(text, onItem) {
  const ids = (t) => split(t, ITEM_ID, (m) => {
    const id = m[0];
    const a = document.createElement("a");
    a.className = "item-link";
    a.setAttribute("href", "#");
    a.textContent = id;
    a.addEventListener("click", (event) => {
      event.preventDefault();
      if (typeof onItem === "function") onItem(id);
    });
    return a;
  }, (s) => [document.createTextNode(s)]);
  const bold = (t) => split(t, BOLD, (m) => {
    const strong = document.createElement("strong");
    strong.append(...ids(m[1]));
    return strong;
  }, ids);
  return split(text, CODE, (m) => {
    const code = document.createElement("code");
    code.textContent = m[1];
    return code;
  }, bold);
}

export function renderBrief(text, onItem) {
  const frag = document.createDocumentFragment();
  const lines = String(text ?? "").replace(/\r\n?/g, "\n").split("\n");
  let para = [];
  let list = null;
  const flushPara = () => {
    if (!para.length) return;
    const p = document.createElement("p");
    p.append(...inline(para.join(" "), onItem));
    frag.append(p);
    para = [];
  };
  const flushList = () => {
    if (list) frag.append(list);
    list = null;
  };
  for (const raw of lines) {
    const line = raw.trimEnd();
    if (!line.trim()) { flushPara(); flushList(); continue; }
    const heading = HEADING.exec(line);
    if (heading) {
      flushPara(); flushList();
      const h = document.createElement(`h${heading[1].length + 1}`);
      h.append(...inline(heading[2].trim(), onItem));
      frag.append(h);
      continue;
    }
    const bullet = BULLET.exec(line);
    if (bullet) {
      flushPara();
      if (!list) list = document.createElement("ul");
      const li = document.createElement("li");
      li.append(...inline(bullet[1], onItem));
      list.append(li);
      continue;
    }
    flushList();
    para.push(line.trim());
  }
  flushPara();
  flushList();
  return frag;
}
