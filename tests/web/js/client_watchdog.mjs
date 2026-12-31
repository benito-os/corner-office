// client.js v0.14.4: requests time out (GET 12 s, POST 15 s, the slow routes longer); the event stream's watchdog
// reopens a stream that has been silent past watchdogMs (a keepalive event counts as heard); poke() reopens a down
// or stale stream at once and leaves a fresh one alone.
// Usage: node client_watchdog.mjs <path to client.js>. Prints one JSON line: {case name: true|false}.
import { pathToFileURL } from "node:url";
import { FakeEventSource, installFakeWeb, settle } from "./fakeweb.mjs";

const { clock } = installFakeWeb({});
FakeEventSource.prototype.addEventListener = function (name, fn) { (this.named ||= {})[name] = fn; };
const client = await import(pathToFileURL(process.argv[2]).href);
const out = {};

// A fetch that never answers on its own; an abort rejects it as a browser does.
const hanging = [];
globalThis.fetch = (path, opts = {}) => new Promise((resolve, reject) => {
  hanging.push({ path, opts, resolve });
  if (opts.signal) opts.signal.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
});

{
  let err = null;
  const p = client.fetchWithTimeout("/api/items").catch((e) => { err = e; });
  clock.advance(client.GET_TIMEOUT_MS - 1);
  await settle();
  const early = err === null;
  clock.advance(1);
  await p;
  out.get_times_out = early && err && err.name === "TimeoutError" && /timed out/.test(err.message)
    && hanging[0].opts.signal !== undefined;
}

{
  hanging.length = 0;
  const p = client.fetchWithTimeout("/api/status");
  hanging[0].resolve({ status: 200, ok: true });
  await p;
  out.answered_clears_its_timer = clock.pending().length === 0;
}

{
  hanging.length = 0;
  let answerErr = null;
  let stopErr = null;
  client.post("/api/items/X/answer", {}).catch((e) => { answerErr = e; });
  client.post("/api/items/X/lane/stop", {}).catch((e) => { stopErr = e; });
  clock.advance(client.POST_TIMEOUT_MS);
  await settle(); await settle();
  out.post_times_out_slow_routes_wait = answerErr && answerErr.name === "TimeoutError" && stopErr === null;
  clock.advance(500000);
  await settle(); await settle();
  out.slow_route_times_out_later = stopErr && stopErr.name === "TimeoutError";
}

// the stream: hello answers 200 at once from here on
globalThis.fetch = async () => ({ status: 200, ok: true, json: async () => ({}) });

{
  const quiet = client.openStream(() => {}, {});
  FakeEventSource.instances.at(-1).open();
  out.no_watchdog_no_timer = clock.pending().length === 0;
  quiet.close();
}

{
  const states = [];
  const frames = [];
  const s = client.openStream((f) => frames.push(f), { onState: (x) => states.push(x), watchdogMs: 40000 });
  const first = FakeEventSource.instances.at(-1);
  first.open();
  clock.advance(30000);
  first.named.keepalive({ data: "{}" });   // heard: the watchdog starts again
  clock.advance(5000);
  out.poke_leaves_fresh_stream = s.poke() === false && first.readyState === FakeEventSource.OPEN;
  clock.advance(34000);
  await settle();
  const kept = FakeEventSource.instances.at(-1) === first && first.readyState === FakeEventSource.OPEN;
  const before = FakeEventSource.instances.length;
  clock.advance(1000);   // 40 s since the keepalive: dead
  await settle();
  const closed = first.readyState === FakeEventSource.CLOSED && states.at(-1) === "down";
  clock.advance(1000);
  await settle(); await settle();
  const reopened = FakeEventSource.instances.length === before + 1;
  out.watchdog_reopens_silent_stream = kept && closed && reopened && frames.length === 0;
  const second = FakeEventSource.instances.at(-1);
  second.open();
  second.message({ type: "change", kind: "item", key: "A" });
  out.messages_still_flow = frames.length === 1 && states.at(-1) === "open";
  clock.advance(25000);   // quiet past staleMs (20 s), watchdog not yet due
  const n = FakeEventSource.instances.length;
  const poked = s.poke();
  clock.advance(0);   // the reopen runs on the next tick
  await settle(); await settle();
  out.poke_reopens_stale_stream = poked === true && second.readyState === FakeEventSource.CLOSED
    && FakeEventSource.instances.length === n + 1;
  s.close();
  out.close_clears_timers = clock.pending().length === 0;
}

{  // review 0.14.4: a second poke while the first reopen's hello is still out opens one stream, not two
  const pending = [];
  globalThis.fetch = () => new Promise((resolve) => pending.push(resolve));
  const s = client.openStream(() => {}, { watchdogMs: 40000 });
  FakeEventSource.instances.at(-1).open();
  clock.advance(25000);
  const n = FakeEventSource.instances.length;
  s.poke();
  clock.advance(0);   // the first reopen: its hello is in flight
  s.poke();
  clock.advance(0);   // the second: its hello too
  for (const r of pending) r({ status: 200, ok: true, json: async () => ({}) });
  await settle(); await settle(); await settle();
  const live = FakeEventSource.instances.slice(n).filter((e) => e.readyState !== FakeEventSource.CLOSED);
  out.poke_twice_opens_one = FakeEventSource.instances.length === n + 1 && live.length === 1 && pending.length === 2;
  s.close();
}

// -- v0.14.6: a restarting box (the proxy answers 502) is retried quietly; the stream comes back fast ----------------
{
  const seen = [];
  let answers = [502, 502, 200];
  globalThis.fetch = async (path, opts = {}) => {
    seen.push(path);
    const status = answers.length > 1 ? answers.shift() : answers[0];
    return { status, ok: status === 200, json: async () => ({ ok: status === 200 }) };
  };
  let res = null;
  client.post("/api/items/X/answer", { option_id: "yes" }).then((r) => { res = r; });
  await settle();
  const first = seen.length === 1 && res === null;
  clock.advance(client.RESTART_RETRY_MS);
  await settle(); await settle();
  const second = seen.length === 2 && res === null;
  clock.advance(client.RESTART_RETRY_MS);
  await settle(); await settle(); await settle();
  out.post_retries_while_restarting = first && second && seen.length === 3 && res && res.status === 200;

  seen.length = 0;
  answers = [502];
  res = null;
  client.post("/api/items/X/answer", {}).then((r) => { res = r; });
  for (let i = 0; i < 20 && res === null; i++) {
    await settle(); await settle();   // each 502 lands before the clock moves (a fast refusal)
    clock.advance(client.RESTART_RETRY_MS);
    await settle(); await settle(); await settle();
  }
out.post_restart_budget_ends = res && res.status === 502
    && seen.length === client.RESTART_BUDGET_MS / client.RESTART_RETRY_MS + 1;   // t = 0, 2, ... 30 s
  out.restart_retry_not_for_other_errors = await (async () => {
    seen.length = 0;
    answers = [500];
    const r = await client.post("/api/items/X/answer", {});
    return r.status === 500 && seen.length === 1;
  })();
}

{  // review 0.14.6 I-3: a POST that is not safe to send twice is sent once; a slow 502 (the desk may have acted) is not
   // retried even on a safe route
  const seen = [];
  globalThis.fetch = async (path) => { seen.push(path); return { status: 502, ok: false, json: async () => null }; };
  const r1 = await client.post("/api/sessions/S-1/reply", { text: "hi" });
  const r2 = await client.post("/api/items/X/lane/start", {});
  out.unsafe_post_sent_once = r1.status === 502 && r2.status === 502 && seen.length === 2;
  seen.length = 0;
  globalThis.fetch = async (path) => {
    seen.push(path);
    clock.advance(client.FAST_FAIL_MS + 10);   // the proxy took its time: the desk had the request
    return { status: 502, ok: false, json: async () => null };
  };
  const r3 = await client.post("/api/items/X/answer", {});
  out.slow_502_not_retried = r3.status === 502 && seen.length === 1;
}

{  // the stream: waits 1 s, then 2 s, held at 2 s for the first 30 s of an outage, then doubling again
  globalThis.fetch = async () => ({ status: 200, ok: true, json: async () => ({}) });
  const s = client.openStream(() => {}, {});
  FakeEventSource.instances.at(-1).open();
  const waits = [];
  for (let i = 0; i < 18; i++) {
    const es = FakeEventSource.instances.at(-1);
    es.error(true);
    await settle();
    const w = clock.pending()[0];
    waits.push(w);
    clock.advance(w);
    await settle(); await settle();
  }
  // 1 + 2 * 15 = 31 s of outage before the wait may grow again: 4 s next
  out.stream_fast_while_restarting = waits[0] === 1000 && waits.slice(1, 17).every((w) => w === 2000)
    && waits[17] === 4000;
  s.close();
}

{  // a stream stuck CONNECTING (no open, no error) is reopened after CONNECT_TIMEOUT_MS when the watchdog is on
  const s = client.openStream(() => {}, { watchdogMs: 40000 });
  const stuck = FakeEventSource.instances.at(-1);
  clock.advance(client.CONNECT_TIMEOUT_MS - 1);
  await settle();
  const early = stuck.readyState === FakeEventSource.CONNECTING;
  const n = FakeEventSource.instances.length;
  clock.advance(1);
  await settle();
  const closed = stuck.readyState === FakeEventSource.CLOSED;
  clock.advance(1000);
  await settle(); await settle();
  const fresh = FakeEventSource.instances.at(-1);
  fresh.open();
  out.connect_timeout_reopens = early && closed && FakeEventSource.instances.length === n + 1
    && fresh.readyState === FakeEventSource.OPEN;
  clock.advance(client.CONNECT_TIMEOUT_MS + 1);   // an open stream is never cut by the connect timeout
  await settle();
  out.connect_timeout_spares_open = fresh.readyState === FakeEventSource.OPEN;
  s.close();
  out.close_clears_connect_timer = clock.pending().length === 0;
}

{  // review 0.14.6 I-2: an open stream drops and the browser's own retry hangs in CONNECTING: reopened after the timeout
  const s = client.openStream(() => {}, { watchdogMs: 40000 });
  const es = FakeEventSource.instances.at(-1);
  es.open();
  clock.advance(1000);
  es.error(false);   // still CONNECTING: the browser retries by itself
  await settle();
  const n = FakeEventSource.instances.length;
  clock.advance(client.CONNECT_TIMEOUT_MS);
  await settle();
  const closed = es.readyState === FakeEventSource.CLOSED;
  clock.advance(1000);
  await settle(); await settle();
  out.browser_retry_connect_timeout = closed && FakeEventSource.instances.length === n + 1;
  s.close();
}

console.log(JSON.stringify(out));
process.exit(0);
