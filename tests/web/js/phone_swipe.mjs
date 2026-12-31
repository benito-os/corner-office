// v0.12.2 G4 (Task 4): the phone list's swipe gestures and the hold strip (desk.js "list gestures and the hold
// strip"). Swipe right on a plain needs-you row holds its recommended answer (POST /answer with hold: true): the row
// leaves the list and the strip shows "<Label> · <question>", a countdown and Undo (POST /undo puts the row back);
// after 20 s the strip goes and nothing is posted. Swipe right on a card-only, laptop or draft row opens the card
// (no POST, never the sheet); a 409 card-only opens the card; a 409 stale reloads and says so. Swipe left on a
// needs-you row is Later (POST /later), the row moves to the "Later (n)" fold with Bring back; a quiet row has no
// Later. A vertical move posts nothing; reduced motion never slides the row. A reload inside a window shows this
// device's strip again from /api/items (held.mine); another device's hold only hides the row.
// Pointer events drive the swipe (what a phone runs); touch events are the fallback (touch_fallback_holds).
// Usage: node phone_swipe.mjs <path to desk.js>. Prints one JSON line {cases: {...}, detail: {...}}.
import { pathToFileURL } from "node:url";
import { FakeEventSource, deepText, fakeDocument, fire, installFakeWeb, settle, walk } from "./fakeweb.mjs";

const errors = [];
process.on("unhandledRejection", (e) => errors.push(String(e && e.stack || e)));

const { clock } = installFakeWeb();
const { els, listeners } = fakeDocument();
globalThis.document.documentElement = { dataset: { mode: "phone" } };
globalThis.localStorage = { getItem: () => null, setItem: () => {}, removeItem: () => {} };
globalThis.scrollTo = () => {};
globalThis.PointerEvent = class {};   // a phone browser has pointer events (touch is the fallback)
let reduce = false;
globalThis.matchMedia = (q) => ({ matches: String(q).includes("prefers-reduced-motion") ? reduce : false,
  addEventListener() {}, addListener() {} });

// Every element the page makes gets a style object that records what is set on it (the row's slide).
const styleSets = [];   // [prop, value]
const made = [];
const ce = globalThis.document.createElement;
globalThis.document.createElement = (tag) => {
  const e = ce(tag);
  e.style = new Proxy({}, { set(t, k, v) { styleSets.push([String(k), String(v)]); t[k] = v; return true; } });
  made.push(e);
  return e;
};
const transforms = () => styleSets.filter(([k]) => k === "transform").length;

const REC = [{ id: "merge", label: "Merge", recommended: true }, { id: "close", label: "Close", recommended: false }];
const DRAFT_OPTS = [{ id: "start", label: "Start", recommended: true }, { id: "cancel", label: "Cancel", recommended: false }];
const state = {};   // id -> state override (a commit makes it done)
function mk(id, { cardOnly = false, source = "github", st = "needs-owner", needs = true, extra = {}, options = REC,
                  readOnly = false } = {}) {
  return () => ({
    id, title: id, kind: "pr", state: state[id] || st, project: "p", source, body: "", needs_you: needs && !state[id],
    options, updated: `u-${id}`, created: "2026-11-07T08:00:00Z", extra,
    card: { question: `Q ${id}`, why: "", options, details: "", face_details: false, rough: false, by: "parser",
            card_only: cardOnly, ...(readOnly ? { read_only: true } : {}),
            meta: { project: "P", kind: "pr", source_label: "github", age: "", updated: `u-${id}`,
                    created: "2026-11-07T08:00:00Z", major: false, series: false } },
  });
}
const ITEMS = [mk("A"), mk("C"), mk("CO", { cardOnly: true }), mk("LP", { source: "laptop" }),
  mk("DR", { source: "tv", extra: { draft: true }, options: DRAFT_OPTS }), mk("CO409"), mk("ST"), mk("L1"),
  mk("Q1", { st: "open", needs: false, options: [] }), mk("V1"), mk("RM"), mk("T1"), mk("VX"), mk("CK"),
  mk("NO", { options: [] }), mk("UC"),
  mk("RO", { cardOnly: true, source: "gmail-queue", readOnly: true })];   // Hubs 7b: a read-only gmail question   // needs-owner with no options: outside the engine queue (409 not waiting, T2-d)
const held = {};          // id -> the item JSON's held field
const later = new Set();  // this device's Later
const posts = [];
let itemGets = 0;
const resp = (status, body) => ({ status, ok: status >= 200 && status < 300, json: async () => body });
globalThis.fetch = async (path, opts = {}) => {
  if (opts.method === "POST") {
    const body = opts.body ? JSON.parse(opts.body) : null;
    if (path === "/api/hello") return resp(200, { device: "phone", kind: "phone", mode: "phone" });
    posts.push({ path, body });
    let m = path.match(/^\/api\/items\/([^/]+)\/(answer|undo|later)$/);
    if (!m) return resp(404, { error: "not found" });
    const id = decodeURIComponent(m[1]);
    if (m[2] === "answer") {
      if (id === "CO409") return resp(409, { error: "card-only" });
      if (id === "ST") return resp(409, { error: "stale" });
      if (!body.hold) return resp(400, { error: "no hold" });
      held[id] = { label: "Merge", ms_left: 20000, mine: true, group: "" };
      return resp(202, { held: { id, label: "Merge", ms: 20000, group: "" } });
    }
    if (m[2] === "undo") {
      delete held[id];
      if (id === "UC") {   // the desk card answered it inside the window: the hold is dropped, 409 changed
        state[id] = "done";
        return resp(409, { error: "changed" });
      }
      return resp(200, { undone: id });
    }
    if (body.later) later.add(id); else later.delete(id);
    return resp(200, { later: Boolean(body.later) });
  }
  if (path === "/api/items") {
    itemGets += 1;
    return resp(200, ITEMS.map((f) => f()).map((i) => ({ ...i, ...(held[i.id] ? { held: held[i.id] } : {}),
      ...(later.has(i.id) ? { later: true } : {}) })));
  }
  const fixed = {
    "/api/status": { store: "/s", counts: {}, errors: [], ledger: [] },
    "/api/projects": [{ slug: "p", name: "P", host: "vps" }],
    "/api/brief": { date: null, text: "" },
    "/api/orchestrator": { enabled: false, state: "off" },
  };
  if (/^\/api\/items\/[^/]+\/lane$/.test(path)) return resp(200, { lane: null, offline: false, transcript: [], budget: null });
  return fixed[path] ? resp(200, fixed[path]) : resp(404, { error: "not found" });
};

await import(pathToFileURL(process.argv[2]).href);
for (let i = 0; i < 6; i++) await settle();
FakeEventSource.instances[0].open();
for (let i = 0; i < 3; i++) await settle();

const hasClass = (n, c) => String(n.className || "").split(/\s+/).includes(c);
const flush = async (n = 6) => { for (let i = 0; i < n; i++) await settle(); };
const rowOf = (id, root = els["phone-list"]) => walk(root).find((n) => hasClass(n, "row") && n.dataset.id === id) || null;
const liOf = (id) => walk(els["phone-list"]).find((n) => n.tagName === "LI"
  && (n.children || []).some((c) => hasClass(c, "row") && c.dataset.id === id)) || null;
const bandNode = () => walk(els["phone-list"]).find((n) => hasClass(n, "needs-band")) || null;
const foldNode = () => walk(els["phone-list"]).find((n) => hasClass(n, "later-fold")) || null;
const cardShown = () => !els["card-screen"].hidden && Boolean(els["list-screen"].hidden);
const postsTo = (path) => posts.filter((p) => p.path === path);
const sorted = (o) => JSON.stringify(Object.keys(o || {}).sort().map((k) => [k, o[k]]));
const strip = () => ({ hidden: Boolean(els["hold-strip"].hidden), line: deepText(els["hold-line"]),
                       count: deepText(els["hold-count"]), bar: Boolean(els["hold-bar"].hidden) });
async function back() {
  fire(els["card-back"], "click");
  await flush();
}
async function reload() {   // a store change frame, then the debounced load
  // the newest stream: the 0.14.4 watchdog reopens one the fake clock left silent past 40 s
  FakeEventSource.instances.at(-1).message({ type: "change", kind: "item", key: "x", state: "needs-owner" });
  clock.advance(250);
  await flush();
}
const point = (x, y) => ({ clientX: x, clientY: y });
async function swipe(id, dx, dy = 0, { touch = false } = {}) {
  const r = rowOf(id);
  if (!r) return null;
  const li = liOf(id);
  const [x0, y0] = [100, 300];
  const at = (k) => point(x0 + (dx * k) / 4, y0 + (dy * k) / 4);
  const ptr = (k) => ({ pointerId: 7, pointerType: "touch", isPrimary: true, button: 0, ...at(k) });
  if (touch) fire(r, "touchstart", { touches: [at(0)], changedTouches: [at(0)] });
  else fire(r, "pointerdown", ptr(0));
  for (let k = 1; k <= 4; k++) {
    if (touch) fire(r, "touchmove", { touches: [at(k)], changedTouches: [at(k)] });
    else fire(r, "pointermove", ptr(k));
  }
  const act = li ? walk(li).find((n) => hasClass(n, "swipe-act")) : null;
  const reveal = act && !act.hidden ? deepText(act) : null;
  if (touch) fire(r, "touchend", { touches: [], changedTouches: [at(4)] });
  else fire(r, "pointerup", ptr(4));
  await flush();
  return { reveal };
}

const cases = {};
const detail = {};

// -- swipe right on a plain row: held, the row gone, the strip up -----------------------------------------------
{
  const t0 = transforms();
  const s = await swipe("A", 150);
  const sent = postsTo("/api/items/A/answer");
  detail.plain = { reveal: s && s.reveal, sent, strip: strip(), row: Boolean(rowOf("A")), slid: transforms() > t0 };
  cases.swipe_right_plain_holds = sent.length === 1
    && sorted(sent[0].body) === sorted({ option_id: "merge", text: "", updated: "u-A", hold: true })
    && !rowOf("A") && !detail.plain.strip.hidden && detail.plain.strip.line === "Merge · Q A"
    && detail.plain.strip.count === "held 20 s" && detail.plain.strip.bar === false
    && s.reveal === "Merge" && detail.plain.slid && !cardShown();
}
// -- Undo inside the window: /undo, the row back, the strip gone ------------------------------------------------
{
  clock.advance(5000);
  await flush();
  const count = strip().count;
  fire(els["hold-undo"], "click");
  await flush();
  detail.undo = { count, undo: postsTo("/api/items/A/undo").length, row: Boolean(rowOf("A")), strip: strip() };
  cases.undo_inside_window = count === "held 15 s" && detail.undo.undo === 1 && detail.undo.row
    && detail.undo.strip.hidden;
}
// -- the window passes: the strip goes, nothing is posted ---------------------------------------------------------
{
  await swipe("C", 150);
  const up = !strip().hidden && strip().line === "Merge · Q C";
  state.C = "done";   // the server commits at 20 s
  delete held.C;
  clock.advance(19000);
  await flush();
  const still = !strip().hidden;
  clock.advance(1000);
  await flush();
  detail.window = { up, still, strip: strip(), undo: postsTo("/api/items/C/undo").length };
  cases.strip_gone_after_window = up && still && strip().hidden && detail.window.undo === 0 && !rowOf("C");
}
// -- card-only, laptop and draft rows: Open, the card, no POST ----------------------------------------------------
for (const [key, id] of [["swipe_right_card_only_opens", "CO"], ["swipe_right_laptop_opens", "LP"],
  ["swipe_right_draft_opens", "DR"]]) {
  const s = await swipe(id, 150);
  detail[key] = { reveal: s && s.reveal, card: cardShown(), posts: postsTo(`/api/items/${id}/answer`).length,
                  strip: strip().hidden };
  cases[key] = s !== null && s.reveal === "Open" && detail[key].card && detail[key].posts === 0 && detail[key].strip;
  await back();
}
// -- a stale card-only flag: the server says 409 card-only, the card opens (no sheet, no second POST) -------------
{
  await swipe("CO409", 150);
  const sheets = made.filter((n) => (n.attrs || {}).id === "confirm-panel" && !n.hidden);
  detail.co409 = { card: cardShown(), posts: postsTo("/api/items/CO409/answer").length, sheets: sheets.length,
                   strip: strip().hidden, row: Boolean(rowOf("CO409")) };
  cases.swipe_right_card_only_409_opens_card = detail.co409.card && detail.co409.posts === 1
    && detail.co409.sheets === 0 && detail.co409.strip;
  await back();
  cases.swipe_right_card_only_409_opens_card &&= Boolean(rowOf("CO409"));
}
// -- 409 stale: reload and the line --------------------------------------------------------------------------------
{
  const g0 = itemGets;
  await swipe("ST", 150);
  detail.stale = { gets: itemGets - g0, note: deepText(els["list-note"]), noteHidden: Boolean(els["list-note"].hidden),
                   row: Boolean(rowOf("ST")), strip: strip().hidden, card: cardShown() };
  cases.swipe_right_stale_409 = detail.stale.gets >= 1 && detail.stale.note === "This changed; open it to answer."
    && !detail.stale.noteHidden && detail.stale.row && detail.stale.strip && !detail.stale.card;
}
// -- fix wave 6: Undo after another answer: 409 changed reloads and says so, as stale -------------------------------
{
  await swipe("UC", 150);
  const g0 = itemGets;
  fire(els["hold-undo"], "click");
  await flush();
  detail.changed = { undo: postsTo("/api/items/UC/undo").length, gets: itemGets - g0,
                     note: deepText(els["list-note"]), noteHidden: Boolean(els["list-note"].hidden),
                     row: Boolean(rowOf("UC")), strip: strip().hidden };
  cases.undo_changed_409_reloads = detail.changed.undo === 1 && detail.changed.gets >= 1
    && detail.changed.note === "This changed; open it to answer." && !detail.changed.noteHidden
    && !detail.changed.row && detail.changed.strip;
}
// -- swipe left: Later, the fold, Bring back ------------------------------------------------------------------------
{
  const s = await swipe("L1", -150);
  const sent = postsTo("/api/items/L1/later");
  const fold = foldNode();
  const summary = fold ? walk(fold).find((n) => n.tagName === "SUMMARY") : null;
  detail.later = { reveal: s && s.reveal, sent, fold: Boolean(fold), inFold: Boolean(fold && rowOf("L1", fold)),
                   inBand: Boolean(bandNode() && rowOf("L1", bandNode())), summary: summary ? deepText(summary) : null };
  cases.swipe_left_later = s.reveal === "Later" && sent.length === 1
    && sorted(sent[0].body) === sorted({ later: true, updated: "u-L1" }) && detail.later.inFold
    && !detail.later.inBand && detail.later.summary === "Later (1)" && !cardShown();
  const btn = fold ? walk(fold).find((n) => hasClass(n, "bring-back")) : null;
  detail.bring = { label: btn ? deepText(btn) : null };
  if (btn) fire(btn, "click");
  await flush();
  const again = postsTo("/api/items/L1/later");
  detail.bring.sent = again;
  detail.bring.inBand = Boolean(bandNode() && rowOf("L1", bandNode()));
  detail.bring.fold = Boolean(foldNode());
  cases.bring_back = detail.bring.label === "Bring back" && again.length === 2
    && sorted(again[1].body) === sorted({ later: false, updated: "u-L1" }) && detail.bring.inBand && !detail.bring.fold;
}
// -- a quiet row has no Later; a vertical move posts nothing -------------------------------------------------------
{
  const n0 = posts.length;
  const s = await swipe("Q1", -150);
  detail.quiet = { reveal: s && s.reveal, posts: posts.length - n0, row: Boolean(rowOf("Q1")), card: cardShown() };
  cases.swipe_left_quiet_noop = s !== null && s.reveal === null && detail.quiet.posts === 0 && detail.quiet.row
    && !detail.quiet.card;
}
{
  // fix wave 4: a needs-owner row with `options: []` has no Later (the server would refuse it)
  const n0 = posts.length;
  const s = await swipe("NO", -150);
  detail.noOptions = { reveal: s && s.reveal, posts: posts.length - n0, row: Boolean(rowOf("NO")) };
  cases.swipe_left_no_options_noop = s !== null && s.reveal === null && detail.noOptions.posts === 0
    && detail.noOptions.row;
}
{
  // Hubs build Phase 7b: a read-only card (a gmail-nightly question) has no Later (the server refuses it, 409)
  const n0 = posts.length;
  const s = await swipe("RO", -150);
  detail.readOnly = { reveal: s && s.reveal, posts: posts.length - n0, row: Boolean(rowOf("RO")) };
  cases.swipe_left_read_only_noop = s !== null && s.reveal === null && detail.readOnly.posts === 0
    && detail.readOnly.row;
}
{
  const n0 = posts.length;
  const t0 = transforms();
  const s = await swipe("V1", 40, 120);
  detail.vertical = { reveal: s && s.reveal, posts: posts.length - n0, slid: transforms() - t0, card: cardShown(),
                      row: Boolean(rowOf("V1")) };
  cases.swipe_vertical_posts_nothing = s !== null && s.reveal === null && detail.vertical.posts === 0
    && detail.vertical.slid === 0 && !detail.vertical.card && detail.vertical.row;
}
// -- locked horizontal on its first sample, released mostly vertical: |dx| > |dy| fails at release, nothing fires ------
{
  const n0 = posts.length;
  const r = rowOf("VX");
  const p = (x, y) => ({ pointerId: 7, pointerType: "touch", isPrimary: true, button: 0, ...point(x, y) });
  fire(r, "pointerdown", p(100, 300));
  fire(r, "pointermove", p(111, 304));   // dx 11 > 10 and > dy 4: horizontal
  fire(r, "pointermove", p(200, 600));
  fire(r, "pointerup", p(200, 600));     // dx 100 past the fire distance, but dy 300
  await flush();
  detail.diagonal = { posts: posts.length - n0, row: Boolean(rowOf("VX")), card: cardShown(), strip: strip().hidden };
  cases.swipe_mostly_vertical_no_fire = detail.diagonal.posts === 0 && detail.diagonal.row && !detail.diagonal.card
    && detail.diagonal.strip;
}
// -- the click a release makes right after a swipe is the swipe's; a tap after the 400 ms window opens the card -------
{
  const tap = (id) => {
    const r = rowOf(id);
    for (const fn of listeners.click || []) {
      fn({ preventDefault() {}, stopPropagation() {}, target: { closest: (s) => (s === ".row" ? r : null) } });
    }
  };
  await swipe("CK", 50);   // horizontal, short of the fire distance: no action, but a gesture
  tap("CK");
  await flush();
  const swallowed = !cardShown();
  clock.advance(401);
  tap("CK");
  await flush();
  detail.click = { swallowed, opened: cardShown(), posts: postsTo("/api/items/CK/answer").length };
  cases.click_after_swipe_swallowed = swallowed && detail.click.opened && detail.click.posts === 0;
  await back();
}
// -- reduced motion: the action fires on release, the row never slides, no shrinking bar -----------------------------
{
  reduce = true;
  const t0 = transforms();
  await swipe("RM", 150);
  detail.reduced = { posts: postsTo("/api/items/RM/answer").length, slid: transforms() - t0, strip: strip() };
  cases.reduced_motion_no_transform = detail.reduced.posts === 1 && detail.reduced.slid === 0
    && !detail.reduced.strip.hidden && detail.reduced.strip.bar === true && detail.reduced.strip.count === "held 20 s";
  reduce = false;
  state.RM = "done";
  delete held.RM;
  clock.advance(20000);
  await flush();
}
// -- a reload inside a window: another device's hold hides the row only; this device's shows the strip --------------
{
  ITEMS.push(mk("H2"), mk("H1"));
  held.H2 = { label: "Merge", ms_left: 15000, mine: false, group: "" };
  held.H1 = { label: "Merge", ms_left: 0, mine: false, group: "" };   // not yet: H1 arrives held below
  await reload();
  const theirs = { strip: strip().hidden, row: Boolean(rowOf("H2")) };
  held.H1 = { label: "Merge", ms_left: 12000, mine: true, group: "" };
  await reload();
  detail.reload = { theirs, mine: strip(), row: Boolean(rowOf("H1")) };
  cases.reload_shows_own_strip = theirs.strip && !theirs.row && !detail.reload.mine.hidden
    && detail.reload.mine.line === "Merge · Q H1" && detail.reload.mine.count === "held 12 s" && !detail.reload.row;
}
// -- touch events when the browser has no pointer events ---------------------------------------------------------------
{
  delete globalThis.PointerEvent;
  await reload();   // rows re-attach their gestures
  await swipe("T1", 150, 0, { touch: true });
  const sent = postsTo("/api/items/T1/answer");
  detail.touch = { sent, strip: strip(), row: Boolean(rowOf("T1")) };
  cases.touch_fallback_holds = sent.length === 1 && sent[0].body.hold === true && !detail.touch.row
    && detail.touch.strip.line === "Merge · Q T1";
}
await flush();
cases.no_unhandled_errors = errors.length === 0;
detail.errors = errors;
console.log(JSON.stringify({ cases, detail }));
process.exit(0);
