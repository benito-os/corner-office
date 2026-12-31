// Minimal fake DOM, event stream, fetch recorder and (optionally) clock for running /static/tv.js under node.
// Ported from an earlier version: the WebSocket is replaced by FakeEventSource
// (frames in) and a fetch recorder (frames out). `sent` keeps Dragon's message shapes: each POST is mapped
// back to the frame Dragon sent over the socket (POST /api/seen -> {type: "seen_end", ...body}).
import { pathToFileURL } from "node:url";
import { FakeEventSource, fakeFetch, settle } from "./fakeweb.mjs";

export { FakeEventSource, settle };

export function fakeEl() {
  const el = {
    textContent: "", className: "", hidden: false, value: "", src: "", id: "", dataset: {}, style: {},
    children: [], scrollTop: 0, scrollHeight: 0, clientHeight: 0, parent: null,
    classList: {
      set: new Set(),
      add(c) { this.set.add(c); }, remove(c) { this.set.delete(c); },
      toggle(c, on) { const v = on === undefined ? !this.set.has(c) : !!on; v ? this.set.add(c) : this.set.delete(c); return v; },
      contains(c) { return this.set.has(c); },
    },
    replaceChildren(...k) { el.children = [...k]; for (const c of k) if (c && typeof c === "object") c.parent = el; },
    append(...k) { el.children.push(...k); for (const c of k) if (c && typeof c === "object") c.parent = el; },
    remove() { if (el.parent) el.parent.children = el.parent.children.filter((c) => c !== el); el.parent = null; },
    replaceWith() {}, focus() {}, blur() {},
    // Hearth: a raster head goes in right after the inline svg; `next` records it (the fake has no tree above).
    after(...k) { el.next = k[0]; if (el.parent) el.parent.children.splice(el.parent.children.indexOf(el) + 1, 0, ...k); },
  };
  return el;
}

// A manual clock: advance(ms) runs due timers in time order. Installed before tv.js loads.
export function fakeClock() {
  let now = 1_000_000;
  let id = 0;
  const timers = new Map();
  globalThis.setTimeout = (fn, ms = 0) => { timers.set(++id, { at: now + ms, fn, every: 0 }); return id; };
  globalThis.setInterval = (fn, ms = 0) => { timers.set(++id, { at: now + ms, fn, every: Math.max(1, ms) }); return id; };
  globalThis.clearTimeout = globalThis.clearInterval = (i) => { timers.delete(i); };
  Date.now = () => now;
  return {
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

export const images = [];   // every Image the page created, to fire onload/onerror by hand

// POST path -> the Dragon frame type it carries.
const FRAME_OF = { "/api/control": "control", "/api/seen": "seen_end", "/api/utterance": "utterance",
                   "/api/audio": "audio", "/api/choose": "choose" };

// Let the page's queued POSTs go out (each waits for the one before it).
export async function drain() { for (let i = 0; i < 3; i++) await settle(); }

// options.search: the page URL's query; options.responses: path -> statuses (fakeweb.fakeFetch);
// options.beforeOpen(): runs after tv.js is imported, before the hello settles and the stream opens.
export async function loadApp(appPath, { reducedMotion = false, search = "?mode=tv&token=t", responses = {}, bodies = {},
                                         beforeOpen = null, open = true } = {}) {
  const els = {};
  const listeners = {};
  const created = [];   // every element the page made with createElement, in order
  globalThis.document = {
    getElementById: (id) => (els[id] ||= fakeEl()),
    createElement: (tag) => { const e = Object.assign(fakeEl(), { tagName: String(tag).toUpperCase() }); created.push(e); return e; },
    createTextNode: (t) => ({ textContent: t }),
    addEventListener(name, fn) { (listeners[name] ||= []).push(fn); },
    body: fakeEl(),
    visibilityState: "visible",
  };
  globalThis.window = globalThis;
  globalThis.addEventListener = () => {};
  globalThis.innerWidth = 1920;
  globalThis.innerHeight = 1080;
  globalThis.location = { search, pathname: "/", host: "tv", protocol: "http:", href: "http://tv/" + search,
                          origin: "http://tv" };
  const replaced = [];
  globalThis.history = {
    replaceState(_s, _t, url) {
      replaced.push(url);
      const u = new URL(url, "http://tv/");
      location.search = u.search;
      location.href = u.href;
    },
  };
  globalThis.matchMedia = (q) => ({ matches: reducedMotion && q.includes("reduce") });
  // A src containing "cached" is already in the cache: complete with a height the moment src is set.
  globalThis.Image = class {
    constructor() {
      const e = fakeEl();
      e.complete = false; e.naturalHeight = 0;
      let src = "";
      Object.defineProperty(e, "src", {
        get: () => src,
        set: (v) => { src = v; if (String(v).includes("cached")) { e.complete = true; e.naturalHeight = 10; } },
      });
      images.push(e);
      return e;
    }
  };
  // Audio: every decodeAudioData call is a wav the page tried to play (counted in audio.decoded).
  const audio = { decoded: 0, started: 0 };
  globalThis.AudioContext = class {
    constructor() { this.state = "running"; this.destination = {}; }
    resume() { return Promise.resolve(); }
    decodeAudioData() { audio.decoded += 1; return Promise.resolve({}); }
    createBufferSource() { return { connect: (g) => g, start() { audio.started += 1; }, stop() {}, disconnect() {} }; }
    createGain() { return { gain: { value: 1 }, connect: (d) => d }; }
  };
  globalThis.atob = globalThis.atob || ((b) => Buffer.from(b, "base64").toString("binary"));
  globalThis.EventSource = FakeEventSource;
  // The fetch recorder: `calls` has every request (path, method, body); `sent` the Dragon frames.
  const calls = fakeFetch({ "/static/assets.json": [404], ...responses }, bodies);
  const recorder = globalThis.fetch;
  const sent = [];
  globalThis.fetch = (path, opts = {}) => {
    const type = FRAME_OF[path];
    if (type && opts.body) sent.push({ type, ...JSON.parse(opts.body) });
    return recorder(path, opts);
  };
  await import(pathToFileURL(appPath).href);
  if (beforeOpen) beforeOpen();
  await drain();                       // the hello answers, the stream is created
  const stream = () => FakeEventSource.instances[FakeEventSource.instances.length - 1];
  if (open) { stream().open(); await drain(); }
  const fire = (name) => { for (const fn of listeners[name] || []) fn({ target: null }); };
  return { els, sent, calls, replaced, audio, fire, stream, drain, created,
           deliver: (m) => stream().message(m) };
}
