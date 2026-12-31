// Plan 5a Task 6: the card-only confirm panel. A 409 `confirm` answer shows "This is exactly what will
// happen:" + the payload (a text node) with Confirm / Back in the answer form; Back sends nothing, Confirm
// resends the same option / text / updated with confirm = SHA-256 hex of the 409's confirm_text (v0.10.1: the
// card question, why and payload), or of the payload when an older box sends no confirm_text; the panel
// shows that same text (v0.13.1 H7: shown text = hashed text). A 409 `card-only` shows the payload with "answer on the desk".
// Usage: node desk_confirm.mjs <path to desk.js> <desk|phone> <subtle|local> [new|old]. Prints one JSON line.
import { pathToFileURL } from "node:url";
import { createHash } from "node:crypto";
import { FakeEventSource, deepText, fakeDocument, fire, installFakeWeb, settle, walk } from "./fakeweb.mjs";

const [, , DESK_JS, MODE = "desk", DIGEST = "subtle", BOX = "new"] = process.argv;
const { clock } = installFakeWeb();
const { els, listeners } = fakeDocument();
globalThis.document.documentElement = { dataset: MODE === "phone" ? { mode: "phone" } : {} };
globalThis.localStorage = { getItem: () => null, setItem: () => {}, removeItem: () => {} };
if (DIGEST === "local") {   // a plain-http page: no crypto.subtle (not a secure context)
  Object.defineProperty(globalThis, "crypto", { value: {}, configurable: true, writable: true });
}

const PAYLOAD = "Yes: refund $40 to order 1182 — ünïcode <b>not html</b>";
const CONFIRM_TEXT = `Refund?\n\n${PAYLOAD}`;
const CARD_ONLY_PAYLOAD = "Yes: pay the invoice";
const withText = (body, text) => (BOX === "old" ? body : { ...body, confirm_text: text });
const OPTIONS = [{ id: "yes", label: "Yes", recommended: true }, { id: "no", label: "No", recommended: false }];
const meta = { project: "", kind: "approval", source_label: "decision queue", age: "", updated: "u1", created: "u1",
  major: false, series: false };
let state = "needs-owner";
const money = (id) => ({
  id, title: `${id} refund`, kind: "approval", klass: "money", state: id === "M-1" ? state : "needs-owner",
  project: "", source: "decision-queue",
  body: "", needs_you: true, options: OPTIONS, updated: "u1", created: "u1", extra: {},
  card: { question: "Refund?", why: "", options: OPTIONS, details: "", face_details: false, rough: false,
          by: "parser", meta } });
// Hearth S1: cards that carry card_only. CO-1 probes then confirms; CO-2's payload changes under the sheet;
// CO-STALE's probe meets 409 stale; ORD-1 is an ordinary card (card_only false).
const flagged = (id, flag) => {
  const it = money(id);
  it.state = "needs-owner";
  it.card = { ...it.card, card_only: flag };
  return it;
};
const CO_PAYLOAD = "Yes: pay $40 for the paint";
const CO_TEXT = `Pay?\n\n${CO_PAYLOAD}`;
const CO2_NEW = "Yes: pay $40 for the paint from Dec 1";
const CO2_NEW_TEXT = `Pay?\n\n${CO2_NEW}`;
let co2Confirms = 0;
const gates = {};
const release = (id) => { for (const fn of gates[id] || []) fn(); gates[id] = []; };
const posts = [];
let itemGets = 0;   // GET /api/items: a load()
const bodies = {
  "/api/status": () => ({ store: "/s", counts: {}, errors: [], ledger: state === "done"
    ? ["2026-10-31 12:00 M-1 · by: owner · desk: yes · confirm: abc"] : [] }),
  "/api/projects": () => [],
  "/api/items": () => [money("M-1"), money("TV-ONLY"), flagged("CO-1", true), flagged("CO-2", true),
    flagged("CO-STALE", true), flagged("ORD-1", false), flagged("HOLD-A", true), flagged("HOLD-S", true),
    flagged("PICK-1", true), { ...flagged("NOUPD", true), updated: null },
    // final review: KEY-1 / KEY-2 the keyboard on Confirm; DIG-1 a digest that fails; PICK-2 a moved pick's 200
    flagged("KEY-1", true), flagged("KEY-2", true), flagged("KEY-3", true), flagged("KEY-4", true),
    flagged("DIG-1", true), flagged("PICK-2", true)],
  "/api/brief": () => ({ date: null, text: "" }),
  "/api/orchestrator": () => ({ enabled: false, state: "off" }),
  "/api/hello": () => ({ device: MODE, kind: MODE, mode: MODE }),
};
globalThis.fetch = async (path, opts = {}) => {
  if (opts.method === "POST" && /^\/api\/items\/[^/]+\/answer$/.test(path)) {
    const body = JSON.parse(opts.body);
    posts.push({ path, body });
    const conf = (payload, text) => ({ status: 409, ok: false,
      json: async () => withText({ error: "confirm", payload }, text) });
    const ok = (id) => {
      const { card, ...plain } = flagged(id, false);
      return { status: 200, ok: true, json: async () => ({ ...plain, state: "done" }) };
    };
    // Fix round 1: replies the harness releases later (gates[id]: a list of release functions)
    const held = (id, reply) => new Promise((resolve) => (gates[id] ||= []).push(() => resolve(reply)));
    if (/KEY-1|KEY-2|KEY-3|KEY-4|DIG-1/.test(path)) {
      const id = path.match(/KEY-1|KEY-2|KEY-3|KEY-4|DIG-1/)[0];
      return body.confirm ? ok(id) : conf(CO_PAYLOAD, CO_TEXT);
    }
    if (path.includes("PICK-2")) {   // "yes" commits (200) after the owner picked "no"; "no" probes as usual
      return body.option_id === "yes" && !body.confirm ? held("PICK-2", ok("PICK-2")) : conf(CO_PAYLOAD, CO_TEXT);
    }
    if (path.includes("HOLD-A")) return held("HOLD-A", conf(CO_PAYLOAD, CO_TEXT));
    if (path.includes("HOLD-S")) return held("HOLD-S", { status: 409, ok: false, json: async () => ({ error: "stale" }) });
    if (path.includes("PICK-1")) {
      if (body.confirm) return ok("PICK-1");
      const reply = conf(`${body.option_id}: the pick`, `Pay?\n\n${body.option_id}: the pick`);
      return body.option_id === "yes" ? held("PICK-1", reply) : reply;
    }
    if (path.includes("NOUPD")) return conf(CO_PAYLOAD, CO_TEXT);
    if (path.includes("CO-STALE")) return { status: 409, ok: false, json: async () => ({ error: "stale" }) };
    if (path.includes("ORD-1")) return ok("ORD-1");
    if (path.includes("CO-1")) return body.confirm ? ok("CO-1") : conf(CO_PAYLOAD, CO_TEXT);
    if (path.includes("CO-2")) {
      if (!body.confirm) return conf(CO_PAYLOAD, CO_TEXT);
      co2Confirms += 1;
      return co2Confirms === 1 ? conf(CO2_NEW, CO2_NEW_TEXT) : ok("CO-2");
    }
    if (path.includes("TV-ONLY")) {
      return { status: 409, ok: false, json: async () => withText({ error: "card-only", payload: CARD_ONLY_PAYLOAD },
                                                                   `Pay?\n\n${CARD_ONLY_PAYLOAD}`) };
    }
    if (!body.confirm) {
      return { status: 409, ok: false, json: async () => withText({ error: "confirm", payload: PAYLOAD }, CONFIRM_TEXT) };
    }
    state = "done";
    const { card, ...plain } = money("M-1");
    return { status: 200, ok: true, json: async () => plain };
  }
  if (path === "/api/items") itemGets += 1;
  const lane = /^\/api\/items\/[^/]+\/lane$/.test(path);
  const body = lane ? { lane: null, offline: false, transcript: [], budget: null }
    : bodies[path] ? bodies[path]() : { error: "not found" };
  const status = lane || bodies[path] ? 200 : 404;
  return { status, ok: status === 200, json: async () => body };
};

await import(pathToFileURL(DESK_JS).href);
for (let i = 0; i < 6; i++) await settle();
FakeEventSource.instances[0].open();
for (let i = 0; i < 3; i++) await settle();

const hasClass = (n, c) => String(n.className || "").split(/\s+/).includes(c);
const opts = () => walk(els.options).filter((n) => hasClass(n, "opt"));
const byId = (id) => walk(els["answer-form"]).find((n) => n.attrs && n.attrs.id === id) || null;
async function open(id) {
  const row = { dataset: { id } };
  for (const fn of listeners.click || []) fn({ target: { closest: (sel) => (sel === ".row" ? row : null) } });
  for (let i = 0; i < 3; i++) await settle();
}
async function flush() {
  for (let i = 0; i < 15; i++) await settle();
}
// crypto.subtle.digest resolves off the event loop: wait (bounded) for the resend to land.
async function until(cond) {
  for (let i = 0; i < 5000 && !cond(); i++) await settle();
  await flush();
}
const panelState = () => {
  const box = byId("confirm-panel");
  const payload = byId("confirm-payload");
  return {
    shown: Boolean(box) && !box.hidden,
    heading: deepText(byId("confirm-h")),
    payload: deepText(payload),
    payloadIsText: Boolean(payload) && (payload.children || []).length === 1
      && !(payload.children[0] instanceof globalThis.Node),
    ok: deepText(byId("confirm-ok")), back: deepText(byId("confirm-back")),
    result: deepText(els["panel-result"]),
  };
};

const out = {};
await open("M-1");
fire(opts()[0], "click");
els["answer-text"].value = "a note";
fire(els["answer-form"], "submit");
await flush();
out.first = { ...panelState(), posts: posts.length, answerDisabled: Boolean(els["answer-btn"].disabled) };

fire(byId("confirm-back"), "click");
await flush();
out.back = { ...panelState(), posts: posts.length, answerDisabled: Boolean(els["answer-btn"].disabled) };

fire(els["answer-form"], "submit");
await flush();
out.again = { shown: panelState().shown, posts: posts.length };
clock.advance(500);   // Hearth: past the 400 ms guard
fire(byId("confirm-ok"), "click");
await until(() => posts.length >= 3);
out.confirmed = { ...panelState(), posts: posts.map((p) => p.body) };

state = "needs-owner";
await open("TV-ONLY");
fire(opts()[0], "click");
fire(els["answer-form"], "submit");
await flush();
out.cardOnly = { shown: panelState().shown, result: deepText(els["panel-result"]),
                 cls: els["panel-result"].className };
out.payload = PAYLOAD;
out.confirmText = BOX === "old" ? null : CONFIRM_TEXT;

// -- Hearth S1: the option tap on a card_only card probes; the sheet; the 400 ms guard; the changed card ----
const hex = (t) => createHash("sha256").update(t, "utf8").digest("hex");
const hashed = (payload, text) => (BOX === "old" ? payload : text);
const postsTo = (id) => posts.filter((p) => p.path === `/api/items/${id}/answer`).map((p) => p.body);
const shownNow = () => panelState().shown;
const digestLine = () => deepText(byId("confirm-digest"));
const banner = () => {
  const b = byId("confirm-changed");
  return b && !b.hidden ? deepText(b) : null;
};
const oldLine = () => {
  const o = byId("confirm-old");
  return o && !o.hidden ? deepText(o) : null;
};
const cases = {};

// CO-1: one probe, the sheet with the body's payload and the digest of confirm_text; the guard; Confirm.
state = "needs-owner";
await open("CO-1");
els["answer-text"].value = "";
fire(opts()[0], "click");
await until(() => digestLine() !== "");
const probe = postsTo("CO-1");
const want1 = hex(hashed(CO_PAYLOAD, CO_TEXT));
cases.tap_on_card_only_probes_once = probe.length === 1
  && JSON.stringify(probe[0]) === JSON.stringify({ option_id: "yes", text: "", updated: "u1" })
  && shownNow() && panelState().payload === hashed(CO_PAYLOAD, CO_TEXT) && panelState().payloadIsText
  && digestLine() === `Digest ${want1.slice(0, 12)}` && panelState().ok === "Confirm: Yes"
  && banner() === null && oldLine() === null;
clock.advance(100);
fire(byId("confirm-ok"), "click");
await flush();
const early = postsTo("CO-1").length;
clock.advance(350);   // 450 ms after the sheet appeared
fire(byId("confirm-ok"), "click");
await until(() => postsTo("CO-1").length >= 2);
const sent1 = postsTo("CO-1");
cases.confirm_guard_400ms = early === 1 && sent1.length === 2
  && JSON.stringify(sent1[1]) === JSON.stringify({ option_id: "yes", text: "", updated: "u1", confirm: want1 })
  && !shownNow();

// CO-2: Confirm meets 409 confirm with a new payload: the sheet stays, banner, old struck, new shown, re-armed.
await open("CO-2");
fire(opts()[0], "click");
await until(() => digestLine() !== "");
clock.advance(500);
fire(byId("confirm-ok"), "click");
await until(() => postsTo("CO-2").length >= 2 && digestLine().endsWith(hex(hashed(CO2_NEW, CO2_NEW_TEXT)).slice(0, 12)));
const want2 = hex(hashed(CO2_NEW, CO2_NEW_TEXT));
const afterChange = { shown: shownNow(), banner: banner(), old: oldLine(), payload: panelState().payload,
                      digest: digestLine(), posts: postsTo("CO-2").length };
fire(byId("confirm-ok"), "click");   // at once: the guard is armed again
await flush();
const rearmed = postsTo("CO-2").length === 2;
clock.advance(450);
fire(byId("confirm-ok"), "click");
await until(() => postsTo("CO-2").length >= 3);
const sent2 = postsTo("CO-2");
cases.changed_payload_keeps_sheet = afterChange.shown && afterChange.posts === 2
  && afterChange.banner === "This card changed. Read the new text before you confirm."
  && afterChange.old === hashed(CO_PAYLOAD, CO_TEXT) && afterChange.payload === hashed(CO2_NEW, CO2_NEW_TEXT)
  && afterChange.digest === `Digest ${want2.slice(0, 12)}` && rearmed && sent2.length === 3
  && sent2[2].confirm === want2 && !shownNow();

// CO-STALE: the probe answers 409 stale: no sheet, the stale path ran, no second POST.
await open("CO-STALE");
fire(opts()[0], "click");
await flush();
await flush();
cases.probe_carries_updated_and_stale_redraws = postsTo("CO-STALE").length === 1
  && postsTo("CO-STALE")[0].updated === "u1" && !("confirm" in postsTo("CO-STALE")[0]) && !shownNow()
  && deepText(els["panel-result"]) === "This item changed; check it and answer again.";

// ORD-1: card_only false: an option tap never posts; Answer does.
await open("ORD-1");
fire(opts()[0], "click");
fire(opts()[1], "click");
await flush();
const noPost = postsTo("ORD-1").length === 0 && !shownNow();
fire(els["answer-form"], "submit");
await flush();
cases.tap_on_ordinary_never_posts = noPost && postsTo("ORD-1").length === 1 && !("confirm" in postsTo("ORD-1")[0]);

// M-1 has no card_only field (an older box): the option tap does not post (today's 4-step path).
state = "needs-owner";
await open("M-1");
const before = postsTo("M-1").length;
fire(opts()[0], "click");
await flush();
cases.no_card_only_field_keeps_old_path = postsTo("M-1").length === before && !shownNow()
  && !els["answer-btn"].disabled;

// Swipe down on the sheet (> 60 px) = Back; a short drag or an upward one does nothing; never a POST.
await open("CO-1");
const n0 = posts.length;
fire(opts()[0], "click");
await until(() => digestLine() !== "");
const sheet = byId("confirm-panel");
fire(sheet, "touchstart", { changedTouches: [{ clientY: 300 }], touches: [{ clientY: 300 }] });
fire(sheet, "touchend", { changedTouches: [{ clientY: 340 }] });
const shortKept = shownNow();
fire(sheet, "touchstart", { changedTouches: [{ clientY: 300 }], touches: [{ clientY: 300 }] });
fire(sheet, "touchend", { changedTouches: [{ clientY: 380 }] });
await flush();
cases.sheet_swipe_down_backs = shortKept && !shownNow() && posts.length === n0 + 1;

// -- fix round 1: a reply belongs to its card and its pick ----------------------------------------------
const errors = [];
process.on("unhandledRejection", (e) => errors.push(String(e)));

// HOLD-A's probe reply (409 confirm) lands after the owner opened ORD-1: no sheet, nothing posted to ORD-1,
// and Confirm (were it shown) could not post A's payload to ORD-1.
await open("HOLD-A");
fire(opts()[0], "click");
await flush();
await open("ORD-1");
release("HOLD-A");
await flush();
await flush();
const ordPosts = postsTo("ORD-1").length;
fire(byId("confirm-ok"), "click");
clock.advance(500);
fire(byId("confirm-ok"), "click");
await flush();
cases.late_confirm_after_moving_is_dropped = !shownNow() && postsTo("HOLD-A").length === 1
  && postsTo("ORD-1").length === ordPosts && ordPosts === 1;   // ORD-1 keeps only its own earlier Answer

// HOLD-S's probe reply (409 stale) lands after the card was closed (back to the list): nothing throws, no sheet,
// the panel stays closed and no "Not saved" line is written.
await open("HOLD-S");
fire(opts()[0], "click");
await flush();
fire(els["card-back"], "click");
fire(els["panel-close"], "click");
await flush();
const resultBefore = deepText(els["panel-result"]);
release("HOLD-S");
await flush();
await flush();
cases.late_reply_after_close_is_dropped = !shownNow() && errors.length === 0 && postsTo("HOLD-S").length === 1
  && !deepText(els["panel-result"]).startsWith("Not saved") && deepText(els["panel-result"]) === resultBefore;

// PICK-1: tap "yes" (its probe held), then "no": the yes reply is dropped and "no" is probed; the sheet is for "no".
await open("PICK-1");
fire(opts()[0], "click");
await flush();
fire(opts()[1], "click");
await flush();
const midPosts = postsTo("PICK-1").length;
release("PICK-1");
await until(() => postsTo("PICK-1").length >= 2 && digestLine() !== "");
const pk = postsTo("PICK-1");
cases.probe_follows_latest_pick = midPosts === 1 && pk.length === 2 && pk[0].option_id === "yes"
  && pk[1].option_id === "no" && shownNow() && panelState().payload === hashed("no: the pick", "Pay?\n\nno: the pick")
  && panelState().ok === "Confirm: No";

// NOUPD: a card_only card without a string `updated`: the tap does not probe (the 4-step path).
await open("NOUPD");
fire(opts()[0], "click");
await flush();
cases.no_updated_keeps_old_path = postsTo("NOUPD").length === 0 && !shownNow() && !els["answer-btn"].disabled;
// -- final review ------------------------------------------------------------------------------------------
// A key as a browser delivers it: the target's listeners, then the document's (bubble phase). Enter clicks on an unprevented keydown, Space on an unprevented keyup; that
// click is a keyboard one (detail 0).
function press(node, type, key, extra = {}) {
  let prevented = false;
  const ev = { type, key, repeat: false, target: node, ...extra,
    preventDefault() { prevented = true; }, stopPropagation() {} };
  const doc = listeners[type] || [];
  const mine = (node && node.listeners && node.listeners[type]) || [];
  for (const fn of [...mine, ...doc]) fn(ev);
  const clicks = (type === "keydown" && key === "Enter") || (type === "keyup" && key === " ");
  if (clicks && !prevented) fire(node, "click", { detail: 0 });
  return !prevented;
}

// I1: KEY-1, an autorepeat Enter 450 ms after the sheet does not post; a fresh press after 400 ms posts once.
await open("KEY-1");
fire(opts()[0], "click");
await until(() => digestLine() !== "");
clock.advance(450);
const repeatPassed = press(byId("confirm-ok"), "keydown", "Enter", { repeat: true });
await flush();
const afterRepeat = postsTo("KEY-1").length;
press(byId("confirm-ok"), "keyup", "Enter");
press(byId("confirm-ok"), "keydown", "Enter");
await until(() => postsTo("KEY-1").length >= 2);
press(byId("confirm-ok"), "keyup", "Enter");
const k1 = postsTo("KEY-1");
cases.held_enter_repeat_never_confirms = !repeatPassed && afterRepeat === 1 && shownNow() === false
  && k1.length === 2 && typeof k1[1].confirm === "string";
await flush();
cases.fresh_enter_after_guard_posts_once = k1.length === 2 && postsTo("KEY-1").length === 2;

// I1: KEY-2, an Enter that went down before the sheet appeared never confirms, even without the repeat flag.
await open("KEY-2");
const someButton = { tagName: "BUTTON", listeners: {} };
press(someButton, "keydown", "Enter");   // held from here on
clock.advance(20);
fire(opts()[0], "click");
await until(() => digestLine() !== "");
clock.advance(450);
const heldPassed = press(byId("confirm-ok"), "keydown", "Enter");   // a platform that sends no repeat flag
await flush();
const k2held = postsTo("KEY-2").length;
press(byId("confirm-ok"), "keyup", "Enter");
const spaceHeld = press(byId("confirm-ok"), "keydown", " ");
clock.advance(5);
press(byId("confirm-ok"), "keyup", " ");   // a fresh Space: its click (on keyup) confirms
await until(() => postsTo("KEY-2").length >= 2);
cases.enter_held_from_before_sheet_never_confirms = !heldPassed && k2held === 1 && spaceHeld
  && postsTo("KEY-2").length === 2 && !shownNow();

// item 6: DIG-1, the digest rejects at Confirm: no POST, Confirm usable again, the error line, nothing unhandled.
await open("DIG-1");
fire(opts()[0], "click");
await until(() => digestLine() !== "");
clock.advance(450);
const RealTE = globalThis.TextEncoder;
globalThis.TextEncoder = class { encode() { throw new Error("no digest here"); } };
fire(byId("confirm-ok"), "click");
await flush();
globalThis.TextEncoder = RealTE;
const digFail = { posts: postsTo("DIG-1").length, shown: shownNow(), okDisabled: Boolean(byId("confirm-ok").disabled),
                  result: deepText(els["panel-result"]), cls: els["panel-result"].className };
fire(byId("confirm-ok"), "click");
await until(() => postsTo("DIG-1").length >= 2);
cases.digest_failure_reenables_confirm = digFail.posts === 1 && digFail.shown && !digFail.okDisabled
  && digFail.result === "Not saved: no digest here" && digFail.cls === "result error"
  && postsTo("DIG-1").length === 2 && errors.length === 0;

// M3: PICK-2, the "yes" probe commits (200) after the owner picked "no": the lists still reload.
await open("PICK-2");
fire(opts()[0], "click");
await flush();
fire(opts()[1], "click");
await flush();
const getsBefore = itemGets;
release("PICK-2");
await until(() => itemGets > getsBefore);
cases.moved_pick_commit_reloads = postsTo("PICK-2")[0].option_id === "yes" && itemGets > getsBefore;

// Hearth follow-up: a refused held key on sheet 1 must not drop the (detail 0) click on sheet 2.
await open("KEY-3");
press({ tagName: "BUTTON", listeners: {} }, "keydown", "Enter");   // held from before sheet 1
clock.advance(20);
fire(opts()[0], "click");
await until(() => digestLine() !== "");
clock.advance(450);
press(byId("confirm-ok"), "keydown", "Enter");   // refused: sets keyBlocked
await flush();
const k3refused = postsTo("KEY-3").length === 1;
fire(byId("confirm-back"), "click");
await flush();
await open("KEY-4");
fire(opts()[0], "click");
await until(() => digestLine() !== "");
clock.advance(500);
fire(byId("confirm-ok"), "click", { detail: 0 });   // an assistive-tech click on the new sheet
await until(() => postsTo("KEY-4").length >= 2);
const k4 = postsTo("KEY-4");
cases.key_blocked_reset_on_new_sheet = k3refused && k4.length === 2 && typeof k4[1].confirm === "string"
  && !shownNow();

// Hearth follow-up: the note hint shows on a card_only card only; the note field stays enabled in both.
await open("CO-1");
const hintCo = els["note-hint"];
const hintOn = Boolean(hintCo) && !hintCo.hidden && deepText(hintCo).length > 10 && !els["answer-text"].disabled;
await open("ORD-1");
cases.note_hint_card_only_only = hintOn && els["note-hint"].hidden === true && !els["answer-text"].disabled;

cases.no_unhandled_errors = errors.length === 0;

out.cases = cases;
console.log(JSON.stringify(out));
