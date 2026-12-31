// Plan 5 Task 3: desk.js takes ?token= from the URL into localStorage["dragonos_token"], strips it from the
// address bar, hellos with it before the first load, and a later boot without ?token= hellos with the
// stored one. Usage: node desk_token.mjs <path to desk.js>. Prints one JSON line.
import { pathToFileURL } from "node:url";
import { fakeDocument, installFakeWeb, settle } from "./fakeweb.mjs";

installFakeWeb();
fakeDocument();
const store = new Map();
globalThis.localStorage = {
  getItem: (k) => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => { store.set(k, String(v)); },
  removeItem: (k) => { store.delete(k); },
};
function setUrl(href) {
  const u = new URL(href);
  globalThis.location = { href: u.href, search: u.search, pathname: u.pathname, hash: u.hash,
                          origin: u.origin, host: u.host, protocol: u.protocol };
}
globalThis.history = { replaceState(_s, _t, url) { setUrl(new URL(url, location.href).href); } };

const order = [];
const hellos = [];
const bodies = {
  "/api/status": () => ({ store: "", counts: {}, errors: [], ledger: [] }),
  "/api/projects": () => [],
  "/api/items": () => [],
  "/api/brief": () => ({ date: null, text: "" }),
  "/api/orchestrator": () => ({ enabled: false, state: "off" }),
  "/api/hello": () => ({ device: "desk", kind: "desk", mode: "desk" }),
};
globalThis.fetch = async (path, opts = {}) => {
  order.push(path);
  if (path === "/api/hello") hellos.push(JSON.parse(opts.body));
  const body = bodies[path] ? bodies[path]() : { error: "not found" };
  const status = bodies[path] ? 200 : 404;
  return { status, ok: status === 200, json: async () => body };
};

const desk = pathToFileURL(process.argv[2]).href;
setUrl("http://desk:8780/?mode=desk&token=tok-d");
await import(`${desk}?boot=1`);
for (let i = 0; i < 6; i++) await settle();
const first = { hello: hellos[0], stored: store.get("dragonos_token") ?? null, href: location.href,
                order: order.slice() };

order.length = 0;
setUrl("http://desk:8780/?mode=desk");
await import(`${desk}?boot=2`);
for (let i = 0; i < 6; i++) await settle();
const second = { hello: hellos[1], order: order.slice() };

console.log(JSON.stringify({ first, second }));
process.exit(0);
