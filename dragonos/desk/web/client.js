// DragonOS page transport: hello, JSON POSTs and the /api/events stream.
// The device token (when a shell has one) lives only in this module's memory.

const BACKOFF_MIN_MS = 1000;
const BACKOFF_MAX_MS = 30000;

let helloBody = {};
let lastHello = null;

// The last 200 hello body ({device, kind, mode, audio}), or null before one.
export function helloInfo() { return lastHello; }

export function setHello({ token, device, mode }) {
  helloBody = { device, mode };
  if (token) helloBody.token = token;
}

// v0.14.4: every request gives up after a while instead of hanging on a dead link (a phone between networks, the
// tailnet path not ready). A timeout rejects with an Error whose name is "TimeoutError" and whose message says so.
export const GET_TIMEOUT_MS = 12000;
export const POST_TIMEOUT_MS = 15000;
// The POSTs that wait on purpose: a lane start, stop, send or reply (git, the wrap-up turn, a lane start behind a
// send), an item's session open and the session routes (a host connect), the orchestrator's tick, and the TV's speech
// (transcription and the reply). The budget covers the server's longest wait (runner STOP_CALL_TIMEOUT, 420 s).
const SLOW_POSTS = [/^\/api\/items\/[^/]+\/lane\/(stop|start|send|reply)$/, /^\/api\/items\/[^/]+\/session$/,
  /^\/api\/sessions(\/[^/]+(\/[a-z-]+)?)?$/, /^\/api\/orchestrator\/tick$/, /^\/api\/(audio|utterance)$/];
const SLOW_POST_MS = 450000;

export async function fetchWithTimeout(url, opts = {}, ms = GET_TIMEOUT_MS) {
  if (typeof AbortController !== "function" || !(ms > 0)) return fetch(url, opts);
  const ctl = new AbortController();
  let timedOut = false;
  const timer = setTimeout(() => { timedOut = true; ctl.abort(); }, ms);
  try {
    return await fetch(url, { ...opts, signal: ctl.signal });
  } catch (err) {
    if (!timedOut) throw err;
    const e = new Error("no answer from the box (timed out)");
    e.name = "TimeoutError";
    throw e;
  } finally {
    clearTimeout(timer);
  }
}

// v0.14.6: while the box restarts (a deploy: about 15 s) the HTTPS proxy in front of it (tailscale serve) answers 502
// (503 from a proxy that says so, or serve's own "closing" during shutdown). A GET is sent again every RESTART_RETRY_MS
// for up to RESTART_BUDGET_MS, quietly: the owner sees it take a little longer, not an error. A POST is retried only
// when it is safe to send twice (RETRY_POSTS: hello, and the answer/later/undo routes, which carry the item's nonce
// so a second copy is refused as stale) AND the 502 came back fast (under FAST_FAIL_MS: a refused connection, not a
// request the desk took and then died on). Every other POST (a session reply, a lane start, a TV utterance) is sent
// once and its caller words the failure (review 0.14.6 I-3).
export const RESTART_STATUSES = new Set([502, 503]);
export const RESTART_RETRY_MS = 2000;
export const RESTART_BUDGET_MS = 30000;
export const FAST_FAIL_MS = 1000;
const RETRY_POSTS = [/^\/api\/hello$/, /^\/api\/items\/[^/]+\/(answer|later|undo)$/];
const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

// call() is a fetch-like thunk answering {status}; the first answer that is not a restart status (or the last one when
// the budget is spent) is returned. Network errors and timeouts pass through (the caller words them). With
// ``fastOnly`` a restart status that took FAST_FAIL_MS or longer is returned at once (the desk may have acted).
export async function whileRestarting(call, { fastOnly = false } = {}) {
  const start = Date.now();
  let began = start;
  let r = await call();
  while (r && RESTART_STATUSES.has(r.status) && Date.now() - start + RESTART_RETRY_MS <= RESTART_BUDGET_MS
         && !(fastOnly && Date.now() - began >= FAST_FAIL_MS)) {
    await wait(RESTART_RETRY_MS);
    began = Date.now();
    r = await call();
  }
  return r;
}

function postTimeout(path) {
  return SLOW_POSTS.some((re) => re.test(path)) ? SLOW_POST_MS : POST_TIMEOUT_MS;
}

async function postJSON(path, body) {
  const send = (call) => (RETRY_POSTS.some((re) => re.test(path)) ? whileRestarting(call, { fastOnly: true }) : call());
  const r = await send(() => fetchWithTimeout(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body === undefined ? {} : body),
    cache: "no-store",
    credentials: "same-origin",
  }, postTimeout(path)));
  let data = null;
  try { data = await r.json(); } catch (_) { data = null; }
  return { status: r.status, data };
}

// POST /api/hello: the session cookie for this port (HttpOnly; the page never reads it).
export async function hello() {
  const r = await postJSON("/api/hello", helloBody);
  if (r.status === 200 && r.data && typeof r.data === "object") lastHello = r.data;
  return r;
}

// A JSON POST; a 401 (the session is gone, e.g. serve restarted) re-hellos once and retries once.
export async function post(path, body) {
  const first = await postJSON(path, body);
  if (first.status !== 401) return first;
  const again = await hello().catch(() => null);
  if (!again || again.status !== 200) return first;
  return postJSON(path, body);
}

// The event stream. onFrame(frame) gets every parsed frame; onState("open" | "down").
// When the browser gives up on the stream (CLOSED: a 401 after a restart, a 503), re-hello and
// reopen after 1 s, doubling to 30 s; a successful open resets the wait.
// v0.14.6: for the first FAST_WINDOW_MS of an outage the wait never grows past FAST_MAX_MS, so the stream is back about
// 2 s after a restarted box answers again (a deploy is about 15 s); after that it doubles to 30 s as before. With a
// watchdog, a stream still CONNECTING after CONNECT_TIMEOUT_MS (no open, no error: a socket stuck on a dead path) is
// closed and reopened like a silent one.
// v0.14.4: ``watchdogMs`` (0 = off) is the longest silence an open stream may keep: the server sends a ``keepalive``
// event every 15 s, so nothing for that long means a dead socket (a phone that slept or changed networks), and the
// stream is closed and reopened with the same backoff. ``poke()`` (the page came back to the front, the network came
// back) reopens at once when the stream is down or has been quiet for longer than ``staleMs``.
export const FAST_WINDOW_MS = 30000;
export const FAST_MAX_MS = 2000;
export const CONNECT_TIMEOUT_MS = 15000;

export function openStream(onFrame, { onState, watchdogMs = 0, staleMs = 20000 } = {}) {
  let source = null;
  let timer = null;
  let dog = null;
  let connecting = null;   // the connect timeout of the source not yet open (watchdog on only)
  let downAt = null;       // when this outage began (null while open)
  let closed = false;
  let delay = BACKOFF_MIN_MS;
  let state = null;
  let heard = Date.now();
  const report = (s) => {
    if (s === "open") downAt = null;
    else if (downAt === null) downAt = Date.now();
    if (s === state) return;
    state = s;
    if (onState) onState(s);
  };
  // the next backoff wait after `wait`: doubling, held at FAST_MAX_MS early in an outage
  const grow = (w) => {
    const cap = downAt !== null && Date.now() - downAt < FAST_WINDOW_MS ? FAST_MAX_MS : BACKOFF_MAX_MS;
    return Math.min(Math.max(w, BACKOFF_MIN_MS) * 2, cap);
  };
  const stopConnecting = () => {
    if (connecting !== null) clearTimeout(connecting);
    connecting = null;
  };

  function feed() {
    if (!watchdogMs) return;
    if (dog !== null) clearTimeout(dog);
    dog = setTimeout(() => {
      dog = null;
      if (!closed && state === "open" && source) restart();   // silent too long: the socket is dead
    }, watchdogMs);
  }

  function heardNow() {
    heard = Date.now();
    feed();
  }

  // One reopen at a time (review 0.14.4): every scheduled reopen carries a generation; a newer restart, an error
  // path or close() bumps it, so a reopen whose hello() was still in flight when it was superseded never opens a
  // second EventSource.
  let gen = 0;
  function reopenAfter(wait) {
    if (timer !== null) clearTimeout(timer);
    const g = ++gen;
    timer = setTimeout(async () => {
      timer = null;
      await hello().catch(() => null);
      if (!closed && g === gen) open();
    }, wait);
  }

  // Close this source and reopen after the backoff wait (a re-hello first: the session may be gone too).
  function restart(wait = delay) {
    if (closed) return;
    if (dog !== null) clearTimeout(dog);
    dog = null;
    stopConnecting();
    if (source) source.close();
    report("down");
    delay = grow(wait);
    reopenAfter(wait);
  }

  function open() {
    if (source) source.close();   // never two at once
    stopConnecting();
    const s = new EventSource("/api/events");
    source = s;
    if (watchdogMs) {
      connecting = setTimeout(() => {
        connecting = null;
        if (!closed && s === source && s.readyState !== EventSource.OPEN) restart();   // stuck connecting
      }, CONNECT_TIMEOUT_MS);
    }
    s.onopen = () => {
      if (s !== source) return;
      stopConnecting();
      delay = BACKOFF_MIN_MS;
      heardNow();
      report("open");
    };
    s.onmessage = (event) => {
      if (s !== source) return;
      heardNow();
      let frame;
      try { frame = JSON.parse(event.data); } catch (_) { return; }
      onFrame(frame);
    };
    if (typeof s.addEventListener === "function") s.addEventListener("keepalive", () => { if (s === source) heardNow(); });
    s.onerror = () => {
      if (closed || s !== source) return;
      report("down");
      if (s.readyState !== EventSource.CLOSED) {   // the browser retries by itself
        // review 0.14.6 I-2: that retry can hang too (a phone that changed networks): the same connect timeout
        if (watchdogMs && connecting === null) {
          connecting = setTimeout(() => {
            connecting = null;
            if (!closed && s === source && s.readyState !== EventSource.OPEN) restart();
          }, CONNECT_TIMEOUT_MS);
        }
        return;
      }
      if (dog !== null) clearTimeout(dog);
      dog = null;
      stopConnecting();
      s.close();
      const wait = delay;
      delay = grow(delay);
      reopenAfter(wait);
    };
  }

  open();
  return {
    close() {
      closed = true;
      gen += 1;
      if (timer !== null) clearTimeout(timer);
      if (dog !== null) clearTimeout(dog);
      stopConnecting();
      timer = null;
      dog = null;
      if (source) source.close();
    },
    // True when the stream was reopened (it was down, or quiet past staleMs). A reopen already waiting or in its
    // hello is superseded, never doubled.
    poke() {
      if (closed) return false;
      if (state === "open" && Date.now() - heard < staleMs) return false;
      delay = BACKOFF_MIN_MS;
      restart(0);
      return true;
    },
    get up() { return state === "open"; },
    get heard() { return heard; },   // 0.14.5: the live pill's clock
  };
}
