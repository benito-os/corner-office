// A fake EventSource, a fetch recorder and a manual clock, for running the page's modules
// under node. Install with installFakeWeb() before importing the module under test.

export const log = [];   // "fetch POST /api/hello" / "es /api/events" / "es close", in order

export class FakeEventSource {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSED = 2;
  static instances = [];

  constructor(url) {
    this.url = url;
    this.readyState = FakeEventSource.CONNECTING;
    this.onopen = null;
    this.onmessage = null;
    this.onerror = null;
    FakeEventSource.instances.push(this);
    log.push(`es ${url}`);
  }

  open() {
    this.readyState = FakeEventSource.OPEN;
    if (this.onopen) this.onopen({});
  }

  message(frame) {
    if (this.onmessage) this.onmessage({ data: JSON.stringify(frame) });
  }

  // closed=true: the browser gave up (a non-200 answer); false: it retries by itself.
  error(closed) {
    this.readyState = closed ? FakeEventSource.CLOSED : FakeEventSource.CONNECTING;
    if (this.onerror) this.onerror({});
  }

  close() {
    this.readyState = FakeEventSource.CLOSED;
    log.push("es close");
  }
}

// responses: path -> array of statuses handed out in order (the last one repeats).
export function fakeFetch(responses = {}, bodies = {}) {
  const calls = [];
  globalThis.fetch = async (path, opts = {}) => {
    calls.push({ path, method: opts.method || "GET", body: opts.body ? JSON.parse(opts.body) : null });
    log.push(`fetch ${opts.method || "GET"} ${path}`);
    const queue = responses[path] || [200];
    const status = queue.length > 1 ? queue.shift() : queue[0];
    return { status, ok: status >= 200 && status < 300, json: async () => bodies[path] ?? ({ status }) };
  };
  return calls;
}

// A manual clock: advance(ms) runs due timers in time order.
export function fakeClock() {
  let now = 1_000_000;
  let id = 0;
  const timers = new Map();
  globalThis.setTimeout = (fn, ms = 0) => { timers.set(++id, { at: now + ms, fn, every: 0 }); return id; };
  globalThis.setInterval = (fn, ms = 0) => {
    timers.set(++id, { at: now + ms, fn, every: Math.max(1, ms) });
    return id;
  };
  globalThis.clearTimeout = globalThis.clearInterval = (i) => { timers.delete(i); };
  Date.now = () => now;
  return {
    pending: () => [...timers.values()].filter((t) => !t.every).map((t) => t.at - now)
      .sort((a, b) => a - b),
    advance(ms) {
      const end = now + ms;
      for (;;) {
        let next = null;
        for (const [k, t] of timers) if (t.at <= end && (!next || t.at < next[1].at)) next = [k, t];
        if (!next) break;
        const [k, t] = next;
        now = t.at;
        if (t.every) t.at += t.every; else timers.delete(k);
        t.fn();
      }
      now = end;
    },
  };
}

// A forgiving fake DOM element: unknown methods are no-ops returning another fake element. Listeners and
// attributes are kept (fire() runs a node's listeners); createElement(tag) records tagName.
export function fakeEl(tag) {
  const data = { dataset: {}, children: [], hidden: false, disabled: false, value: "",
    textContent: "", className: "", scrollTop: 0, scrollHeight: 0, clientHeight: 0, open: false,
    attrs: {}, listeners: {} };
  if (tag) data.tagName = String(tag).toUpperCase();
  if (globalThis.Node) Object.setPrototypeOf(data, globalThis.Node.prototype);   // el(...) appends it as a node
  const proxy = new Proxy(data, {
    get(target, prop) {
      if (prop in target) return target[prop];
      if (typeof prop === "symbol" || prop === "then") return undefined;
      if (prop === "addEventListener") return (name, fn) => { (target.listeners[name] ||= []).push(fn); };
      if (prop === "setAttribute") return (k, v) => { target.attrs[k] = String(v); };
      if (prop === "getAttribute") return (k) => (k in target.attrs ? target.attrs[k] : null);
      if (prop === "removeAttribute") return (k) => { delete target.attrs[k]; };
      if (prop === "querySelectorAll") return () => [];
      if (prop === "closest") return () => null;
      if (prop === "replaceChildren") return (...k) => { target.children = k; };
      if (prop === "append") return (...k) => { target.children.push(...k); };
      if (prop === "showModal") return () => { target.open = true; };
      return () => fakeEl();
    },
  });
  return proxy;
}

// document and window for a page module; listeners[name] are the document's handlers.
export function fakeDocument() {
  const els = {};
  const listeners = {};
  globalThis.Node = class {};
  globalThis.window = globalThis;
  globalThis.document = {
    getElementById: (id) => (els[id] ||= fakeEl()),
    createElement: (tag) => fakeEl(tag),
    createTextNode: (t) => ({ textContent: t }),
    createDocumentFragment: () => fakeEl("#fragment"),
    querySelector: () => fakeEl(),
    addEventListener(name, fn) { (listeners[name] ||= []).push(fn); },
  };
  return { els, listeners };
}

// Run a fake node's listeners for one event.
export function fire(node, name, event = {}) {
  for (const fn of (node && node.listeners && node.listeners[name]) || []) {
    fn({ preventDefault() {}, stopPropagation() {}, target: node, ...event });
  }
}

// The text a fake node shows: its own text when it has no children, else its children's, in order.
export function deepText(node) {
  if (!node) return "";
  const kids = node.children || [];
  return kids.length ? kids.map(deepText).join("") : String(node.textContent ?? "");
}

// Every fake node under (and including) node, depth first.
export function walk(node, out = []) {
  if (!node) return out;
  out.push(node);
  for (const c of node.children || []) walk(c, out);
  return out;
}

// Let awaited promises (fetch, json) settle.
export const settle = () => new Promise((resolve) => setImmediate(resolve));

export function installFakeWeb(responses) {
  globalThis.EventSource = FakeEventSource;
  return { calls: fakeFetch(responses), clock: fakeClock() };
}
