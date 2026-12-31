// client.js: hello before the stream; post() on 401 re-hellos once and retries once; a CLOSED
// stream re-hellos and reopens after 1 s, then 2 s; an open resets the backoff.
// Usage: node client_reconnect.mjs <path to client.js>. Prints one JSON line.
import { pathToFileURL } from "node:url";
import { FakeEventSource, installFakeWeb, log, settle } from "./fakeweb.mjs";

const { calls, clock } = installFakeWeb({ "/api/items/X/answer": [401, 200] });
const client = await import(pathToFileURL(process.argv[2]).href);

client.setHello({ token: "tok-1", device: "tv", mode: "tv" });
const hello = await client.hello();
const frames = [];
const states = [];
const handle = client.openStream((f) => frames.push(f), { onState: (s) => states.push(s) });
const helloFirst = log.indexOf("fetch POST /api/hello") < log.indexOf("es /api/events");
const helloBody = calls[0].body;

const es1 = FakeEventSource.instances[0];
es1.open();
es1.message({ type: "change", kind: "item", key: "A", state: "done" });

// post(): 401 -> one hello -> one retry
const before = calls.length;
const res = await client.post("/api/items/X/answer", { option_id: "yes" });
const postCalls = calls.slice(before).map((c) => c.path);

// The stream drops for good: re-hello and reopen after 1 s, then 2 s.
const mark = calls.length;
es1.error(true);
await settle();
const reopen = [];
for (const step of [1, 2]) {
  const count = FakeEventSource.instances.length;
  clock.advance(step * 1000 - 1);
  await settle();
  const early = FakeEventSource.instances.length !== count;
  clock.advance(1);
  await settle(); await settle();
  const es = FakeEventSource.instances[FakeEventSource.instances.length - 1];
  reopen.push({ after: step * 1000, early, reopened: FakeEventSource.instances.length === count + 1 });
  if (step === 1) es.error(true);
  await settle();
}
const rehellos = calls.slice(mark).filter((c) => c.path === "/api/hello").length;

// An open resets the backoff to 1 s.
const last = FakeEventSource.instances[FakeEventSource.instances.length - 1];
last.open();
last.error(true);
await settle();
const resetDelay = clock.pending()[0];

// A transient error (the browser retries by itself) only reports down.
const count = FakeEventSource.instances.length;
clock.advance(1000); await settle(); await settle();
const cur = FakeEventSource.instances[FakeEventSource.instances.length - 1];
cur.open();
cur.error(false);
await settle();
const transientNoReopen = FakeEventSource.instances.length === count + 1 && clock.pending().length === 0;

handle.close();
console.log(JSON.stringify({
  helloStatus: hello.status, helloFirst, helloBody, frames, res, postCalls, reopen, rehellos,
  resetDelay, transientNoReopen, states, tokenInStorage: typeof localStorage !== "undefined",
}));
process.exit(0);
