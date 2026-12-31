// Plan 5b Task 8: the phone card's tap-to-talk button (#talk-answer, Web Speech).
// On the phone only, with SpeechRecognition or webkitSpeechRecognition: the button shows "Talk". A tap makes a
// recognizer (lang = navigator.language || "en-US", interimResults false, maxAlternatives 1) and starts it ->
// "Listening…"; a second tap stops it. A result appends the first alternative's transcript to #answer-text
// (one space after existing text) and runs the box's input handling; onend / onerror -> "Talk". Nothing is
// sent: the owner presses Answer. No speech API, or the desk inside the TV page: the button stays hidden
// (Hearth G4: the desk itself shows it).
// Usage: node phone_speech.mjs <path to desk.js>. Prints one JSON line.
import { pathToFileURL } from "node:url";
import { FakeEventSource, deepText, fakeDocument, fakeEl, fire, installFakeWeb, settle } from "./fakeweb.mjs";

const SPEAK = "Talk";   // Hearth G3: was "Speak"
const LISTENING = "Listening…";

// A fake recognizer recording what the page does with it.
const made = [];
class FakeRecognition {
  constructor() {
    this.calls = [];
    this.lang = undefined;
    this.interimResults = undefined;
    this.maxAlternatives = undefined;
    made.push(this);
  }
  start() { this.calls.push("start"); }
  stop() { this.calls.push("stop"); }
  abort() { this.calls.push("abort"); }
  // what the browser does: a final result, then the end
  say(text) {
    const alt = { transcript: text, confidence: 0.9 };
    const result = Object.assign([alt], { isFinal: true });
    this.onresult?.({ resultIndex: 0, results: Object.assign([result], { length: 1 }) });
  }
  end() { this.onend?.({}); }
  fail() { this.onerror?.({ error: "no-speech" }); }
}

const lite = (id) => ({ id, title: id, kind: "task", state: "needs-owner", project: "p", source: "orchestrator",
  body: "", needs_you: true, options: [], updated: "2026-10-30T09:00:00Z", created: "2026-10-01T09:00:00Z", extra: {},
  card: { question: `Q ${id}`, why: "", options: [], details: "", face_details: false, rough: false, by: "parser",
          meta: { project: "P", kind: "task", source_label: "orchestrator", age: "", updated: "", created: "",
                  major: false, series: false } } });
const ITEMS = [lite("A-1"), lite("B-2")];

let run = 0;
async function page({ mode = "phone", api = "webkit", language = "fr-FR", items = ITEMS, embed = false } = {}) {
  run += 1;
  made.length = 0;
  installFakeWeb();
  const { els } = fakeDocument();
  els["talk-answer"] = fakeEl("button");
  els["talk-answer"].hidden = true;   // index.html: hidden by default
  els["talk-answer"].textContent = SPEAK;
  const main = fakeEl("main");
  globalThis.document.querySelector = (sel) => (sel === "main" ? main : fakeEl());
  globalThis.document.documentElement = { dataset: embed ? { mode, embed: "tv" } : { mode } };
  globalThis.localStorage = { getItem: () => null, setItem: () => {}, removeItem: () => {} };
  globalThis.scrollTo = () => {};
  const winListeners = {};
  globalThis.addEventListener = (name, fn) => { (winListeners[name] ||= []).push(fn); };
  globalThis.location = { hash: "", pathname: "/", search: `?mode=${mode}` };
  globalThis.history = { replaceState: () => {} };
  globalThis.isSecureContext = true;
  delete globalThis.SpeechRecognition;
  delete globalThis.webkitSpeechRecognition;
  if (api === "webkit") globalThis.webkitSpeechRecognition = FakeRecognition;
  if (api === "standard") globalThis.SpeechRecognition = FakeRecognition;
  Object.defineProperty(globalThis, "navigator", { value: { language }, configurable: true, writable: true });

  const fetches = [];
  const bodies = {
    "/api/status": () => ({ store: "/s", counts: {}, errors: [], ledger: [], hosts: {}, lanes: { remote: {} } }),
    "/api/projects": () => [],
    "/api/items": () => items,
    "/api/brief": () => ({ date: null, text: "" }),
    "/api/orchestrator": () => ({ enabled: false, state: "idle", last_tick: null }),
    "/api/hello": () => ({ device: "phone", kind: "phone", mode }),
  };
  globalThis.fetch = async (path, opts = {}) => {
    fetches.push({ path, method: opts.method || "GET" });
    const body = bodies[path] ? bodies[path]() : { error: "not found" };
    const status = bodies[path] ? 200 : 404;
    return { status, ok: status === 200, json: async () => body };
  };

  await import(`${pathToFileURL(process.argv[2]).href}?speech=${run}`);
  for (let i = 0; i < 8; i++) await settle();
  const es = embed ? null : FakeEventSource.instances[FakeEventSource.instances.length - 1];
  if (es) es.open();
  for (let i = 0; i < 4; i++) await settle();

  const btn = els["talk-answer"];
  const view = () => ({ hidden: Boolean(btn.hidden), label: String(btn.textContent) });
  const answerPosts = () => fetches.filter((f) => f.method === "POST" && /\/answer$/.test(f.path)).length;
  const tap = () => fire(btn, "click");
  const open = async (id) => {   // open that item's card through the #item hash
    globalThis.location.hash = `#item=${id}`;
    for (const fn of winListeners.hashchange || []) fn({});
    for (let i = 0; i < 4; i++) await settle();
  };
  return { els, btn, view, tap, answerPosts, open };
}

const out = {};

{
  const p = await page({ api: null });
  p.tap();
  out.speech_hidden_without_api = p.view().hidden && made.length === 0;
}
{
  // Hearth G4 (T4 conversion): the desk card has Talk too (the `T` key's path); hidden without a speech API and
  // on the desk inside the TV page (nothing to press there). Was speech_hidden_on_desk (hidden on every desk).
  const p = await page({ mode: "desk", api: null });
  const q = await page({ mode: "desk", api: "standard" });
  const shownOnDesk = !q.view().hidden && q.view().label === SPEAK;
  const e = await page({ mode: "desk", api: "standard", embed: true });
  out.speech_on_desk_not_embedded = p.view().hidden && shownOnDesk && e.view().hidden && made.length === 0;
}
{
  const p = await page();
  await p.open("A-1");   // a result fills the box of the open card
  const before = p.view();
  document.getElementById("answer-text").value = "ok";
  p.tap();
  const rec = made[0];
  const listening = p.view().label;
  rec.say("ship it");
  const filled = document.getElementById("answer-text").value;
  rec.end();
  // the standard constructor is used when present; with no language "en-US"
  const s = await page({ api: "standard", language: "" });
  await s.open("A-1");
  s.tap();
  const srec = made[0];
  srec.say("yes");
  out.speech_fills_answer_box = !before.hidden && before.label === SPEAK && made.length === 1
    && rec.lang === "fr-FR" && rec.interimResults === false && rec.maxAlternatives === 1
    && JSON.stringify(rec.calls) === JSON.stringify(["start"]) && listening === LISTENING
    && filled === "ok ship it" && p.view().label === SPEAK && p.answerPosts() === 0
    && srec instanceof FakeRecognition && srec.lang === "en-US" && document.getElementById("answer-text").value === "yes";
}
{
  const p = await page();
  p.tap();
  const rec = made[0];
  p.tap();
  const stopped = JSON.stringify(rec.calls) === JSON.stringify(["start", "stop"]) && made.length === 1;
  rec.end();
  const reset = p.view().label === SPEAK;
  p.tap();   // after the end a tap listens again, with a new recognizer
  out.speech_second_tap_stops = stopped && reset && made.length === 2 && made[1].calls[0] === "start"
    && p.view().label === LISTENING;
}
{
  const p = await page();
  p.tap();
  made[0].fail();
  const reset = p.view().label === SPEAK;
  p.tap();
  out.speech_error_resets_label = reset && made.length === 2 && document.getElementById("answer-text").value === "";
}
{
  // item 16: a result that arrives after the card changed is dropped (and stops the recognizer)
  const p = await page();
  await p.open("A-1");
  p.tap();
  const rec = made[0];
  await p.open("B-2");
  rec.say("for card A");
  const box = document.getElementById("answer-text").value;
  await p.open("A-1");
  out.speech_late_result_dropped_after_card_change = box === "" && rec.calls.includes("stop")
    && document.getElementById("answer-text").value === "";
}
{
  const p = await page();
  await p.open("A-1");
  document.getElementById("answer-text").value = "ok";
  p.tap();
  made[0].say("ship it");
  out.speech_result_same_card_fills = document.getElementById("answer-text").value === "ok ship it"
    && !made[0].calls.includes("stop");
}

// -- Hearth G3 (T3 fix round 2): the list dock's Talk ---------------------------------------------------------
{
  // It opens the top needs-you card (the needs band's first row: newest first) and listens in its answer box,
  // on the card Talk's path; the words land in that box and nothing is sent.
  const items = [lite("A-1"), { ...lite("B-2"), updated: "2026-10-30T10:00:00Z" },
                 { ...lite("C-3"), state: "open", needs_you: false, updated: "2026-10-30T11:00:00Z" }];
  const p = await page({ items });
  const lt = p.els["list-talk"];
  const note = p.els["list-talk-note"];
  const before = { hidden: Boolean(lt.hidden), disabled: Boolean(lt.disabled), noteHidden: Boolean(note.hidden) };
  fire(lt, "click");
  for (let i = 0; i < 4; i++) await settle();
  const rec = made[0];
  const opened = deepText(p.els["panel-title"]);
  const listening = p.view().label;
  rec.say("approve it");
  out.list_talk_opens_top_card_and_listens = !before.hidden && !before.disabled && before.noteHidden
    && opened === "Q B-2" && made.length === 1 && JSON.stringify(rec.calls) === JSON.stringify(["start"])
    && listening === LISTENING && document.getElementById("answer-text").value === "approve it"
    && p.answerPosts() === 0;
}
{
  // Nothing needs the owner: Talk stays in its place, disabled, with the reason in words beside it; a tap does
  // nothing. Without a speech API the list Talk is hidden, as the card's is.
  const p = await page({ items: [{ ...lite("C-3"), state: "open", needs_you: false }] });
  const lt = p.els["list-talk"];
  const note = p.els["list-talk-note"];
  fire(lt, "click");
  for (let i = 0; i < 4; i++) await settle();
  const q = await page({ api: null });
  out.list_talk_disabled_with_reason = !lt.hidden && Boolean(lt.disabled) && !note.hidden
    && deepText(note) === "Nothing needs you" && made.length === 0
    && Boolean(q.els["list-talk"].hidden) && Boolean(q.els["list-talk-note"].hidden);
}

console.log(JSON.stringify(out));
process.exit(0);
