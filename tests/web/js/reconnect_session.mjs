// UX-9: a dropped stream ends the owner session on the server, so the client must forget it too: after a
// reconnect the next utterance is preceded by a star. Prints one JSON line.
// Ported from an earlier version: the socket close is the event stream
// giving up (CLOSED); client.js re-hellos and reopens it after 1 s.
import { fakeClock, loadApp } from "./fakedom.mjs";

const clock = fakeClock();
const { sent, stream, drain } = await loadApp(process.argv[2]);
const starsAfter = async (fn) => { await drain(); const n = sent.length; fn(); await drain(); return sent.slice(n).filter((m) => m.type === "control" && m.action === "star").length; };

const liveStars = await starsAfter(() => window.dragon.onMicText("hello"));   // launch star already went out
const first = stream();
first.error(true);                                                       // the stream is gone
await drain();
clock.advance(1500);                                                     // reconnect timer
await drain();
const reopened = stream() !== first;
stream().open();
const afterReconnectStars = await starsAfter(() => window.dragon.onMicText("hello again"));
console.log(JSON.stringify(reopened ? { liveStars, afterReconnectStars } : { reopened }));
process.exit(0);
