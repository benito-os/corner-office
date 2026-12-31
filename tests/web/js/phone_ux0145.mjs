// v0.14.5: the phone's live pill, one-tap row actions, the notices fold and the edge guard (desk.js "v0.14.5").
// A notice (a flag whose one option is a recommended "Seen", not major, not card-only) folds under the decisions and
// is not counted in "need you"; "Seen all N" sends one bulk hold. A row a swipe may answer (and not major) carries a
// real "row-act" button that sends the same held answer; card-only rows say "confirm on the card", laptop rows
// "suggested: <label>". A swipe that starts within 24 px of a screen edge is ignored (Android Back). The pill says
// Live / Reconnecting / Offline from the stream and the loads, and a tap reloads.
// Usage: node phone_ux0145.mjs <path to desk.js>. Prints one JSON line {cases: {...}, detail: {...}}.
import { pathToFileURL } from "node:url";
import { FakeEventSource, deepText, fakeDocument, fire, installFakeWeb, settle, walk } from "./fakeweb.mjs";

const errors = [];
process.on("unhandledRejection", (e) => errors.push(String(e && e.stack || e)));

const { clock } = installFakeWeb();
const { els } = fakeDocument();
globalThis.document.documentElement = { dataset: { mode: "phone" } };
globalThis.localStorage = { getItem: () => null, setItem: () => {}, removeItem: () => {} };
globalThis.scrollTo = () => {};
globalThis.innerWidth = 448;
globalThis.PointerEvent = class {};
globalThis.matchMedia = () => ({ matches: false, addEventListener() {}, addListener() {} });
let online = true;
Object.defineProperty(globalThis, "navigator", { configurable: true, get: () => ({ onLine: online }) });
const ce = globalThis.document.createElement;
globalThis.document.createElement = (tag) => { const e = ce(tag); e.style = {}; return e; };

const REC = [{ id: "merge", label: "Merge", recommended: true }, { id: "close", label: "Close", recommended: false }];
const SEEN = [{ id: "seen", label: "Seen", recommended: true }];
const state = {};
function mk(id, { kind = "pr", cardOnly = false, source = "github", major = false, options = REC, updated } = {}) {
  return () => ({
    id, title: id, kind, state: state[id] || "needs-owner", project: "p", source, body: "", needs_you: !state[id],
    major, options, updated: updated || `2026-11-14T1${id.length}:00:00Z`, created: "2026-11-07T08:00:00Z", extra: {},
    card: { question: `Q ${id}`, why: "", options, details: "", face_details: false, rough: false, by: "parser",
            card_only: cardOnly,
            meta: { project: "P", kind, source_label: source, age: "", updated: "2026-11-14T10:00:00Z",
                    created: "2026-11-07T08:00:00Z", major, series: false } },
  });
}
const ITEMS = [mk("A"), mk("CO", { cardOnly: true }), mk("LP", { source: "laptop" }), mk("MJ", { kind: "flag", major: true, options: SEEN }),
  mk("N1", { kind: "flag", options: SEEN }), mk("N2", { kind: "flag", options: SEEN }), mk("E1")];
const posts = [];
let failLoads = false;
let groups = 0;
const resp = (status, body) => ({ status, ok: status >= 200 && status < 300, json: async () => body });
globalThis.fetch = async (path, opts = {}) => {
  if (opts.method === "POST") {
    const body = opts.body ? JSON.parse(opts.body) : null;
    if (path === "/api/hello") return resp(200, { device: "phone", kind: "phone", mode: "phone" });
    posts.push({ path, body });
    if (path === "/api/bulk") {
      if (body.action === "undo") return resp(200, { undone: ["N1", "N2"], late: [], changed: [] });
      const group = `g${++groups}`;
      return resp(200, { group, ms: 20000, results: body.items.map((it) => ({ id: it.id, ok: true })) });
    }
    const m = path.match(/^\/api\/items\/([^/]+)\/(answer|undo)$/);
    if (m && m[2] === "answer") return resp(202, { held: { id: m[1], label: "Merge", ms: 20000, group: "" } });
    if (m) return resp(200, { undone: m[1] });
    return resp(404, { error: "not found" });
  }
  if (failLoads) throw new TypeError("Failed to fetch");
  if (path === "/api/items") return resp(200, ITEMS.map((f) => f()));
  const fixed = {
    "/api/status": { store: "/s", counts: {}, errors: [], ledger: [], version: "0.14.5" },
    "/api/projects": [{ slug: "p", name: "P", host: "vps" }],
    "/api/brief": { date: null, text: "" },
    "/api/orchestrator": { enabled: false, state: "off" },
  };
  return fixed[path] ? resp(200, fixed[path]) : resp(404, { error: "not found" });
};

await import(pathToFileURL(process.argv[2]).href);
for (let i = 0; i < 6; i++) await settle();
FakeEventSource.instances[0].open();
for (let i = 0; i < 3; i++) await settle();

const hasClass = (n, c) => String(n.className || "").split(/\s+/).includes(c);
const flush = async (n = 6) => { for (let i = 0; i < n; i++) await settle(); };
const list = () => els["phone-list"];
const find = (cls, root = list()) => walk(root).find((n) => hasClass(n, cls)) || null;
const rowOf = (id) => walk(list()).find((n) => hasClass(n, "row") && n.dataset.id === id) || null;
const liOf = (id) => walk(list()).find((n) => n.tagName === "LI"
  && (n.children || []).some((c) => hasClass(c, "row") && c.dataset.id === id)) || null;
const actOf = (id) => { const li = liOf(id); return li ? (li.children || []).find((c) => hasClass(c, "row-act")) || null : null; };
const chipOf = (id) => { const r = rowOf(id); return r ? (r.children || []).find((c) => hasClass(c, "chip")) || null : null; };
const bandIds = () => { const b = find("needs-band"); const o = b && (b.children || []).find((c) => hasClass(c, "rows"));
  return o ? walk(o).filter((n) => hasClass(n, "row")).map((n) => n.dataset.id) : []; };
const pill = () => ({ state: els["live-pill"].dataset.state, text: deepText(els["live-pill-text"]),
  hidden: Boolean(els["live-pill"].hidden), link: globalThis.document.documentElement.dataset.link });
const postsTo = (p) => posts.filter((x) => x.path === p);
const reload = async () => {
  FakeEventSource.instances.at(-1).message({ type: "change", kind: "item", key: "x", state: "needs-owner" });
  clock.advance(250);
  await flush();
};

const cases = {};
const detail = {};

// -- the pill: live, counting seconds since the box was last heard ------------------------------------------------
{
  const a = pill();
  clock.advance(5000);
  const b = pill();
  detail.live = { a, b };
  cases.pill_live = !a.hidden && a.state === "live" && a.link === "live" && /^Live · checked \d+ s ago$/.test(a.text)
    && b.text === "Live · checked 5 s ago";
}
// -- the notices fold and the counts ---------------------------------------------------------------------------------
{
  const band = find("needs-band");
  const heading = band ? deepText((band.children || [])[0]) : "";
  const fold = find("notices");
  const peek = fold ? deepText(fold) : "";
  detail.fold = { band: bandIds(), heading, peek, status: deepText(els["phone-status"]) };
  // A, CO, LP, MJ (a major flag never folds), E1 are decisions; N1, N2 are notices (not in the count)
  cases.notices_fold = JSON.stringify(detail.fold.band.sort()) === JSON.stringify(["A", "CO", "E1", "LP", "MJ"])
    && heading === "Needs you5" && fold !== null && peek.includes("Notices2") && peek.includes("Seen all 2")
    && !rowOf("N1");
  cases.notices_not_counted = detail.fold.status.startsWith("5 need you · 2 notices");
  // open the fold: each notice is a row with its own "Seen"
  fire(find("notices-toggle"), "click");
  await flush();
  detail.open = { n1: Boolean(rowOf("N1")), act: actOf("N1") ? deepText(actOf("N1")) : null };
  cases.notices_open_rows = detail.open.n1 && detail.open.act === "Seen";
}
// -- one-tap buttons only where a swipe may answer, never card-only or major -------------------------------------------
{
  detail.acts = Object.fromEntries(["A", "CO", "LP", "MJ"].map((id) => [id, actOf(id) ? deepText(actOf(id)) : null]));
  detail.chips = { CO: chipOf("CO") && deepText(chipOf("CO")), LP: chipOf("LP") && deepText(chipOf("LP")),
                   A: chipOf("A") && chipOf("A").className };
  cases.row_act_only_eligible = detail.acts.A === "Merge" && detail.acts.CO === null && detail.acts.LP === null
    && detail.acts.MJ === null && detail.chips.CO === "confirm on the card" && detail.chips.LP === "suggested: Merge"
    && hasClass(chipOf("A"), "ghost");
}
// -- a tap on the button holds the recommended answer (no card), Undo brings the row back ------------------------------
{
  fire(actOf("A"), "click", { stopPropagation() {} });
  await flush();
  const sent = postsTo("/api/items/A/answer");
  detail.tap = { sent, row: Boolean(rowOf("A")), line: deepText(els["hold-line"]), strip: Boolean(els["hold-strip"].hidden),
                 card: !els["card-screen"].hidden && Boolean(els["list-screen"].hidden) };
  fire(els["hold-undo"], "click");
  await flush();
  detail.tap.undo = postsTo("/api/items/A/undo").length;
  detail.tap.back = Boolean(rowOf("A"));
  cases.row_act_holds_and_undo = sent.length === 1 && sent[0].body.hold === true && sent[0].body.option_id === "merge"
    && !detail.tap.row && detail.tap.line === "Merge · Q A" && !detail.tap.strip && !detail.tap.card
    && detail.tap.undo === 1 && detail.tap.back;
}
// -- "Seen all": one bulk hold of the notices --------------------------------------------------------------------------
{
  fire(find("notices-all"), "click");
  await flush();
  const sent = postsTo("/api/bulk");
  const body = sent.length ? sent[0].body : null;
  detail.seenAll = { body, line: deepText(els["hold-line"]), n1: Boolean(rowOf("N1")) };
  cases.seen_all_bulk = sent.length === 1 && body.action === "answer"
    && body.items.map((i) => `${i.id}:${i.option_id}`).sort().join() === "N1:seen,N2:seen"
    && detail.seenAll.line.startsWith("Seen 2") && !detail.seenAll.n1;
  fire(els["hold-undo"], "click");
  await flush();
}
// -- a swipe that starts at the screen edge is the system's, never a row's ---------------------------------------------
{
  const swipe = (id, x0) => {
    const r = rowOf(id);
    const ptr = (x) => ({ pointerId: 7, pointerType: "touch", isPrimary: true, button: 0, clientX: x, clientY: 300 });
    fire(r, "pointerdown", ptr(x0));
    for (let k = 1; k <= 4; k++) fire(r, "pointermove", ptr(x0 + (150 * k) / 4));
    fire(r, "pointerup", ptr(x0 + 150));
  };
  swipe("E1", 10);
  await flush();
  const edge = postsTo("/api/items/E1/answer").length;
  swipe("E1", 100);
  await flush();
  detail.edge = { edge, inside: postsTo("/api/items/E1/answer").length };
  cases.edge_swipe_ignored = edge === 0 && detail.edge.inside === 1;
  fire(els["hold-undo"], "click");
  await flush();
}
// -- the stream drops: Reconnecting after 1.5 s, the list washed; Offline after 40 s; back: Live ------------------------
{
  FakeEventSource.instances.at(-1).error(false);
  clock.advance(2000);
  await flush();
  const rec = pill();
  clock.advance(40000);   // v0.14.6: Offline after 40 s (was 20 s)
  await flush();
  const off = pill();
  fire(find("notices-toggle"), "click");   // any redraw: the buttons drawn while Offline are off
  await flush();
  const actOff = actOf("E1") ? actOf("E1").disabled : null;
  FakeEventSource.instances.at(-1).open();
  await flush();
  clock.advance(1000);
  const back = pill();
  detail.down = { rec, off, actOff, back };
  cases.pill_reconnecting_offline = rec.state === "reconnecting" && rec.link === "reconnecting"
    && /^Reconnecting… · last sync \d\d:\d\d$/.test(rec.text)
    && off.state === "offline" && /^Offline · last sync \d\d:\d\d$/.test(off.text) && actOff === true
    && back.state === "live";
}
// -- the pill's tap reloads; a failed load reads Offline, the next good tap says so ---------------------------------------------------------------
{
  failLoads = true;
  fire(els["live-pill"], "click");
  await flush(12);
  const off = pill();
  failLoads = false;
  fire(els["live-pill"], "click");
  await flush(12);
  const after = pill();
  detail.tap2 = { off, after };
  cases.pill_tap_refreshes = off.state === "offline" && after.state === "live" && after.text === "Updated just now";
}
// -- the foot line names the build -------------------------------------------------------------------------------------
cases.foot_names_build = deepText(els["foot-status"]).startsWith("DragonOS 0.14.5 · ");
detail.foot = deepText(els["foot-status"]);
// -- review 0.14.5: an empty list (no session view: /api/sessions 404s here) draws "Nothing needs you", no throw ------
{
  ITEMS.length = 0;
  await reload();
  await flush();
  detail.empty = { text: deepText(list()), state: pill().state };
  cases.empty_list_draws = /Nothing needs you/.test(detail.empty.text) && detail.empty.state === "live";
}
await flush();
cases.no_unhandled_errors = errors.length === 0;
detail.errors = errors;
console.log(JSON.stringify({ cases, detail }));
process.exit(0);
