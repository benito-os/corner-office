// Plan 5c Task 7: boot.js for the desk view loads tokens.css, card.css, desk.css (in that order) and imports
// desk.js only after all three settle; ?embed=tv forces data-theme="dark" (C6). The tv view keeps tv.css.
// Usage: node boot_theme.mjs <path to boot.js>. Prints one JSON line.
import { readFileSync } from "node:fs";

// boot.js has no import/export statements, so node would load a file path as CommonJS (cached once);
// each run imports its source as a fresh ES module instead, as the browser does.
const SOURCE = readFileSync(process.argv[2], "utf-8");

const settle = () => new Promise((resolve) => setImmediate(resolve));
const imports = [];
process.on("unhandledRejection", (err) => { imports.push(String(err && err.message || err).slice(0, 60)); });

async function boot(search, n) {
  const links = [];
  const root = { dataset: {} };
  const node = () => ({ setAttribute() {}, append() {}, className: "" });
  globalThis.window = globalThis;
  globalThis.location = { search };
  globalThis.matchMedia = () => ({ matches: false });
  globalThis.document = {
    documentElement: root,
    title: "",
    body: node(),
    head: { append: (l) => links.push(l) },
    getElementById: () => ({ setAttribute() {}, content: { cloneNode: () => ({}) } }),
    createElement: (tag) => ({ tagName: String(tag).toUpperCase(), rel: "", href: "", onload: null, onerror: null }),
  };
  imports.length = 0;
  await import(`data:text/javascript,${encodeURIComponent(`${SOURCE}
// run ${n}`)}`);
  await settle();
  const steps = [];
  for (const [i, l] of links.entries()) {
    await settle();
    steps.push({ beforeLoad: imports.length });
    (i === 1 ? l.onerror : l.onload)({});   // a failed sheet still lets the page boot
  }
  for (let i = 0; i < 5; i++) await settle();
  return { theme: root.dataset.theme ?? null, embed: root.dataset.embed ?? null, mode: root.dataset.mode,
           links: links.map((l) => ({ tag: l.tagName, rel: l.rel, href: l.href })),
           importedBeforeLast: steps.map((s) => s.beforeLoad), imports: imports.slice() };
}

const embedded = await boot("?mode=desk&embed=tv", 1);
const plain = await boot("?mode=desk", 2);
const phone = await boot("?mode=phone", 3);
const tv = await boot("?mode=tv", 4);
console.log(JSON.stringify({ embedded, plain, phone, tv }));
process.exit(0);
