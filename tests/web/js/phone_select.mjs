// v0.12.2 G5 (Task 5): select mode and the bulk bar on the phone list (desk.js "select mode"). A 500 ms press with
// no move past 10 px enters select mode with that row selected (aria-selected="true"); the list dock hides and the
// bulk bar shows (Later, Open, Read and "<Label> <n>"). A tap toggles a row; the pill line is "N chosen", Cancel and
// one pill per kind in view ("PRs 3" selects the three PR rows); each heading carries a select-group checkbox. The
// answer button counts only the rows a swipe may answer and shows only when they share one recommended label;
// card-only rows are counted ("2 card-only stay; open them one by one") and never sent. Later sends the needs-you
// rows only; Open walks the selection with Back; Read marks rows read in localStorage `dragonos_read`.
// Usage: node phone_select.mjs <path to desk.js> [throws]. Prints one JSON line {cases: {...}, detail: {...}}.
// With `throws`, localStorage throws on every access and only `read_storage_throws` runs.
import { pathToFileURL } from "node:url";
import { FakeEventSource, deepText, fakeDocument, fire, installFakeWeb, settle, walk } from "./fakeweb.mjs";

const THROWS = process.argv[3] === "throws";
const errors = [];
process.on("unhandledRejection", (e) => errors.push(String(e && e.stack || e)));
process.on("uncaughtException", (e) => errors.push(String(e && e.stack || e)));
// A harness that dies part way still prints one line (the errors), so pytest shows why.
process.on("exit", () => { if (!globalThis.__printed) console.log(JSON.stringify({ cases: {}, detail: { errors } })); });
const log = console.log;
console.log = (...a) => { globalThis.__printed = true; log(...a); };

const { clock } = installFakeWeb();
const { els, listeners } = fakeDocument();
globalThis.document.documentElement = { dataset: { mode: "phone" } };
const store = {};
globalThis.localStorage = THROWS
  ? { getItem() { throw new Error("storage off"); }, setItem() { throw new Error("storage off"); },
      removeItem() { throw new Error("storage off"); } }
  : { getItem: (k) => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = String(v); },
      removeItem: (k) => { delete store[k]; } };
globalThis.scrollTo = () => {};
globalThis.PointerEvent = class {};
globalThis.matchMedia = () => ({ matches: false, addEventListener() {}, addListener() {} });
// window events (popstate) and a session history: pushState adds an entry; back() steps back and fires popstate
// after the current task, as a browser does.
const winListeners = {};
globalThis.addEventListener = (name, fn) => { (winListeners[name] ||= []).push(fn); };
const hist = { entries: [null], at: 0 };
globalThis.history = {
  pushState(state) { hist.entries.splice(hist.at + 1); hist.entries.push(state); hist.at += 1; },
  replaceState(state) { hist.entries[hist.at] = state; },
  back() {
    if (hist.at === 0) return;
    hist.at -= 1;
    const state = hist.entries[hist.at];
    setImmediate(() => { for (const fn of winListeners.popstate || []) fn({ state }); });
  },
};
const ce =globalThis.document.createElement;
globalThis.document.createElement = (tag) => {
  const e = ce(tag);
  e.style = {};
  return e;
};

const MERGE = [{ id: "merge", label: "Merge", recommended: true }, { id: "close", label: "Close", recommended: false }];
const APPROVE = [{ id: "approve", label: "Approve", recommended: true }, { id: "deny", label: "Deny", recommended: false }];
const stamp = {};   // id -> updated override (a change on the item)
function mk(id, { kind = "pr", cardOnly = false, st = "needs-owner", project = "p", options = MERGE } = {}) {
  const needs = st === "needs-owner";
  return () => ({
    id, title: id, kind, state: st, project, source: "github", body: "", needs_you: needs,
    options: needs ? options : [], updated: stamp[id] || `u-${id}`, created: "2026-11-07T08:00:00Z", extra: {},
    card: { question: `Q ${id}`, why: "", options: needs ? options : [], details: "", face_details: false, rough: false,
            by: "parser", card_only: cardOnly,
            meta: { project: project.toUpperCase(), kind, source_label: "github", age: "", updated: stamp[id] || `u-${id}`,
                    created: "2026-11-07T08:00:00Z", major: false, series: false } },
  });
}
const ITEMS = [mk("P1"), mk("P2"), mk("P3"), mk("C1", { kind: "deploy", cardOnly: true }),
  mk("C2", { kind: "deploy", cardOnly: true }), mk("AP", { kind: "ask", options: APPROVE }),
  mk("Q1", { kind: "task", st: "in-progress" }), mk("Q2", { kind: "task", st: "in-progress" }),
  mk("Q3", { kind: "task", st: "open", project: "r" })];
const held = {};          // id -> held field
const later = new Set();
const posts = [];
let groups = 0;
const answeredElsewhere = new Set();   // ids a bulk undo reports as changed
const doneIds = new Set();             // ids done since (answered on the card)
const resp = (status, body) => ({ status, ok: status >= 200 && status < 300, json: async () => body });
globalThis.fetch = async (path, opts = {}) => {
  if (opts.method === "POST") {
    const body = opts.body ? JSON.parse(opts.body) : null;
    if (path === "/api/hello") return resp(200, { device: "phone", kind: "phone", mode: "phone" });
    posts.push({ path, body });
    if (path === "/api/bulk") {
      if (body.action === "answer") {
        const group = `g${++groups}`;
        const results = body.items.map((it) => {
          const card = ITEMS.map((f) => f()).find((i) => i.id === it.id).card;
          if (card.card_only) return { id: it.id, ok: false, error: "card-only" };
          held[it.id] = { label: "Merge", ms_left: 20000, mine: true, group };
          return { id: it.id, ok: true };
        });
        return resp(200, { group, ms: 20000, results });
      }
      if (body.action === "later") {
        return resp(200, { results: body.items.map((it) => {
          if (body.later) later.add(it.id); else later.delete(it.id);
          return { id: it.id, ok: true };
        }) });
      }
      if (body.action === "undo") {
        const mine = Object.keys(held).filter((id) => held[id].group === body.group);
        for (const id of mine) delete held[id];
        // an item answered on its card inside the window: its hold is dropped and reported as changed
        const changed = mine.filter((id) => answeredElsewhere.has(id));
        for (const id of changed) doneIds.add(id);
        return resp(200, { undone: mine.filter((id) => !answeredElsewhere.has(id)), late: [], changed });
      }
      return resp(400, { error: "bad action" });
    }
    return resp(404, { error: "not found" });
  }
  if (path === "/api/items") {
    return resp(200, ITEMS.map((f) => f()).map((i) => (doneIds.has(i.id) ? { ...i, state: "done", needs_you: false } : i))
      .map((i) => ({ ...i, ...(held[i.id] ? { held: held[i.id] } : {}),
      ...(later.has(i.id) ? { later: true } : {}) })));
  }
  const fixed = {
    "/api/status": { store: "/s", counts: {}, errors: [], ledger: [] },
    "/api/projects": [{ slug: "p", name: "P", host: "vps" }, { slug: "r", name: "R", host: "vps" }],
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
const rows = () => walk(els["phone-list"]).filter((n) => hasClass(n, "row"));
const selected = () => rows().filter((r) => r.getAttribute("aria-selected") === "true").map((r) => r.dataset.id).sort();
const marked = () => rows().filter((r) => r.getAttribute("aria-selected") !== null).length;
const cardShown = () => !els["card-screen"].hidden && Boolean(els["list-screen"].hidden);
const currentId = () => (rows().find((r) => r.getAttribute("aria-current") === "true") || { dataset: {} }).dataset.id || null;
const pills = () => (els.filter.children || []).map((n) => ({ tag: n.tagName, text: deepText(n), node: n }));
const pill = (text) => (pills().find((p) => p.tag === "BUTTON" && p.text === text) || {}).node || null;
const bar = () => ({ bar: !document.getElementById("bulk-bar").hidden, dock: !els["list-dock"].hidden,
  answer: els["bulk-answer"].hidden ? null : deepText(els["bulk-answer"]),
  count: document.getElementById("bulk-count").hidden ? "" : deepText(document.getElementById("bulk-count")) });
const postsTo = (path) => posts.filter((p) => p.path === path);
const dotRead = (id) => {
  const r = rowOf(id);
  const dot = r && walk(r).find((n) => hasClass(n, "dot"));
  return dot ? hasClass(dot, "read") : null;
};
const ptr = (x, y) => ({ pointerId: 3, pointerType: "touch", isPrimary: true, button: 0, clientX: x, clientY: y });
// A document click on a row (the page's one delegate), as the browser sends it after a release.
function tap(id) {
  const r = rowOf(id);
  for (const fn of listeners.click || []) {
    fn({ preventDefault() {}, stopPropagation() {}, target: { closest: (s) => (s === ".row" ? r : null) } });
  }
}
// The release: the row's pointerup, then the document's (it bubbles there; a long press redraws the row it began on).
function release(node, p) {
  fire(node, "pointerup", p);
  for (const fn of listeners.pointerup || []) fn({ preventDefault() {}, target: node, ...p });
}
async function longPress(id, { dx = 0, dy = 0, ms = 500 } = {}) {
  const r = rowOf(id);
  if (!r) return false;
  fire(r, "pointerdown", ptr(100, 300));
  if (dx || dy) fire(r, "pointermove", ptr(100 + dx, 300 + dy));
  clock.advance(ms);
  await flush();
  const now = rowOf(id) || r;
  release(now, ptr(100 + dx, 300 + dy));
  tap(id);   // the click the release makes
  await flush();
  clock.advance(500);   // past any click swallow
  return true;
}
async function click(node) {
  fire(node, "click");
  await flush();
}
async function reload() {
  FakeEventSource.instances[0].message({ type: "change", kind: "item", key: "x", state: "needs-owner" });
  clock.advance(250);
  await flush();
}
function readMap() {
  try {
    return JSON.parse(store.dragonos_read || "{}");
  } catch (_) {
    return null;
  }
}

const cases = {};
const detail = {};

if (THROWS) {
  const rendered = Boolean(rowOf("P1")) && Boolean(rowOf("Q3"));
  await longPress("Q3");
  const sel = selected();
  await click(els["bulk-read"]);
  detail.throws = { rendered, sel, read: dotRead("Q3"), bar: bar(), errors };
  cases.read_storage_throws = rendered && sel.join() === "Q3" && detail.throws.read === true && !detail.throws.bar.bar
    && errors.length === 0;
  console.log(JSON.stringify({ cases, detail }));
  process.exit(0);
}

// -- a press that moves past 10 px is a scroll, not select mode ------------------------------------------------
{
  await longPress("P1", { dy: 12, ms: 600 });
  detail.moved = { marked: marked(), bar: bar(), posts: posts.length, card: cardShown() };
  cases.long_press_moved_is_not_select = detail.moved.marked === 0 && !detail.moved.bar.bar && detail.moved.bar.dock
    && detail.moved.posts === 0;
  if (cardShown()) await click(els["card-back"]);
}
// -- 500 ms still: select mode, that row selected, the dock gives way to the bulk bar -------------------------------
{
  const r = rowOf("P1");
  fire(r, "pointerdown", ptr(100, 300));
  clock.advance(499);
  await flush();
  const early = marked();
  clock.advance(1);
  await flush();
  release(rowOf("P1"), ptr(100, 300));
  tap("P1");   // the release's click: not a toggle
  await flush();
  clock.advance(500);
  const chosen = pills().find((p) => p.tag !== "BUTTON");
  detail.enter = { early, sel: selected(), marked: marked(), bar: bar(), card: cardShown(),
                   chosen: chosen ? chosen.text : null, pills: pills().map((p) => p.text) };
  cases.long_press_enters = early === 0 && detail.enter.sel.join() === "P1" && detail.enter.marked === rows().length
    && detail.enter.bar.bar && !detail.enter.bar.dock && !detail.enter.card && detail.enter.chosen === "1 chosen"
    && Boolean(pill("Cancel"));
}
// -- a kind pill selects every row of that kind in view ---------------------------------------------------------------
{
  const prs = pill("PRs 3");
  detail.kind = { pills: pills().map((p) => p.text) };
  if (prs) await click(prs);
  detail.kind.sel = selected();
  detail.kind.chosen = (pills().find((p) => p.tag !== "BUTTON") || {}).text;
  cases.select_kind = Boolean(prs) && detail.kind.sel.join() === "P1,P2,P3" && detail.kind.chosen === "3 chosen"
    && Boolean(pill("Deploys 2")) && Boolean(pill("Tasks 3"));
}
// -- 3 plain + 2 card-only: "Merge 3", the card-only line, only plain ids sent, held as a group with Undo -------------
{
  tap("C1");
  await flush();
  tap("C2");
  await flush();
  const before = bar();
  await click(els["bulk-answer"]);
  const sent = postsTo("/api/bulk");
  const body = sent.length ? sent[0].body : null;
  const strip = `${deepText(els["hold-line"])} · ${deepText(els["hold-count"])}`;
  detail.answer = { before, body, strip, stripHidden: Boolean(els["hold-strip"].hidden), sel: selected(),
                    rows: ["P1", "P2", "P3"].map((id) => Boolean(rowOf(id))) };
  const ids = body ? body.items.map((i) => i.id).sort().join() : "";
  const shape = body && body.items.every((i) => i.option_id === "merge" && i.updated === `u-${i.id}`
    && Object.keys(i).sort().join() === "id,option_id,updated");
  cases.bar_counts_card_only = before.answer === "Merge 3" && before.count === "2 card-only stay; open them one by one"
    && sent.length === 1 && body.action === "answer" && ids === "P1,P2,P3" && shape
    && strip === "Merge 3 · held 20 s" && !detail.answer.stripHidden && detail.answer.rows.every((x) => !x)
    && detail.answer.sel.join() === "C1,C2" && bar().bar;
  // fix round 1: with the strip and the bulk bar both up, the list column says so (desk.css lifts the strip over the bar)
  detail.lift = { during: els["list-screen"].dataset.select || null };
  cases.strip_above_bulk_bar = detail.lift.during === "on";
  await click(els["hold-undo"]);
  const undo = postsTo("/api/bulk").slice(1);
  detail.undo = { undo, rows: ["P1", "P2", "P3"].map((id) => Boolean(rowOf(id))), strip: Boolean(els["hold-strip"].hidden) };
  cases.bar_counts_card_only &&= undo.length === 1 && JSON.stringify(undo[0].body) === JSON.stringify({ action: "undo", group: "g1" })
    && detail.undo.rows.every(Boolean) && detail.undo.strip;
}
// -- Merge + Approve selected: no answer button (Later, Open, Read stay) ----------------------------------------------
{
  tap("P1");
  await flush();
  tap("AP");
  await flush();
  detail.mixed = { sel: selected(), bar: bar(), later: !els["bulk-later"].hidden, open: !els["bulk-open"].hidden,
                   read: !els["bulk-read"].hidden };
  cases.no_answer_button_when_labels_differ = detail.mixed.sel.join() === "AP,C1,C2,P1" && detail.mixed.bar.answer === null
    && detail.mixed.later && detail.mixed.open && detail.mixed.read;
}
// -- Later: the needs-you rows only; a quiet row is skipped and stays selected ----------------------------------------
{
  tap("Q1");
  await flush();
  const n0 = postsTo("/api/bulk").length;
  await click(els["bulk-later"]);
  const sent = postsTo("/api/bulk").slice(n0);
  const body = sent.length ? sent[0].body : null;
  detail.later = { body, sel: selected(), note: deepText(els["list-note"]), bar: bar() };
  cases.bulk_later_needs_only = sent.length === 1 && body.action === "later" && body.later === true
    && body.items.map((i) => i.id).sort().join() === "AP,C1,C2,P1"
    && body.items.every((i) => i.updated === `u-${i.id}`) && detail.later.sel.join() === "Q1" && bar().bar
    && !rowOf("Q1").dataset.missing && /1/.test(detail.later.note);
  later.clear();   // bring them back for the cases below
  await reload();
}
// -- Open walks the selection: the first, Back the next, Back after the last = the list, select mode off -----------------
{
  tap("Q2");
  await flush();
  const order = rows().map((r) => r.dataset.id).filter((id) => id === "Q1" || id === "Q2");   // the list's order
  await click(els["bulk-open"]);
  const first = { card: cardShown(), id: currentId() };
  await click(els["card-back"]);
  const second = { card: cardShown(), id: currentId() };
  await click(els["card-back"]);
  detail.walk = { order, first, second, card: cardShown(), marked: marked(), bar: bar() };
  cases.bulk_open_walks = order.length === 2 && first.card && first.id === order[0] && second.card
    && second.id === order[1] && !detail.walk.card
    && detail.walk.marked === 0 && !detail.walk.bar.bar && detail.walk.bar.dock;
}
// -- Read: this device's map {id: updated}; the glyph turns hollow; a change makes it unread ------------------------------
{
  const before = dotRead("Q3");
  await longPress("Q3");
  await click(els["bulk-read"]);
  const map = readMap();
  detail.read = { before, map, after: dotRead("Q3"), other: dotRead("Q1"), bar: bar(), marked: marked() };
  stamp.Q3 = "u-Q3-2";
  await reload();
  detail.read.changed = dotRead("Q3");
  cases.mark_read_hollow = before === false && map && map.Q3 === "u-Q3" && detail.read.after === true
    && detail.read.other === false && !detail.read.bar.bar && detail.read.marked === 0 && detail.read.changed === false;
}
// -- a heading's checkbox selects its group (the band's too); again unselects ---------------------------------------------
{
  await longPress("Q1");
  const section = (name) => walk(els["phone-list"]).find((n) => n.tagName === "SECTION"
    && walk(n).some((h) => h.tagName === "H2" && walk(h).some((s) => hasClass(s, "name") && deepText(s) === name)));
  const check = (name) => {
    const s = section(name);
    return s ? walk(s).find((n) => hasClass(n, "sel-group")) : null;
  };
  const pBox = check("P");
  if (pBox) await click(pBox);
  const group = selected();
  const again = check("P");
  if (again) await click(again);
  const off = selected();
  const band = check("Needs you");
  if (band) await click(band);
  detail.group = { group, off, band: selected(), pBox: Boolean(pBox), checked: pBox ? pBox.getAttribute("aria-checked") : null };
  cases.select_group = Boolean(pBox) && group.join() === "Q1,Q2" && off.join() === "" && Boolean(band)
    && detail.group.band.join() === "AP,C1,C2,P1,P2,P3";
  await click(pill("Cancel"));
}
// -- Cancel and Esc leave select mode -------------------------------------------------------------------------------------
{
  const offAfterGroup = { marked: marked(), bar: bar() };
  await longPress("P2");
  const on = bar().bar;
  await click(pill("Cancel"));
  const cancel = { marked: marked(), bar: bar() };
  await longPress("P2");
  const on2 = bar().bar;
  for (const fn of listeners.keydown || []) fn({ key: "Escape", target: { tagName: "BODY" }, preventDefault() {} });
  await flush();
  const esc = { marked: marked(), bar: bar() };
  detail.cancel = { offAfterGroup, on, cancel, on2, esc };
  cases.cancel_and_esc_exit = offAfterGroup.marked === 0 && on && cancel.marked === 0 && !cancel.bar.bar
    && cancel.bar.dock && on2 && esc.marked === 0 && !esc.bar.bar && esc.bar.dock && Boolean(pill("All projects"));
  cases.strip_above_bulk_bar &&= !els["list-screen"].dataset.select;   // off again once select mode ends
}
// -- fix round 1 (G5.5): the system Back leaves select mode; Cancel and Esc leave no stray history entry -------------
{
  const base = hist.at;   // every earlier exit popped its own entry
  await longPress("P3");
  const pushed = hist.at;
  globalThis.history.back();   // the system Back
  await flush();
  const back = { marked: marked(), bar: bar(), at: hist.at };
  detail.back = { base, pushed, back };
  cases.back_exits_select = base === 0 && pushed === 1 && back.marked === 0 && !back.bar.bar && back.bar.dock
    && back.at === 0 && Boolean(pill("All projects"));
  // Cancel pops the entry it pushed; the popstate that follows changes nothing, and select mode works again after
  await longPress("P3");
  const pushed2 = hist.at;
  await click(pill("Cancel"));
  await flush();
  const afterCancel = { at: hist.at, marked: marked(), bar: bar() };
  await longPress("P1");
  const again = { at: hist.at, sel: selected() };
  for (const fn of listeners.keydown || []) fn({ key: "Escape", target: { tagName: "BODY" }, preventDefault() {} });
  await flush();
  const afterEsc = { at: hist.at, marked: marked() };
  globalThis.history.back();   // nothing of ours left: a no-op at the first entry
  await flush();
  detail.history = { pushed2, afterCancel, again, afterEsc, final: { at: hist.at, marked: marked(), bar: bar() } };
  cases.cancel_pops_history = pushed2 === 1 && afterCancel.at === 0 && afterCancel.marked === 0 && !afterCancel.bar.bar
    && again.at === 1 && again.sel.join() === "P1" && afterEsc.at === 0 && afterEsc.marked === 0
    && detail.history.final.marked === 0 && detail.history.final.bar.dock;
}
// -- Back during the bulk Open walk: the walk ends with the list, select mode off, the entry gone ----------------------
{
  await longPress("Q1");
  tap("Q2");
  await flush();
  await click(els["bulk-open"]);
  const onCard = cardShown();
  globalThis.history.back();
  await flush();
  detail.walkBack = { onCard, card: cardShown(), marked: marked(), bar: bar(), at: hist.at };
  cases.back_ends_walk = onCard && !detail.walkBack.card && detail.walkBack.marked === 0 && !detail.walkBack.bar.bar
    && detail.walkBack.bar.dock && detail.walkBack.at === 0;
}
// -- re-review: a bulk Undo whose reply lists a changed item says "This changed" and reloads -------------------------
{
  await longPress("P1");
  tap("P2");
  await flush();
  await click(els["bulk-answer"]);
  answeredElsewhere.add("P2");
  const n0 = postsTo("/api/bulk").length;
  await click(els["hold-undo"]);
  await flush();
  detail.changed = { undo: postsTo("/api/bulk").slice(n0).map((p) => p.body.action), note: deepText(els["list-note"]),
                     noteHidden: Boolean(els["list-note"].hidden), p1: Boolean(rowOf("P1")), p2: Boolean(rowOf("P2")),
                     strip: Boolean(els["hold-strip"].hidden) };
  cases.bulk_undo_changed_says_so = detail.changed.undo.join() === "undo"
    && detail.changed.note === "This changed; open it to answer." && !detail.changed.noteHidden
    && detail.changed.p1 && !detail.changed.p2 && detail.changed.strip;
  if (bar().bar) await click(pill("Cancel"));   // leave select mode for the cases below
  answeredElsewhere.clear();
  doneIds.clear();   // P2 back for the cases below
  await reload();
}
// -- the touch fallback: a long press's swallow ends at the row's own touchend (a touch never reaches the document
// once its row is redrawn), so the next tap after the 400 ms window counts --------------------------------------------
{
  delete globalThis.PointerEvent;
  await reload();   // rows re-attach with touch listeners
  const r = rowOf("P2");
  const t = { clientX: 100, clientY: 300 };
  fire(r, "touchstart", { touches: [t], changedTouches: [t] });
  clock.advance(500);
  await flush();
  const on = bar().bar;
  fire(r, "touchend", { touches: [], changedTouches: [t] });   // the old row; nothing reaches the document
  tap("P2");   // the release's click: swallowed
  await flush();
  const kept = selected().join();
  clock.advance(401);
  tap("P1");   // a real tap: toggles
  await flush();
  detail.touch = { on, kept, sel: selected() };
  cases.touch_long_press_release = on && kept === "P2" && detail.touch.sel.join() === "P1,P2";
  await click(pill("Cancel"));
}
await flush();
cases.no_unhandled_errors = errors.length === 0;
detail.errors = errors;
console.log(JSON.stringify({ cases, detail }));
process.exit(0);
