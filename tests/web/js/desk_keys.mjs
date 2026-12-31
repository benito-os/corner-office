// Hearth B4 (Task 4): the desk's keyboard layer (desk.js deskKey, one document keydown listener). In desk mode
// (not the phone, not the desk embedded in the TV): J / K open the next / previous row of the list as shown,
// 1-9 pick option k of the open card (the same choose() as a click; a card_only card probes and raises the
// sheet, focus on Confirm), Enter answers when an option is picked and no sheet is up, Esc closes the sheet, else
// the legend, else the card; D details, L the lane box, / the filter, T talk, ? the legend. Ignored in inputs,
// textareas, selects, buttons and contenteditable targets (Esc still closes from a button: the sheet's Confirm
// holds the focus), and with Ctrl, Alt or Meta; letters case-insensitive. A handled key is preventDefault-ed.
// Usage: node desk_keys.mjs <path to desk.js> <desk|phone|embed>. Prints one JSON line {cases: {...}}.
import { pathToFileURL } from "node:url";
import { FakeEventSource, deepText, fakeDocument, fire, installFakeWeb, settle, walk } from "./fakeweb.mjs";

const [, , DESK_JS, MODE = "desk"] = process.argv;
const { clock } = installFakeWeb();
const { els, listeners } = fakeDocument();
const dataset = MODE === "phone" ? { mode: "phone" } : MODE === "embed" ? { mode: "desk", embed: "tv" } : { mode: "desk" };
globalThis.document.documentElement = { dataset };
globalThis.localStorage = { getItem: () => null, setItem: () => {}, removeItem: () => {} };

// focus(): every element the page gets or makes records itself as document.activeElement
const tracked = new WeakSet();
const track = (e) => {
  if (!tracked.has(e)) {
    tracked.add(e);
    e.focus = () => { globalThis.document.activeElement = e; };
  }
  return e;
};
const gid = globalThis.document.getElementById;
globalThis.document.getElementById = (id) => track(gid(id));
const ce = globalThis.document.createElement;
globalThis.document.createElement = (tag) => track(ce(tag));
globalThis.document.activeElement = null;
for (const [id, tag] of [["answer-text", "INPUT"], ["lane-text", "TEXTAREA"], ["answer-form", "FORM"],
  ["keys-btn", "BUTTON"], ["keys-legend", "DIV"], ["panel", "ARTICLE"], ["fold", "DETAILS"]]) {
  globalThis.document.getElementById(id).tagName = tag;
}
els["keys-legend"].hidden = true;   // index.html: hidden
els.fold.open = false;              // the fold starts closed
globalThis.document.getElementById("brief-strip").hidden = true;   // index.html: hidden until renderBriefStrip
const gel = (id) => globalThis.document.getElementById(id);
gel("hold-strip").hidden = true;   // index.html: hidden until a hold
gel("bulk-bar").hidden = true;     // index.html: hidden until select mode

// a fake speech API: T reaches the card Talk's path on the desk
const made = [];
class FakeRecognition {
  constructor() { this.calls = []; made.push(this); }
  start() { this.calls.push("start"); }
  stop() { this.calls.push("stop"); this.onend?.({}); }
}
globalThis.webkitSpeechRecognition = FakeRecognition;
Object.defineProperty(globalThis, "navigator", { value: { language: "en-US" }, configurable: true, writable: true });

const OPTS = [{ id: "yes", label: "Yes", recommended: false }, { id: "no", label: "No", recommended: false },
  { id: "hold", label: "Hold", recommended: false }];
const REC = OPTS.map((o) => ({ ...o, recommended: o.id === "yes" }));   // C carries a recommendation (v0.12.2 Task 6)
const mk = (id, updated, { cardOnly = false, state = "needs-owner", needs = true, options = OPTS } = {}) => ({
  id, title: id, kind: "approval", state, project: "p", source: "decision-queue", body: "", needs_you: needs,
  options, updated, created: updated, extra: {},
  card: { question: `Q ${id}`, why: "", options, details: `raw ${id}`, face_details: false, rough: false,
          by: "parser", card_only: cardOnly,
          meta: { project: "P", kind: "approval", source_label: "dq", age: "", updated, created: updated,
                  major: false, series: false } } });
// Needs you, newest first: A, B (card_only), C; In progress: E (a lane on the laptop, unpushed); D is blocked and
// F done today (both in the closed fold: not J/K stops).
const PLACE = { role: "laptop", where: "laptop", reason: "needs plotter", needs: ["plotter"], pinned: false, fits: true,
  move_to: null, unpushed: null };
const ITEMS = [{ ...mk("A", "2026-10-30T12:00:00Z"), placement: PLACE, lane_state: "running" },
  mk("B", "2026-10-30T11:00:00Z", { cardOnly: true }),
  mk("C", "2026-10-30T10:00:00Z", { options: REC }), mk("D", "2026-10-30T13:00:00Z", { state: "blocked", needs: false }),
  { ...mk("E", "2026-10-30T09:00:00Z", { state: "in-progress", needs: false }), lane_state: "running",
    placement: { ...PLACE, unpushed: "push failed: no origin" } },
  mk("F", new Date().toISOString(), { state: "done", needs: false })];
const PAYLOAD = "Yes: pay $40 for the paint";
const posts = [];
let bulkMs = 20000;   // the hold window the fake server reports
const bodies = {
  "/api/status": () => ({ store: "/s", counts: {}, errors: [], ledger: [] }),
  "/api/projects": () => [{ slug: "p", name: "P", host: "vps" }],
  "/api/items": () => ITEMS,
  "/api/brief": () => ({ date: null, text: "" }),
  "/api/orchestrator": () => ({ enabled: false, state: "off" }),
  "/api/hello": () => ({ device: MODE, kind: MODE, mode: MODE }),
};
globalThis.fetch = async (path, opts = {}) => {
  if (opts.method === "POST" && /^\/api\/items\/[^/]+\/answer$/.test(path)) {
    const body = JSON.parse(opts.body);
    posts.push({ path, body });
    if (path.includes("/B/") && !body.confirm) {
      return { status: 409, ok: false, json: async () => ({ error: "confirm", payload: PAYLOAD,
                                                             confirm_text: `Pay?\n\n${PAYLOAD}` }) };
    }
    const { card, ...plain } = ITEMS.find((i) => path.includes(`/${i.id}/`));
    return { status: 200, ok: true, json: async () => ({ ...plain, state: "done" }) };
  }
  if (opts.method === "POST" && path === "/api/bulk") {   // v0.12.2 Task 6: the selection's answer and its undo
    const body = JSON.parse(opts.body);
    posts.push({ path, body });
    const out = body.action === "answer"
      ? { group: "g1", ms: bulkMs, results: body.items.map((i) => ({ id: i.id, ok: true })) } : { undone: ["C"], late: [] };
    return { status: 200, ok: true, json: async () => out };
  }
  if (opts.method === "POST" && /^\/api\/items\/[^/]+\/undo$/.test(path)) {
    posts.push({ path, body: JSON.parse(opts.body) });
    return { status: 200, ok: true, json: async () => ({}) };
  }
  const lane = /^\/api\/items\/[^/]+\/lane$/.test(path);
  const body = lane ? { lane: null, offline: false, transcript: [], budget: null }
    : bodies[path] ? bodies[path]() : { error: "not found" };
  const status = lane || bodies[path] ? 200 : 404;
  return { status, ok: status === 200, json: async () => body };
};

const errors = [];
process.on("unhandledRejection", (e) => errors.push(String(e)));

await import(pathToFileURL(DESK_JS).href);
for (let i = 0; i < 6; i++) await settle();
if (FakeEventSource.instances[0]) FakeEventSource.instances[0].open();
for (let i = 0; i < 3; i++) await settle();

const BODY = { tagName: "BODY", isContentEditable: false };
const hasClass = (n, c) => String(n.className || "").split(/\s+/).includes(c);
const opts = () => walk(els.options).filter((n) => hasClass(n, "opt"));
const pressed = () => opts().map((b) => b.attrs["aria-pressed"]);
const byId = (id) => walk(els["answer-form"]).find((n) => n.attrs && n.attrs.id === id) || null;
const sheetUp = () => Boolean(byId("confirm-panel")) && !byId("confirm-panel").hidden;
const title = () => (els.panel.hidden ? null : deepText(els["panel-title"]));
const postsTo = (id) => posts.filter((p) => p.path === `/api/items/${id}/answer`).map((p) => p.body);
async function flush() {
  for (let i = 0; i < 15; i++) await settle();
}
async function until(cond) {
  for (let i = 0; i < 5000 && !cond(); i++) await settle();
  await flush();
}
async function click(id) {
  const row = { dataset: { id } };
  for (const fn of listeners.click || []) fn({ target: { closest: (sel) => (sel === ".row" ? row : null) } });
  await flush();
}
// One keydown on the document; true when the page handled it (preventDefault).
async function press(key, { target = BODY, ...mods } = {}) {
  let prevented = false;
  const ev = { key, target, ctrlKey: false, altKey: false, metaKey: false, shiftKey: false, ...mods,
               preventDefault() { prevented = true; }, stopPropagation() {} };
  for (const fn of listeners.keydown || []) fn(ev);
  await flush();
  return prevented;
}

const cases = {};

if (MODE !== "desk") {
  const j = await press("j");
  const q = await press("?");
  await click("A");
  const one = await press("1");
  const sel = [await press("x"), await press("J", { shiftKey: true }), await press("K", { shiftKey: true }),
    await press("a"), await press("u")];   // v0.12.2 Task 6: the selection's keys are the desk's only
  cases.phone_and_embed_inactive = (listeners.keydown || []).length <= 1 && !j && !q && !one && sel.every((h) => !h)
    && gel("bulk-bar").hidden !== false
    && pressed().every((p) => p === "false") && posts.length === 0 && Boolean(els["keys-legend"].hidden);
  if (MODE === "embed") {
    // Fix round 1: the desk inside the TV page keeps its pre-Hearth list: no brief strip, the fold open (desk.css
    // hides its summary), no lane facts on the rows.
    const eRow = walk(els.flow).find((n) => hasClass(n, "row") && n.dataset.id === "E");
    cases.embed_keeps_pre_hearth_list = Boolean(els["brief-strip"].hidden) && els.fold.open === true
      && Boolean(eRow) && !walk(eRow).some((n) => hasClass(n, "lane-facts"));
  }
  console.log(JSON.stringify({ cases }));
  process.exit(0);
}

// -- jk_moves_rows: three rows; J from nothing opens row 1; J / K move; at the ends it stays ---------------------
{
  const fromNothing = await press("j");
  const t0 = title();
  await click("A");
  const j1 = await press("j");
  const t1 = title();
  await press("k");
  const t2 = title();
  await press("k");
  const t3 = title();
  for (let i = 0; i < 4; i++) await press("j");
  const t4 = title();   // E, the last In progress row: D and F sit in the closed fold
  // D (blocked) is in the fold's Blocked list, not In progress; the closed fold is not a J/K stop
  const inBlocked = walk(els.blocked).some((n) => hasClass(n, "row") && n.dataset.id === "D");
  const inFlow = walk(els.flow).some((n) => hasClass(n, "row") && n.dataset.id === "D");
  cases.jk_moves_rows = inBlocked && !inFlow && fromNothing && t0 === "Q A" && j1 && t1 === "Q B" && t2 === "Q A" && t3 === "Q A"
    && t4 === "Q E" && (listeners.keydown || []).length === 1 && posts.length === 0;
}

// -- digit_picks_option: 2 presses option 2, Answer enabled, nothing posted; Enter posts that option once ------
{
  await click("A");
  const two = await press("2");
  const afterTwo = { pressed: pressed(), disabled: Boolean(els["answer-btn"].disabled), posts: posts.length };
  const enter = await press("Enter");
  const sent = postsTo("A");
  cases.digit_picks_option = two && JSON.stringify(afterTwo.pressed) === JSON.stringify(["false", "true", "false"])
    && !afterTwo.disabled && afterTwo.posts === 0 && enter && sent.length === 1 && sent[0].option_id === "no";
}

// -- digit_on_card_only_raises_sheet: 1 probes, the sheet is up, focus is on Confirm; Enter (body) never posts --
{
  await click("B");
  const one = await press("1");
  await until(() => sheetUp());
  const probe = postsTo("B");
  const focused = globalThis.document.activeElement === byId("confirm-ok");
  const enter = await press("Enter");
  cases.digit_on_card_only_raises_sheet = one && probe.length === 1
    && JSON.stringify(probe[0]) === JSON.stringify({ option_id: "yes", text: "", updated: "2026-10-30T11:00:00Z" })
    && sheetUp() && focused && !enter && postsTo("B").length === 1;
}

// -- keys_ignored_in_inputs_and_with_modifiers (Review Focus 3) -----------------------------------------------------
{
  await click("C");
  const n0 = posts.length;
  const filterBtn = walk(els.filter).find((n) => n.tagName === "BUTTON");
  const targets = [els["answer-text"], filterBtn, els["lane-text"], { tagName: "SELECT" },
    { tagName: "DIV", isContentEditable: true }];
  let any = false;
  for (const target of targets) {
    for (const k of ["2", "j", "J", "Enter", "?"]) any = (await press(k, { target, shiftKey: k === "J" })) || any;
  }
  for (const mods of [{ ctrlKey: true }, { altKey: true }, { metaKey: true }]) {
    any = (await press("j", mods)) || any;
    any = (await press("2", mods)) || any;
  }
  cases.keys_ignored_in_inputs_and_with_modifiers = Boolean(filterBtn) && !any && title() === "Q C"
    && pressed().every((p) => p === "false") && posts.length === n0 && Boolean(els["keys-legend"].hidden);
}

// -- escape_order: the sheet, else the legend, else the card ---------------------------------------------------
{
  await click("B");
  await press("?");
  const legendUp = !els["keys-legend"].hidden;
  await press("1");
  await until(() => sheetUp());
  const e1 = await press("Escape", { target: globalThis.document.activeElement });   // focus is on Confirm
  const s1 = { sheet: sheetUp(), legend: !els["keys-legend"].hidden, card: title(),
               focus: globalThis.document.activeElement === els.panel };   // the focus returns to the card
  const e2 = await press("Escape");
  const s2 = { sheet: sheetUp(), legend: !els["keys-legend"].hidden, card: title() };
  const e3 = await press("Escape");
  const s3 = { card: title() };
  const e4 = await press("Escape");
  cases.escape_order = legendUp && e1 && !s1.sheet && s1.legend && s1.card === "Q B" && s1.focus
    && e2 && !s2.legend && s2.card === "Q B" && e3 && s3.card === null && !e4 && postsTo("B").length === 2;
}

// -- uppercase_works: J and K as j and k -------------------------------------------------------------------------
{
  await click("A");
  // v0.12.2 Task 6: Shift-J / Shift-K extend the selection now; an upper-case J with no Shift (Caps Lock) still moves
  const j = await press("J");
  const t1 = title();
  const k = await press("K");
  cases.uppercase_works = j && t1 === "Q B" && k && title() === "Q A";
}

// -- legend_lists_keys: ? shows #keys-legend with every key; ? again hides it; the ? button toggles it too -------
{
  const shown = await press("?");
  const legend = els["keys-legend"];
  const text = deepText(legend);
  const listed = ["J", "K", "1", "9", "Enter", "Esc", "D", "L", "/", "T", "?", "X", "Shift-J / Shift-K", "A", "U"].every((k) => text.includes(k));
  const open1 = !legend.hidden && els["keys-btn"].attrs["aria-expanded"] === "true";
  await press("?");
  const closed1 = Boolean(legend.hidden) && els["keys-btn"].attrs["aria-expanded"] === "false";
  fire(els["keys-btn"], "click");
  const open2 = !legend.hidden;
  fire(els["keys-btn"], "click");
  cases.legend_lists_keys = shown && listed && open1 && closed1 && open2 && Boolean(legend.hidden);
}

// -- letters_details_lane_filter_talk: D toggles Details, L the lane box, / the filter, T the card Talk ----------
{
  await click("A");
  const details = () => walk(els["panel-details"]).find((n) => n.tagName === "DETAILS");
  const d1 = await press("d");
  const open1 = Boolean(details() && details().open);
  await press("D", { shiftKey: true });
  const open2 = Boolean(details() && details().open);
  const l = await press("l");
  const lane = globalThis.document.activeElement === els["lane-text"];
  const slash = await press("/");
  const active = globalThis.document.activeElement;
  const filter = Boolean(active) && active.tagName === "BUTTON" && walk(els.filter).includes(active)
    && active.attrs["aria-pressed"] === "true";
  const talkShown = !els["talk-answer"].hidden;
  const t = await press("t");
  const listening = made.length === 1 && made[0].calls[0] === "start";
  await press("t");
  cases.letters_details_lane_filter_talk = d1 && open1 && !open2 && l && lane && slash && filter && talkShown
    && t && listening && made[0].calls.includes("stop") && posts.length === postsTo("A").length + postsTo("B").length;
}

// -- v0.12.2 Task 6: x, Shift-J / Shift-K, a and u for the selection -----------------------------------------
const postsBefore = posts.length;
const rowOf = (list, id) => walk(els[list]).find((n) => hasClass(n, "row") && n.dataset.id === id);
const marked = (id) => {
  const r = rowOf("needs", id);
  return Boolean(r) && r.attrs["aria-selected"] === "true";
};
async function reset() {   // close the sheet, the legend, the card, select mode
  for (let i = 0; i < 4; i++) await press("Escape");
}
{
  await reset();
  const aBefore = await press("a");   // not in select mode: not the desk's key
  const uBefore = await press("u");   // no hold: not the desk's key
  await click("C");
  const x1 = await press("x");
  cases.x_selects_current = x1 && marked("C") && !marked("A") && gel("bulk-bar").hidden === false
    && deepText(els.filter).includes("1 chosen") && !aBefore && !uBefore && posts.length === postsBefore;
  const x2 = await press("X", { shiftKey: true });   // upper-case X (Shift held) is the same key
  cases.x_again_unselects = x2 && !marked("C") && deepText(els.filter).includes("0 chosen");
}
{
  await reset();
  await click("A");
  await press("x");
  const down = await press("J", { shiftKey: true });
  const afterDown = [marked("A"), marked("B"), marked("C")];
  const stays = title() === "Q A";   // the card does not move
  const again = await press("J", { shiftKey: true });
  cases.shift_j_extends_down = down && JSON.stringify(afterDown) === "[true,true,false]" && stays && again
    && marked("C") && deepText(els.filter).includes("3 chosen");
  await reset();
  await click("C");
  await press("x");
  const up = await press("K", { shiftKey: true });
  const mid = [marked("A"), marked("B"), marked("C")];
  await press("K", { shiftKey: true });
  const end = await press("K", { shiftKey: true });   // at the top it stays
  cases.shift_k_extends_up = up && JSON.stringify(mid) === "[false,true,true]" && marked("A") && marked("B")
    && marked("C") && end;
}
{
  // A, B (card-only) and C are chosen: `a` focuses the bulk bar's first shown button; B is counted, never answered.
  // Off the phone Later is hidden (the desk has no Later fold, ruling F1), so the first shown button is Open.
  const n = posts.length;
  const a = await press("a");
  const focused = globalThis.document.activeElement === gel("bulk-open") && gel("bulk-later").hidden === true;
  const fromButton = await press("a", { target: { tagName: "BUTTON" } });   // from a button: ignored, as every key
  cases.a_focuses_bulk_bar = a && focused && deepText(gel("bulk-count")).includes("1 card-only") && !fromButton
    && posts.length === n;
}
{
  await reset();   // Esc: select mode off
  const off = gel("bulk-bar").hidden === true;
  await click("C");
  await press("x");
  fire(gel("bulk-answer"), "click");
  await until(() => !gel("hold-strip").hidden);
  const held = postsTo("C").length === 0 && posts.filter((p) => p.path === "/api/bulk").length === 1;
  const stripText = deepText(gel("hold-line"));
  const gone = !rowOf("needs", "C");   // the held row leaves the desk's Needs you list for the window
  const u = await press("u");
  await until(() => posts.some((p) => p.path === "/api/items/C/undo"));
  cases.u_undoes_inside_hold = off && held && stripText.includes("Yes") && gone && u && gel("hold-strip").hidden === true
    && posts.filter((p) => p.path === "/api/items/C/undo").length === 1 && Boolean(rowOf("needs", "C"));
}
{
  await reset();
  bulkMs = 400;   // a short window: the strip's own tick ends it
  await click("C");
  await press("x");
  fire(gel("bulk-answer"), "click");
  await until(() => !gel("hold-strip").hidden);
  clock.advance(1300);   // past the window: the strip's own tick ends the hold
  await flush();
  const n = posts.length;
  const u = await press("u");
  cases.u_after_window_noop = gel("hold-strip").hidden === true && !u && posts.length === n;
  bulkMs = 20000;
}

// -- fix round 1: the In progress row says host, branch and unpushed; the fold's one-line summary ----------------
{
  const rowIn = (list, id) => walk(els[list]).find((n) => hasClass(n, "row") && n.dataset.id === id);
  const e = rowIn("flow", "E");
  const facts = e && walk(e).find((n) => hasClass(n, "lane-facts"));
  const unpushed = facts && walk(facts).find((n) => hasClass(n, "unpushed"));
  const a = rowIn("needs", "A");   // a needs-you row: no lane facts, even with a placement and a lane
  cases.in_progress_row_facts = Boolean(facts) && deepText(facts) === "laptop, dragon/E, unpushed"
    && Boolean(unpushed) && unpushed.attrs.title === "push failed: no origin"
    && Boolean(a) && !walk(a).some((n) => hasClass(n, "lane-facts"));
  const lines = walk(els["fold-summary"]).filter((n) => hasClass(n, "fold-line")).map(deepText);
  const inDone = Boolean(rowIn("done-today", "F"));
  cases.fold_summary_lines = inDone && JSON.stringify(lines) === JSON.stringify(
    ["Blocked, 1: Q D", "Done today, 1", "Proposals, none waiting", "Projects: P"]);
}

cases.no_unhandled_errors = errors.length === 0;
console.log(JSON.stringify({ cases }));
process.exit(0);
