// Plan 5c Task 7: brief.js renders the brief's markdown subset as DOM nodes (no HTML parsing).
// Usage: node brief_render.mjs <path to brief.js>. Prints one JSON line.
import { pathToFileURL } from "node:url";
import { installRichDom, walk, byTag } from "./richdom.mjs";

const { el } = installRichDom();
const { renderBrief } = await import(pathToFileURL(process.argv[2]).href);

const shape = (n) => (n.tagName === "#TEXT" ? n.textContent
  : { tag: n.tagName.toLowerCase(), ...(n.className ? { cls: n.className } : {}),
      ...(n.attrs && n.attrs.href ? { href: n.attrs.href } : n.href ? { href: n.href } : {}),
      kids: n.children.length ? n.children.map(shape) : n.textContent ? [n.textContent] : [] });
const render = (text, onItem = () => {}) => {
  const host = el("div");
  host.append(renderBrief(text, onItem));
  return host;
};

// The task's case.
const seen = [];
const host = render("# A\n- one\n- **two**\n\nsee OPS-1@48cf4837", (id) => seen.push(id));
const links = walk(host).filter((n) => n.tagName === "A");
const clicks = links.map((a) => a.click().defaultPrevented);
const basic = { tree: host.children.map(shape), seen, clicks };

// Headings, paragraphs joined across lines, code, bold, bare ids, markup inside code left alone,
// HTML-looking text kept as text, unclosed markers kept literally, an id inside code not linked.
const rich = render([
  "## Today", "### Small", "", "first line", "second line with `dragonos tick`", "",
  "- `**not bold**` and <b>x</b>", "- NOVA-12 and BIK-7@deadbeef and bik-7 and A-1 and TOOLONGX-3 and BIK-014r and BIK-14r@deadbeef and BIK-9rr",
  "", "a **dangling marker", "", "`OPS-9` stays code",
].join("\n"));
const richTree = rich.children.map(shape);
const richLinks = walk(rich).filter((n) => n.tagName === "A").map((a) => a.textContent);

// Empty and whitespace-only input render nothing.
const empty = { blank: render("").children.length, spaces: render("  \n \n").children.length };

// The fragment's text is the input's text minus markers (no characters invented).
const plain = render("- **a** `b` c").textContent;

console.log(JSON.stringify({ basic, richTree, richLinks, empty, plain,
                             strongs: byTag(host, "strong").map((s) => s.textContent) }));
process.exit(0);
