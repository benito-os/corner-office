// Review Focus 3 (page side): the stream goes CLOSED (a 401 after serve restarted) -> client.js hellos again
// with the token kept in memory (not in the URL any more) -> the stream is reopened; a POST answered 401
// re-hellos once and is retried once. Usage: node tv_rehello.mjs <path to tv.js>. Prints one JSON line.
import { fakeClock, loadApp } from "./fakedom.mjs";

const clock = fakeClock();
const { calls, stream, drain } = await loadApp(process.argv[2], {
  search: "?mode=tv&token=tok-7",
  responses: { "/api/control": [401, 200] },    // the launch star meets a restarted serve
});
const out = {};
out.launch = calls.filter((c) => c.method === "POST").map((c) => c.path);
out.searchAfter = location.search;

const first = stream();
first.error(true);                               // GET /api/events answered 401: the browser gives up
await drain();
out.offline = document.body.classList.contains("offline");
const mark = calls.length;
clock.advance(999);
await drain();
out.early = calls.length !== mark || stream() !== first;
clock.advance(1);
await drain();
const again = calls.slice(mark);
out.rehello = again.map((c) => ({ path: c.path, body: c.body }));
out.reopened = stream() !== first && stream().url === "/api/events";
stream().open();
await drain();
out.offlineAfter = document.body.classList.contains("offline");
out.connected = window.dragon.state.connected;
console.log(JSON.stringify(out));
process.exit(0);
