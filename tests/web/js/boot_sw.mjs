// Plan 5b Task 7: boot.js registers /static/sw.js (scope "/") for the desk and phone views when the page is a
// secure context with navigator.serviceWorker; never for the TV, the desk embedded in the TV page, a plain-http
// page or a browser without service workers. A failed registration is swallowed.
// Usage: node boot_sw.mjs <path to boot.js>. Prints one JSON line.
import { readFileSync } from "node:fs";

// boot.js has no import/export statements: each run imports its source as a fresh ES module (see boot_theme.mjs).
const SOURCE = readFileSync(process.argv[2], "utf-8");
const settle = () => new Promise((resolve) => setImmediate(resolve));
const errors = [];
process.on("unhandledRejection", (err) => { errors.push(String(err && err.message || err).slice(0, 60)); });

async function boot(search, n, { secure = true, sw = true, fail = false } = {}) {
  const calls = [];
  const node = () => ({ setAttribute() {}, append() {}, className: "" });
  globalThis.window = globalThis;
  globalThis.isSecureContext = secure;
  const nav = {};
  if (sw) {
    nav.serviceWorker = {
      register: (url, opts) => {
        calls.push([url, opts]);
        return fail ? Promise.reject(new Error("register failed")) : Promise.resolve({});
      },
    };
  }
  Object.defineProperty(globalThis, "navigator", { value: nav, configurable: true, writable: true });
  globalThis.location = { search };
  globalThis.matchMedia = () => ({ matches: false });
  globalThis.localStorage = { getItem: () => null };
  globalThis.document = {
    documentElement: { dataset: {} },
    title: "",
    body: node(),
    head: { append: (l) => { if (l.onload) l.onload({}); } },
    getElementById: () => ({ setAttribute() {}, content: { cloneNode: () => ({}) } }),
    createElement: (tag) => ({ tagName: String(tag).toUpperCase(), rel: "", href: "", onload: null, onerror: null }),
  };
  const before = errors.length;
  let threw = null;
  try {
    await import(`data:text/javascript,${encodeURIComponent(`${SOURCE}
// sw run ${n}`)}`);
  } catch (err) {
    threw = String(err && err.message || err);
  }
  for (let i = 0; i < 4; i++) await settle();
  // the module import of desk.js / tv.js fails under data: URLs (as in boot_theme.mjs); only a register error counts
  const swErrors = errors.slice(before).filter((e) => e.includes("register failed"));
  return { calls, threw, swErrors };
}

const SW = ["/static/sw.js", { scope: "/" }];
const same = (calls) => calls.length === 1 && JSON.stringify(calls[0]) === JSON.stringify(SW);
const desk = await boot("?mode=desk", 1);
const phone = await boot("?mode=phone", 2);
const tv = await boot("?mode=tv", 3);
const embedded = await boot("?mode=desk&embed=tv", 4);
const insecure = await boot("?mode=phone", 5, { secure: false });
const noSw = await boot("?mode=phone", 6, { sw: false });
const failing = await boot("?mode=desk", 7, { fail: true });

const runs = { desk, phone, tv, embedded, insecure, noSw, failing };
const ok = same(desk.calls) && same(phone.calls) && same(failing.calls)
  && [tv, embedded, insecure, noSw].every((r) => r.calls.length === 0)
  && Object.values(runs).every((r) => r.threw === null && r.swErrors.length === 0);
console.log(JSON.stringify({ boot_registers_sw_secure_only: ok }));
if (!ok) console.error(JSON.stringify(runs));
process.exit(0);
