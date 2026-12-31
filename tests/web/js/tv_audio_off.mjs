// The server's hello says audio is off (voice.whisper_model: none): the TV drops mic audio frames, while
// recognised text still goes to /api/utterance. A dropped frame still ends the mic state.
// Usage: node tv_audio_off.mjs <path to tv.js>. Prints one JSON line.
import { drain, loadApp } from "./fakedom.mjs";

const { calls } = await loadApp(process.argv[2], {
  bodies: { "/api/hello": { device: "tv", kind: "tv", mode: "tv", audio: false } },
});
window.dragon.onMicState("listening");
await drain();
const listening = window.dragon.state.micActive;
const mark = calls.length;
window.dragon.onMicAudio("AAAA", 16000);
const afterAudio = window.dragon.state.micActive;
window.dragon.onMicText("help");
await drain();
const posts = calls.slice(mark).filter((c) => c.method === "POST").map((c) => c.path);
console.log(JSON.stringify({ posts, listening, afterAudio }));
process.exit(0);
