// DragonOS desk. Builds every node with textContent; store text is never parsed as HTML.
// An ES module: the page hellos, then follows /api/events; change frames reload the lists.
// Plan 5c: the needs-you list, the project filter and the card panel (filled by card.js), the brief rendered
// by brief.js, Proposals / Flow / Projects as secondary lists, one quiet status line in the header.
// The phone (Task 9) is one screen at a time: the list (cards grouped by project), the card full screen
// (the same panel slots under a back bar) and the brief; its status is one quiet line.
import { fetchWithTimeout, hello, openStream, post, setHello, whileRestarting } from "./client.js";
import { ageText, fillCard, fillPlacement, fmtAge, renderRow, roleWord } from "./card.js";
import { renderBrief } from "./brief.js";
import { renderLive, startLiveStrip } from "./live.js";
import { plannerOn, renderPlanner, renderStatusFilter, statusFilterFn } from "./planner.js";
import { createThread, gateCard, gateDetails, newSessionSheet, openThread, renderSessions, runCommandSheet,
  sessionFromHash, sessionNeedsRows, setThreadOpener, taskModeChips } from "./sessions.js";

const $ = (id) => document.getElementById(id);
// boot.js marks the view: desk or phone (the same bands, laid out for a phone); embed=tv is the desk shown
// inside the TV page (regular layout).
const VIEW = document.documentElement?.dataset?.mode === "phone" ? "phone" : "desk";
const PHONE = VIEW === "phone";
const EMBED = document.documentElement?.dataset?.embed === "tv";
const EMBED_RELOAD_MS = 10000;
const FLOW_STATES = new Set(["open", "needs-owner", "in-progress", "blocked"]);
const CLOSED = new Set(["done", "dropped"]);

function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") node.className = v;
    else node.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children) {
    if (c === null || c === undefined || c === "") continue;
    node.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return node;
}

function empty(text, cmd) {
  return el("p", { class: "empty" }, text, " ", el("code", null, cmd), " fills it.");
}

// The device token: ?token= once (kept in localStorage, then stripped from the address bar), else the
// stored one. The embedded desk has none: its cookie is the TV's session.
const TOKEN_KEY = "dragonos_token";

function deviceToken() {
  let token = "";
  try {
    const url = new URL(location.href);
    token = url.searchParams.get("token") || "";
    if (token) {
      url.searchParams.delete("token");
      history.replaceState(null, "", url.pathname + url.search + url.hash);
    }
  } catch (_) { /* no address bar to read (or to strip) */ }
  try {
    if (token) localStorage.setItem(TOKEN_KEY, token);
    else token = localStorage.getItem(TOKEN_KEY) || "";
  } catch (_) { /* storage off: this load keeps the token in memory only */ }
  return token;
}

let rehello = null;  // one re-hello shared by the GETs that met the same 401

function helloAgain() {
  if (!rehello) rehello = hello().catch(() => null).finally(() => { rehello = null; });
  return rehello;
}

// A GET; a 401 (the session is gone, e.g. serve restarted) re-hellos once and retries once. v0.14.4: it gives up
// after client.js's GET_TIMEOUT_MS (a TimeoutError) instead of hanging on a dead link. v0.14.6: a 502/503 from the
// proxy while the box restarts is retried quietly (client.js whileRestarting); a 401 that a re-hello cannot fix (the
// device was revoked, or this browser lost its token) is an AuthError, worded as such, never "can't reach".
async function getJSON(url) {
  const get = () => whileRestarting(() => fetchWithTimeout(url, { cache: "no-store" }));
  let r = await get();
  if (r.status === 401 && !EMBED) {
    const again = await helloAgain();
    if (again && again.status === 200) r = await get();
    else if (again && (again.status === 401 || again.status === 403)) {
      const e = new Error("this device is signed out");
      e.name = "AuthError";
      throw e;
    }
  }
  if (!r.ok) {
    const e = new Error(`${url}: ${r.status}`);
    e.status = r.status;
    throw e;
  }
  return r.json();
}

let items = [];
let current = null;
let chosen = null;
let projectHosts = {};
let projectList = [];     // /api/projects, in its order (the filter pills follow it)
let filterSlug = null;    // the project filter: null = all projects
let plannerView = null;   // v0.18.0: the last /api/planner answer (null: off, or never read)
let plannerError = "";    // v0.18.0: the last Pause/Resume failure, shown in the planner fold until the next press
let statusMode = "all";   // v0.18.0: the Items status filter (planner.js STATUS_FILTERS); "all" while the planner is off
let panelDirty = false;   // a change frame named the open item (C13: redraw it on the next load if untouched)
let answered = null;      // {id, text, cls}: the last answer's result line, kept across redraws of that item
let lastStatus = null;    // the last /api/status and /api/orchestrator, for the phone's status line
let lastOrch = null;

async function load() {
  const [status, projects, all, brief, orch] = await Promise.all([
    getJSON("/api/status"), getJSON("/api/projects"), getJSON("/api/items"),
    getJSON("/api/brief"), getJSON("/api/orchestrator"),
  ]);
  // v0.18.0: the planner is read only when /api/status says it is on (phone and desk; the TV's embedded desk never
  // reads it). A failed read keeps the last answer, so the status filter's choice survives a blip.
  if (EMBED || !status || status.planner !== true) plannerView = null;
  else plannerView = await getJSON("/api/planner").catch(() => plannerView);
  items = all;
  pruneSelection();   // v0.12.2 G5: rows gone (or held) leave the selection
  projectList = projects;
  projectHosts = Object.fromEntries(projects.map((p) => [p.slug, p.host]));
  keepPlace(() => {   // v0.14.4: a refile burst redraws the list without moving it under the owner's thumb
    renderOrchestrator(orch);
    showBrief(brief, orch);
    renderStatus(status);
    checkVersion(status);
    renderProjects(projects);
    renderPlannerView();
    renderFilter();
    renderLists();
  });
  if (PHONE) loadSessions().catch(() => {});   // v0.13.0 G6: the Sessions group and its Needs-you rows
  adoptHold();   // v0.12.2 G4.5: a reload inside a window shows this device's strip again
  if (panelDirty) {
    panelDirty = false;
    refreshOpenPanel();
  }
  loaded();
}

// v0.14.4: a redraw keeps the row the owner was looking at where it was on screen (the first row in view, by its
// data-id), else the scroll offset. Only on the phone's list, and only once it is scrolled (at the top, new rows may
// push in from above as before).
function keepPlace(draw) {
  let y = 0;
  try { y = window.scrollY || 0; } catch (_) { y = 0; }
  if (!PHONE || screenNow !== "list" || y <= 0) {
    draw();
    return;
  }
  let id = null;
  let top = 0;
  try {
    const rows = [...$("phone-list").querySelectorAll("[data-id]")];
    const first = rows.find((r) => r.getBoundingClientRect().bottom > 120);
    if (first) { id = first.dataset.id; top = first.getBoundingClientRect().top; }
  } catch (_) { id = null; }
  draw();
  try {
    const again = id && [...$("phone-list").querySelectorAll("[data-id]")].find((r) => r.dataset.id === id);
    if (again) window.scrollBy(0, again.getBoundingClientRect().top - top);
    else if ((window.scrollY || 0) !== y) window.scrollTo(0, y);
  } catch (_) { /* no layout here */ }
}

// -- connection (v0.14.4) ------------------------------------------------------------------------------------------
// One small line over the page says what the page itself knows about the link: "Loading…" before the first list,
// "Can't reach the box" with Retry when a load failed (never a false "Nothing needs you"), "Reconnecting…" while the
// event stream is down. It goes once a load succeeds and the stream is up.
let listKnown = false;     // a load() has succeeded at least once
let loadFailed = false;    // the last load() failed
let loadErr = "";
let loadAuth = false;      // v0.14.6: the last load failed on a 401 a re-hello could not fix
let streamDownSince = null;
let stream = null;         // openStream's handle (poke on resume)
let connTimer = null;
const RECONNECT_SHOW_MS = 1500;   // a blip shorter than this shows nothing
// v0.14.5: the phone's live pill. "Checked" = the last time the page heard the box (a good load, a frame or the
// keepalive), never older than about 15 s while the stream is up; 40 s of a down stream reads Offline (v0.14.6: was
// 20 s; a deploy keeps the box down about 15 s and the stream is back about 2 s later, so a deploy reads
// "Reconnecting…", never Offline).
const OFFLINE_AFTER_MS = 40000;
// v0.14.6: a load that fails within this long of the page last hearing the box (a restart, a blip) is retried quietly
// every SOFT_RETRY_MS: the pill says Reconnecting…, no "Can't reach the box" line. A failure past it shows as before.
const SOFT_GRACE_MS = 40000;
const SOFT_RETRY_MS = 3000;
let softFail = false;     // the last automatic load failed inside the grace (quiet retry pending)
let softSince = 0;        // review 0.14.6 I-1: when the quiet failures began (they end SOFT_GRACE_MS later)
let softTimer = null;
// v0.14.6: the build this page runs = the version /api/status named on the page's first good load (the page and its
// modules are fetched fresh, no-cache + ETag, on every open). A later load naming another version shows #update-bar.
let pageVersion = "";
let newerVersion = "";
let updating = false;
const SW_UPDATE_WAIT_MS = 4000;   // Reload waits this long at most for a new service worker to take over
const SILENT_MS = 25000;    // an open stream unheard this long (keepalive 15 s) reads Reconnecting
let lastSyncAt = 0;       // Date.now() of the last good load()
let refreshing = false;   // the pill's own refresh is running
let flashUntil = 0;       // "Updated just now" shows until then
let liveCtl = null;       // live.js's handle ({ refresh })
let liveView = null;      // the last /api/live-sessions answer
let liveAt = 0;           // when it was read (0 = the last read failed)
let glanceOpen = false;   // the Sessions panel (kept while the page lives)
let noticesOpen = false;  // the Notices fold
const EDGE_PX = 24;       // Android's back-gesture zone: a row swipe never starts there
const PTR_FIRE_PX = 96;   // pull to refresh fires past this

function netText(err) {
  const msg = err && err.message ? String(err.message) : "";
  if (err && err.name === "TimeoutError") return "no answer from the box";
  if (err && err.name === "AuthError") return "this device is signed out: open its pairing link again";
  if (!msg || /failed to fetch|networkerror|load failed|network request failed/i.test(msg)) return "can't reach the box";
  return msg;
}

function connLine() {
  let line = document.getElementById("conn-line");
  if (line) return line;
  line = el("div", { class: "conn-line", id: "conn-line", role: "status", hidden: true },
    el("span", { class: "conn-text", id: "conn-text" }),
    el("button", { type: "button", class: "conn-retry", id: "conn-retry", hidden: true }, "Retry"));
  document.body.append(line);
  line.querySelector("#conn-retry").addEventListener("click", retryNow);
  return line;
}

function renderConn() {
  if (EMBED) return;
  const line = connLine();
  let text = "";
  let retry = false;
  const down = streamDownSince !== null && Date.now() - streamDownSince >= RECONNECT_SHOW_MS;
  if (loadFailed && loadAuth) {   // v0.14.6: the box answered, it does not know this device
    text = "This device is signed out (revoked, or this browser lost its pairing). Open its pairing link again.";
    retry = true;
  } else if (loadFailed) {
    text = listKnown ? `Can't reach the box (${loadErr}). The list may be out of date.`
      : `Can't reach the box (${loadErr}). Check Tailscale is on, then retry.`;
    retry = true;
  } else if (!listKnown) {
    text = "Loading…";
  } else if (down) {
    text = "Reconnecting…";
  }
  line.querySelector("#conn-text").textContent = text;
  line.querySelector("#conn-retry").hidden = !retry;
  line.hidden = !text;
  line.className = `conn-line${loadFailed ? " failed" : ""}`;
  if (PHONE && text === "Reconnecting…") line.hidden = true;   // 0.14.5: the live pill says it
  if (PHONE) { renderListTalk(); renderPill(); }
}

function loaded() {
  const first = !listKnown;
  listKnown = true;
  lastSyncAt = Date.now();
  loadFailed = false;
  loadErr = "";
  softFail = false;
  softSince = 0;
  loadAuth = false;
  if (softTimer !== null) clearTimeout(softTimer);
  softTimer = null;
  if (autoTimer !== null) clearTimeout(autoTimer);
  autoTimer = null;
  autoWait = AUTO_RETRY_MIN_MS;
  renderConn();
  if (first && !EMBED) {
    firstLoaded = true;
    openFromHash();   // a push tap's #item=<id>, also when the first load only worked on a retry
  }
}

// review 0.14.4: a failed load retries by itself (5 s, doubling to 30 s) while the page is in front, so a phone that
// woke before its tailnet path was ready recovers without a tap.
const AUTO_RETRY_MIN_MS = 5000;
const AUTO_RETRY_MAX_MS = 30000;
let autoTimer = null;
let autoWait = AUTO_RETRY_MIN_MS;

function loadError(err) {
  loadFailed = true;
  loadErr = netText(err);
  loadAuth = Boolean(err && err.name === "AuthError");
  renderConn();
  if (EMBED || autoTimer !== null) return;
  const wait = autoWait;
  autoWait = Math.min(autoWait * 2, AUTO_RETRY_MAX_MS);
  autoTimer = setTimeout(() => {
    autoTimer = null;
    let hidden = false;
    try { hidden = document.visibilityState === "hidden"; } catch (_) { hidden = false; }
    if (loadFailed && !hidden) retryNow();   // hidden: resume() reloads when it comes back
  }, wait);
}

// v0.14.6: an automatic load (resume, the stream back) that failed: quiet while the box was heard lately (the pill
// reads Reconnecting… and the load runs again in SOFT_RETRY_MS), else the visible loadError. A tap (Retry, the pill,
// a pull) always uses loadError: an asked-for refresh says what happened.
function heardAt() {
  return Math.max(lastSyncAt, (stream && stream.heard) || 0);
}

// Only a link failure is quiet (no network, a timeout, the proxy's 502/503); a desk error (a 500, a render bug) or a
// sign-out shows at once, and the quiet stretch ends SOFT_GRACE_MS after its first failure whatever the stream says.
function linkFailure(err) {
  return Boolean(err) && (err.name === "TypeError" || err.name === "TimeoutError" || err.status === 502
    || err.status === 503);
}

function softLoadError(err) {
  const now = Date.now();
  if (EMBED || !listKnown || loadFailed || !linkFailure(err) || now - heardAt() >= SOFT_GRACE_MS
      || (softSince && now - softSince >= SOFT_GRACE_MS)) {
    softFail = false;
    softSince = 0;
    loadError(err);
    return;
  }
  if (!softSince) softSince = now;
  softFail = true;
  renderConn();
  if (softTimer !== null) return;
  softTimer = setTimeout(() => {
    softTimer = null;
    if (!softFail) return;
    let hidden = false;
    try { hidden = document.visibilityState === "hidden"; } catch (_) { hidden = false; }
    if (hidden) return;   // resume() reloads when the page comes back
    if (stream) stream.poke();
    load().catch(softLoadError);
  }, SOFT_RETRY_MS);
}

let retrying = null;
function retryNow() {
  if (retrying) return retrying;
  const btn = document.getElementById("conn-retry");
  if (btn) { btn.disabled = true; btn.textContent = "Retrying…"; }
  retrying = (async () => {
    try {
      if (!listKnown || loadFailed) await helloAgain();
      if (stream) stream.poke();
      await load();
    } catch (err) {
      loadError(err);
    } finally {
      retrying = null;
      if (btn) { btn.disabled = false; btn.textContent = "Retry"; }
    }
  })();
  return retrying;
}

// The page came back (to the front, out of the back/forward cache, or the network returned): read the lists again
// and reopen the stream when it is down or has been quiet too long. Bursts (visibility + focus + pageshow) count once.
let resumeTimer = null;
function resume() {
  if (EMBED) return;
  try { if (document.visibilityState === "hidden") return; } catch (_) { /* no document state: go on */ }
  if (resumeTimer !== null) return;
  resumeTimer = setTimeout(() => {
    resumeTimer = null;
    if (stream) stream.poke();
    load().catch(softLoadError);
  }, 250);
}

// v0.13.0 G6 (Task 18): the phone's Sessions group (GET /api/sessions) and the session cards that wait on the
// owner (GET /api/sessions?needs=owner). A record or home-change card is raised with no state frame, so the
// page also re-reads both on every session change frame, on focus and with each load().
let sessionsView = null;
let sessionNeeds = [];
let sessionsGen = 0;

async function loadSessions() {
  const gen = ++sessionsGen;
  const [view, needs] = await Promise.all([getJSON("/api/sessions"), getJSON("/api/sessions?needs=owner")]);
  if (gen !== sessionsGen) return;   // a newer read is on its way
  sessionsView = view;
  sessionNeeds = Array.isArray(needs) ? needs : [];
  if (PHONE) { renderPhoneList(); renderPhoneStatus(); }   // the header count follows the sessions that came in
}

function openSessionEntry(entry) {
  if (entry.sid) openThread(entry.sid);
  else {
    const item = items.find((i) => i.id === (entry.item_id || entry.ref));
    if (item) openPanel(item);
  }
}

async function answerSession(entry, body) {
  try {
    const { status } = await post(`/api/sessions/${encodeURIComponent(entry.sid)}/reply`, body);
    if (status >= 200 && status < 300) await loadSessions();
    else openThread(entry.sid);   // refused (stale, needs a confirm): the thread has the full card
  } catch (_) { openThread(entry.sid); }
}

// v0.13.0 G6 (Task 19): the phone's thread screen and new-session sheet (sessions.js builds both). A row tap, the
// #session=<sid> link and a refused inline answer open the thread; Back unwatches, clears the hash and goes back to
// the list. Thread frames and session change frames go to it (onFrame); a reconnect replays what it missed.
let thread = null;

function threadBack() {
  showScreen("list");
  if (sessionFromHash(globalThis.location?.hash)) {
    try {
      history.replaceState(null, "", location.pathname + location.search);
    } catch (_) { /* no history: the hash stays */ }
  }
  loadSessions().catch(() => {});
}

function setupThread() {
  thread = createThread($("thread-screen"), {
    getJSON, post, sha256: sha256Hex, recognition: () => Recognition, onBack: threadBack,
    changed: () => { loadSessions().catch(() => {}); },
    onTask: () => { load().catch(() => {}); },
  });
  // H7: a tap on the scrim (the layer itself, not the sheet) cancels
  $("session-sheet").addEventListener("click", (ev) => { if (ev.target === $("session-sheet")) closeSheet(); });
  setThreadOpener((sid, opts) => {
    closeSheet();
    screenSwitch = screenNow !== "list";   // v0.14.4: card -> thread keeps the one history entry
    try {
      if (current) closePanel();
    } finally {
      screenSwitch = false;
    }
    showScreen("thread");
    thread.open(sid, opts).catch(() => {});
  });
}

// H7: the list under a thread or the new-session sheet is inert (no focus, no taps, hidden from readers)
let sheetOpen = false;
let screenNow = "list";
function syncListInert() {
  const list = $("list-screen");
  const on = sheetOpen || screenNow === "thread";
  list.inert = on;
  if (on) list.setAttribute("aria-hidden", "true");
  else list.removeAttribute("aria-hidden");
}

function openSheet() {
  const box = $("session-sheet");
  box.replaceChildren(newSessionSheet({ status: lastStatus, projects: projectList, sessions: sessionsView }, {
    post,
    onStarted: (sid, opts) => {
      closeSheet();
      loadSessions().catch(() => {});
      openThread(sid, opts);   // the compose bar takes the focus; no turn runs before the first message
    },
    onCancel: closeSheet,
  }));
  box.hidden = false;
  sheetOpen = true;
  syncListInert();
}

// hook v3 H-R1: "Run a command" is offered when the status names a laptop to run it on (owner_command)
const canRunCommand = () => Boolean(lastStatus && lastStatus.owner_command && lastStatus.owner_command.laptop_root);

function openRunSheet() {
  if (!canRunCommand()) return;
  const box = $("session-sheet");
  box.replaceChildren(runCommandSheet({ status: lastStatus, projects: projectList, sessions: sessionsView }, {
    post,
    onSent: (sid) => {
      closeSheet();
      loadSessions().catch(() => {});
      if (PHONE) openThread(sid, {});
    },
    onCancel: closeSheet,
  }));
  box.hidden = false;
  sheetOpen = true;
  syncListInert();
}

function closeSheet() {
  const box = $("session-sheet");
  box.hidden = true;
  box.replaceChildren();
  sheetOpen = false;
  syncListInert();
}

const needsYou = (i) => Boolean(i.needs_you) && !CLOSED.has(i.state);

// v0.13.1 H7: one count for the header, the brief strip and the band heading: the items that wait on the owner
// plus the session cards that wait (a card whose item is already in the list is the same row, counted once).
// v0.14.5: notices (isNotice) are not counted; `all` counts them too (select mode's flat band).
function needsCount(list, sNeeds, { all = false } = {}) {
  const waiting = list.filter((i) => needsYou(i) && (all || !isNotice(i)));
  const ids = new Set(waiting.map((i) => i.id));
  return waiting.length + (sNeeds || []).filter((e) => !(e.item_id && ids.has(e.item_id))).length;
}
const headerNeeds = () => (PHONE ? needsCount(phoneView().needs, sessionNeeds)
  : items.filter((i) => needsYou(i) && !isNotice(i)).length);
const headerNotices = () => (PHONE ? phoneView().needs : items).filter((i) => needsYou(i) && isNotice(i)).length;
// "23 need you · 5 notices" (the notices part only when there are some)
const needsWords = () => [`${headerNeeds()} need you`, headerNotices() ? `${headerNotices()} notices` : ""]
  .filter(Boolean).join(" · ");

function renderStatus(status) {
  $("desk-name").title = status.store || "";
  // One quiet number: how many items wait on the owner (the per-state counts ride along as the tooltip).
  const counts = $("counts");
  counts.textContent = needsWords();
  counts.title = Object.entries(status.counts || {}).sort((a, b) => b[1] - a[1])
    .map(([state, n]) => `${state} ${n}`).join(" · ");
  const errors = $("errors");
  errors.hidden = !status.errors.length;
  errors.textContent = status.errors.length
    ? `${status.errors.length} unreadable file(s): ` + status.errors.map((e) => e[0]).join(", ")
    : "";
  renderHosts(status);
  // Brief publishing (config brief_publish): "brief: published <date>" or "brief: unpublished since <date>".
  const briefPub = $("brief-publish");
  if (briefPub) {
    const line = status.brief_publish || "";
    briefPub.textContent = line;
    briefPub.hidden = !line;
    briefPub.className = `brief-publish ${line.startsWith("brief: published") ? "ok" : "off"}`;
  }
  lastStatus = status;
  $("run-cmd").hidden = !canRunCommand();
  renderPhoneStatus();
  // Hearth G4: the desk's list opens with the same one-sentence brief and bar (not on the TV page: unchanged)
  if (!PHONE && !EMBED) renderBriefStrip();
}

// The phone's one quiet line: "<n> need you · laptop on|away · orchestrator <age>" (each lane host by the
// role /api/status names; the orchestrator's last tick as an age, or off / running / paused).
function renderPhoneStatus() {
  if (!PHONE) return;
  const parts = [needsWords()];
  let quiet = true;
  for (const [role, h] of Object.entries((lastStatus && lastStatus.hosts) || {})) {
    const on = Boolean(h && h.connected);
    // H7: "box sessions off" (the box, not connected), "laptop asleep" (the laptop), "<role> on" otherwise
    parts.push(on ? `${role} on` : role === "box" ? "box sessions off" : role === "laptop" ? "laptop asleep" : `${role} away`);
    if (!on) quiet = false;
  }
  const o = lastOrch;
  let orch;
  if (!o || !o.enabled) orch = "off";
  else if (o.state === "running") orch = "running";
  else if (o.paused) orch = "paused";
  else orch = ageText(o.last_tick) || "no tick yet";
  if (!o || !o.enabled || o.paused) quiet = false;
  parts.push(`orchestrator ${orch}`);
  const line = $("phone-status");
  line.textContent = parts.join(" · ");
  line.title = orchestratorText(o);
  line.className = `phone-status ${quiet ? "ok" : "off"}`;
  // v0.14.5: the bar's line is hidden on the phone; its words wrap in the glance panel and the foot line (with the build)
  $("glance-hosts").textContent = parts.slice(1).join(" · ");
  const version = lastStatus && typeof lastStatus.version === "string" ? lastStatus.version : "";
  $("foot-status").textContent = [`DragonOS${version ? ` ${version}` : ""}`, ...parts.slice(1)].join(" · ");
  $("foot-status").hidden = false;
  renderBriefStrip();
}

// Hearth G3: the phone's brief strip: "Today: <n> need you, <d> done, <l> lanes running." and the box's
// lane-start budget as a bar ("<t> of <c> lane starts used"; hidden when /api/status has no lanes). G4: the desk
// shows the same strip at the top of its list.
function localDay(stamp) {
  const d = new Date(stamp);
  if (Number.isNaN(d.getTime())) return "";
  const pad = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

function renderBriefStrip() {
  const today = localToday();
  const need = headerNeeds();
  const done = items.filter((i) => i.state === "done" && typeof i.updated === "string"
    && localDay(i.updated) === today).length;
  const lanes = lastStatus && lastStatus.lanes && typeof lastStatus.lanes === "object" ? lastStatus.lanes : null;
  const parts = [`${need} need you`, `${done} done`];
  if (lanes && typeof lanes.live === "number") parts.push(`${lanes.live} ${lanes.live === 1 ? "lane" : "lanes"} running`);
  $("brief-strip-line").textContent = `Today: ${parts.join(", ")}.`;
  const used = lanes && typeof lanes.today === "number" ? lanes.today : null;
  const cap = lanes && typeof lanes.ceiling === "number" && lanes.ceiling > 0 ? lanes.ceiling : null;
  const bar = $("brief-strip-bar");
  const starts = $("brief-strip-starts");
  bar.hidden = starts.hidden = used === null || cap === null;
  if (used !== null && cap !== null) {
    bar.max = cap;
    bar.value = Math.min(used, cap);
    starts.textContent = `${used} of ${cap} lane starts used`;
  } else {
    starts.textContent = "";
  }
  $("brief-strip").hidden = PHONE;   // 0.14.5: on the phone the sentence lives in the glance panel
  if (PHONE) {
    $("glance-today").textContent = [`Today: ${parts.slice(1).join(", ")}`,
      used !== null && cap !== null ? `${used} of ${cap} lane starts used` : ""].filter(Boolean).join(" · ");
    renderGlance();
  }
}

// Remote lane hosts (the laptop): connected while it polls the box, else away since its last poll.
function renderHosts(status) {
  const hosts = status.hosts || {};
  const remote = (status.lanes && status.lanes.remote) || {};
  remoteHosts = new Set(Object.keys(hosts));
  const band = $("hosts");
  band.replaceChildren(...Object.entries(hosts).flatMap(([role, h]) => {
    const seen = clockTime(h.last_seen);
    const link = h.connected ? `${role}: connected`
      : seen ? `${role}: away (last seen ${seen})` : `${role}: away`;
    const today = remote[role] ? remote[role].today : 0;
    return [el("span", { class: h.connected ? "ok" : "off" }, link),
      el("span", { class: "starts" }, `${role}: ${today} ${today === 1 ? "start" : "starts"} today`)];
  }));
  band.hidden = !remoteHosts.size;
}

// -- orchestrator and brief ------------------------------------------------
const NUMBER_WORDS = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight",
  "nine", "ten", "eleven", "twelve"];
let briefShown = null;  // the date whose open/closed state was last set from "today"

function localToday() {
  const d = new Date();
  const pad = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

function clockTime(stamp) {
  if (!stamp) return "";
  const s = String(stamp);
  const d = new Date(/[zZ]|[+-]\d\d:?\d\d$/.test(s) ? s : `${s}Z`);  // ledger stamps are UTC
  if (Number.isNaN(d.getTime())) return "";
  return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
}

function pauseReason(reason) {
  return String(reason).replace(/^(\d+)(?= )/, (n) => NUMBER_WORDS[Number(n)] || n);
}

function orchestratorText(o) {
  if (!o || !o.enabled) return "Orchestrator off";
  if (o.state === "running") return "Orchestrator running…";
  if (o.paused) return `Orchestrator paused (${pauseReason(o.paused)}) · Tick now wakes it`;
  const parts = ["Orchestrator idle"];
  const last = clockTime(o.last_tick);
  parts.push(last ? `last tick ${last}` : "no tick yet");
  if (typeof o.next_tick_in === "number") {
    parts.push(`next in ${Math.ceil(o.next_tick_in / 60)} min`);
  }
  return parts.join(" · ");
}

function renderOrchestrator(o) {
  const line = $("orchestrator-status");
  line.textContent = orchestratorText(o);
  line.title = (o && o.last_summary) || "";
  line.className = `orch-status ${o && o.enabled && !o.paused ? "ok" : "off"}`;
  $("tick-now").disabled = !o || !o.enabled || o.state === "running";
  lastOrch = o;
  renderPhoneStatus();
}

async function refreshOrchestrator() {
  try {
    renderOrchestrator(await getJSON("/api/orchestrator"));
  } catch (_) {
    // keep the last line; the next refresh tries again
  }
}

async function tickNow() {
  const btn = $("tick-now");
  const result = $("tick-result");
  btn.disabled = true;
  result.className = "orch-result";
  result.textContent = "";
  try {
    const { status, data } = await post("/api/orchestrator/tick", {});
    if (status !== 202) throw new Error((data && data.error) || `tick failed: ${status}`);
    renderOrchestrator(data);
    result.textContent = "Tick scheduled.";
    setTimeout(() => { result.textContent = ""; refreshOrchestrator(); }, 3000);
  } catch (err) {
    result.className = "orch-result error";
    result.textContent = err.message;
    refreshOrchestrator();
  }
}

// The brief, rendered as nodes (brief.js) in a collapsed <details>, open when it is today's; its item ids are
// links that open the card.
function showBrief(brief, orch) {
  if (PHONE) {
    showPhoneBrief(brief, orch);
    return;
  }
  const details = $("brief-band");
  const emptyNote = $("brief-empty");
  if (!brief || !brief.date) {
    details.hidden = true;
    emptyNote.hidden = false;
    emptyNote.textContent = orch && typeof orch.brief_hour === "number"
      ? `No brief yet; the orchestrator writes one after ${orch.brief_hour}:00.`
      : "No brief yet; the orchestrator is off.";
    briefShown = null;
    return;
  }
  emptyNote.hidden = true;
  details.hidden = false;
  $("brief-date").textContent = brief.date;
  $("brief-body").replaceChildren(renderBrief(brief.text || "", openById));
  if (briefShown !== brief.date) {  // a later load keeps the owner's open/closed choice
    details.open = brief.date === localToday();
    briefShown = brief.date;
  }
}

// The phone has no brief on its list: the "Brief" link opens it as its own screen.
function showPhoneBrief(brief, orch) {
  $("brief-band").hidden = true;
  $("brief-empty").hidden = true;
  const body = $("brief-screen-body");
  if (!brief || !brief.date) {
    $("brief-screen-date").textContent = "";
    body.replaceChildren(el("p", { class: "empty" }, orch && typeof orch.brief_hour === "number"
      ? `No brief yet; the orchestrator writes one after ${orch.brief_hour}:00.`
      : "No brief yet; the orchestrator is off."));
    return;
  }
  $("brief-screen-date").textContent = brief.date;
  body.replaceChildren(renderBrief(brief.text || "", openById));
}

// -- phone screens -----------------------------------------------------------
// One screen at a time: list | card | brief (html[data-screen] lets the sheet hide the header on the card
// and brief screens). The desk never calls this.
// v0.14.4: the card, brief and thread screens own one history entry, so the system Back (Android's button or edge
// swipe) comes back to the list instead of closing the app; the list comes back where it was scrolled to.
function showScreen(name) {
  if (!PHONE) return;
  const prev = screenNow;
  if (prev === "list" && name !== "list") {
    try { listScrollY = window.scrollY || 0; } catch (_) { listScrollY = 0; }
  }
  $("list-screen").hidden = name !== "list";
  $("card-screen").hidden = name !== "card";
  $("brief-screen").hidden = name !== "brief";
  $("thread-screen").hidden = name !== "thread";
  screenNow = name;
  syncListInert();
  if (document.documentElement) document.documentElement.dataset.screen = name;
  syncScreenHistory(name);
  try {
    window.scrollTo(0, name === "list" && prev !== "list" ? listScrollY : 0);
  } catch (_) { /* no window to scroll */ }
}

function modeSwitch() {
  const link = $("mode-switch");
  if (!link) return;
  const other = VIEW === "phone" ? "desk" : "phone";
  link.href = `/?mode=${other}`;
  link.textContent = other === "phone" ? "Phone layout" : "Desk layout";
}

function renderProjects(projects) {
  const box = $("projects");
  if (!projects.length) {
    box.replaceChildren(empty(
      "No projects yet. Projects you work in show up here with their goal, progress and next step;",
      "dragonos init --root <dir>"));
    return;
  }
  box.replaceChildren(...projects.map((p) => {
    const field = (label, value) => value ? [el("dt", null, label), el("dd", null, value)] : [];
    return el("article", { class: "card" },
      el("h3", null,
        p.private ? el("span", { class: "lock", title: "private", "aria-label": "private" }, "🔒") : null,
        p.name,
        p.needs_input ? el("span", { class: "badge", title: "needs your input" },
          `${p.needs_input} needs input`) : null),
      el("dl", null, ...field("Goal", p.goal), ...field("Progress", p.progress),
        ...field("Next", p.next)));
  }));
}

// The card the server sent with the item (Plan 5c); an item without one (an older server, a POST answer that
// carries none) gets a plain card from its own fields, the raw body under Details.
function cardOf(item) {
  if (item && item.card && typeof item.card === "object") return item.card;
  // As dragonos.cards: only a laptop permission / relay has its exact tool input as the face.
  const face = item.source === LAPTOP_SOURCE && FACE_KINDS.has((item.extra || {}).laptop_kind);
  return {
    question: item.title || "", why: "", options: item.options || [], details: face ? "" : item.body || "",
    face_details: face,
    meta: { project: (projectList.find((p) => p.slug === item.project) || {}).name || item.project || "",
      kind: item.kind || "", class: item.class || "", updated: item.updated || "", created: item.created || "" },
  };
}

// One list row: card.js's row (question, project · kind, age, recommended chip), marked when its card is open.
function row(item, opts) {
  const btn = renderRow(cardOf(item), item, opts);
  if (current && current.id === item.id) btn.setAttribute("aria-current", "true");
  // v0.12.2 G5: read on this device = a hollow glyph (the state dot); in select mode a check cell and aria-selected
  const dot = (btn.children || [])[0];
  if (dot && /(^|\s)dot(\s|$)/.test(dot.className || "") && isRead(item)) dot.className = `${dot.className} read`;
  if (selecting) {
    const on = selection.has(item.id);
    btn.setAttribute("aria-selected", String(on));
    btn.setAttribute("aria-pressed", String(on));
    btn.append(el("span", { class: "sel-check", "aria-hidden": "true" }));
    if (!PHONE && selCursor === item.id) btn.className = `${btn.className} cursor`;   // Task 6: the desk keys' cursor
  }
  if (laneAsks(item)) btn.append(el("span", { class: "chip lane-asks" }, "lane asks"));
  const facts = laneFacts(item);
  if (facts) btn.append(facts);
  return el("li", null, btn);
}

// Hearth G4: an In progress / Blocked row on the desk says where its lane runs, in words: the host
// (placement.where), the lane branch dragon/<id> once a lane exists (lane_state), and "unpushed" in rose
// (placement.unpushed, its reason as the tooltip). Not on the phone, not on the TV page, not on a needs-you or
// closed row. Minutes are not on /api/items (ledger D11).
function laneFacts(item) {
  if (PHONE || EMBED || needsYou(item) || CLOSED.has(item.state)) return null;
  const p = item.placement && typeof item.placement === "object" ? item.placement : null;
  const parts = [];
  if (p && typeof p.where === "string" && p.where) parts.push(p.where);
  if (typeof item.lane_state === "string" && item.lane_state) parts.push(`dragon/${item.id}`);
  const unpushed = p && typeof p.unpushed === "string" && p.unpushed ? p.unpushed : null;
  if (!parts.length && !unpushed) return null;
  const box = el("span", { class: "lane-facts" }, parts.join(", "));
  if (unpushed) {
    if (parts.length) box.append(document.createTextNode(", "));
    box.append(el("span", { class: "unpushed", title: unpushed }, "unpushed"));
  }
  return box;
}

// The need comes from the lane: the server says needs_you, the item itself is not needs-owner.
function laneAsks(item) {
  return Boolean(item.lane_state) && item.needs_you && item.state !== "needs-owner";
}

function renderList(id, list, emptyNode) {
  $(id).replaceChildren(...(list.length ? list.map(row) : [el("li", null, emptyNode)]));
}

const newestFirst = (a, b) => (b.updated || "").localeCompare(a.updated || "");
const byProject = (list) => (filterSlug ? list.filter((i) => i.project === filterSlug) : list);
// v0.18.0: and the Items status filter (actionable = a decision that needs you, not a notice), only with the planner on
const shown = (list) => {
  const keep = plannerOn(plannerView) ? statusFilterFn(statusMode, { needsYou, isNotice }) : null;
  return keep ? byProject(list).filter(keep) : byProject(list);
};

function renderLists() {
  if (PHONE) {
    renderPhoneList();
    return;
  }
  renderNeeds();
  renderProposals();
  renderFlow();
  renderBlocked();
  renderDoneToday();
  renderFoldSummary();
}

// Hearth G4: the fold's summary, one line each: "Blocked, 1: <the newest one's question>", "Done today, 3",
// "Proposals, 2" (or "none waiting"), "Projects: <names>".
function renderFoldSummary() {
  const blocked = blockedList();
  const done = doneTodayList();
  const proposals = proposalList();
  const top = blocked[0] ? cardOf(blocked[0]).question || blocked[0].title || blocked[0].id : "";
  const names = projectList.map((p) => p.name || p.slug).filter(Boolean);
  const line = (cls, text) => el("span", { class: `fold-line ${cls}` }, text);
  $("fold-summary").replaceChildren(
    line("blocked", `Blocked, ${blocked.length}${top ? `: ${top}` : ""}`),
    line("done", `Done today, ${done.length}`),
    line("proposals", proposals.length ? `Proposals, ${proposals.length}` : "Proposals, none waiting"),
    line("projects", names.length ? `Projects: ${names.join(", ")}` : "Projects: none"));
}

// The desk's lists, in the order the page shows them (Hearth G4): Needs you, In progress, then the fold's
// Blocked, Done today and Proposals. J / K walk this order (deskRows).
// v0.12.2 Task 6: a row this page just sent through the bulk answer leaves Needs you for its hold window (the phone
// does the same through `listed`); single desk answers still commit at once and hold nothing.
const heldHere = (item) => (holdHidden.get(item.id) || 0) > Date.now();
const needsList = () => shown(items.filter((i) => needsYou(i) && !heldHere(i)).sort(newestFirst));
const proposalList = () => shown(items.filter((i) => i.kind === "proposal" && !CLOSED.has(i.state)
  && !needsYou(i)).sort(newestFirst));
// Every other live non-proposal item, so any item's lane can be started; newest first. Blocked ones sit in
// the fold (G4), the rest are "In progress".
const flowAll = () => shown(items.filter((i) => FLOW_STATES.has(i.state) && i.kind !== "proposal"
  && !needsYou(i)).sort(newestFirst));
const flowList = () => flowAll().filter((i) => i.state !== "blocked");
const blockedList = () => flowAll().filter((i) => i.state === "blocked");
const doneTodayList = () => {
  const today = localToday();
  return shown(items.filter((i) => i.state === "done" && typeof i.updated === "string"
    && localDay(i.updated) === today).sort(newestFirst));
};

// What waits on the owner (needs-owner, or a lane prompt), newest first. Every other live item is in
// In progress, Blocked or Proposals below, so each item (and its lane) stays one click away.
function renderNeeds() {
  const list = needsList();
  $("needs-n").textContent = String(list.length);
  $("needs").replaceChildren(...(list.length ? list.map(row)
    : [el("li", null, el("p", { class: "empty" }, filterSlug
      ? "Nothing in this project needs you." : "Nothing needs you right now."))]));
}

function renderProposals() {
  const list = proposalList();
  $("proposals-n").textContent = String(list.length);
  renderList("proposals", list,
    empty("No open proposals. Proposals waiting on a decision show up here;", "dragonos import"));
}

function renderFlow() {
  const list = flowList();
  $("flow-n").textContent = String(list.length);
  renderList("flow", list,
    empty("Nothing else in flow. Tasks and asks that are not waiting on you show up here;", "dragonos import"));
}

function renderBlocked() {
  const list = blockedList();
  $("blocked-n").textContent = String(list.length);
  renderList("blocked", list, el("p", { class: "empty" }, "Nothing blocked."));
}

function renderDoneToday() {
  const list = doneTodayList();
  $("done-n").textContent = String(list.length);
  renderList("done-today", list, el("p", { class: "empty" }, "Nothing done yet today."));
}

// The phone's list: every live item as a card, grouped by project (its name as the heading). In a group
// needs-you comes first, then the rest, newest first; groups with a needs-you item come first, then
// /api/projects order (a slug with no project record after those, by name; no project last). Laptop items
// (no project; meta.project is the session label, which may equal a project's name) get their own heading
// after all of those.
const LAPTOP_GROUP = "\u0000laptop";
const LAPTOP_HEADING = "Claude Code on the laptop";
// Hearth G3: the quiet rows (in progress, blocked, open) grouped by project, then ONE needs-you band across
// every project, newest first. The DOM keeps the band first (screen readers meet what needs them first);
// desk.css `order` puts it after the groups, in the thumb's half. A laptop question with no project reads its
// source ("Claude Code on the laptop") where a row says its project, never a project's name.
// v0.12.2 G3.3: a quiet row sits under a sticky heading that names its project, so it drops the project and says
// `kind · age` in its one right-hand cell (the separate age span is hidden). A needs row keeps its project.
function quietPhoneRow(item) {
  const li = row(item, { project: false });
  const kids = Array.from((li.children || [])[0].children || []);
  const meta = kids.find((n) => /(^|\s)meta(\s|$)/.test(n.className || ""));
  const age = kids.find((n) => /(^|\s)age(\s|$)/.test(n.className || ""));
  if (meta && age) {
    meta.textContent = [meta.textContent, age.textContent].filter(Boolean).join(" · ");
    age.hidden = true;
  }
  return li;
}

function phoneRow(item) {
  if (!needsYou(item)) return quietPhoneRow(item);
  if (item.project || item.source !== LAPTOP_SOURCE) return row(item);
  const c = cardOf(item);
  const meta = { ...(c.meta || {}), project: (c.meta || {}).source_label || LAPTOP_HEADING };
  return row({ ...item, card: { ...c, meta } });
}

// What the phone list shows: {needs, groups: [{slug, name, needs, list}], laterList} (renderPhoneList draws it;
// select mode's viewRows, selectGroup and kind pills read the same rows).
function phoneView() {
  // v0.12.2 G4: a held row (by any device) is off the list; this device's Later rows sit in the fold at the foot.
  const all = shown(items.filter((i) => needsYou(i) || FLOW_STATES.has(i.state)));
  const live = all.filter(listed);
  const laterList = all.filter((i) => needsYou(i) && !heldNow(i) && isLater(i)).sort(newestFirst);
  const needs = live.filter(needsYou).sort(newestFirst);
  const groups = new Map();
  for (const item of live.filter((i) => !needsYou(i))) {
    const slug = item.project || (item.source === LAPTOP_SOURCE ? LAPTOP_GROUP : "");
    if (!groups.has(slug)) groups.set(slug, []);
    groups.get(slug).push(item);
  }
  const order = (slug) => {
    const at = projectList.findIndex((p) => p.slug === slug);
    return at >= 0 ? at : slug ? projectList.length : projectList.length + 1;
  };
  const nameOf = (slug, list) => slug === LAPTOP_GROUP
    ? (cardOf(list[0]).meta || {}).source_label || LAPTOP_HEADING
    : (projectList.find((p) => p.slug === slug) || {}).name
      || (cardOf(list[0]).meta || {}).project || slug || "No project";
  const laptopLast = (g) => Number(g.slug === LAPTOP_GROUP);
  const sorted = [...groups.entries()].map(([slug, list]) => ({
    slug, name: String(nameOf(slug, list)), needs: list.some(needsYou),
    list: list.sort((a, b) => Number(needsYou(b)) - Number(needsYou(a)) || newestFirst(a, b)),
  })).sort((a, b) => laptopLast(a) - laptopLast(b) || Number(b.needs) - Number(a.needs)
    || order(a.slug) - order(b.slug) || a.name.localeCompare(b.name));
  return { needs, groups: sorted, laterList };
}

// final review I-3: /api/status `dragon.offline`: the Dragon host has not polled within the lease window
const dragonOffline = () => Boolean(lastStatus && lastStatus.dragon && lastStatus.dragon.offline === true);

function renderPhoneList() {
  renderListTalk();   // the list dock's Talk follows the top needs-you card
  const { needs, groups: sorted, laterList } = phoneView();
  const box = $("phone-list");
  const fold = laterFold(laterList);
  // a lane prompt whose item already sits in the band (needs_you from /api/items, "lane asks") is one row, not two
  const inBand = new Set(needs.map((i) => i.id));
  const sNeeds = selecting ? [] : sessionNeeds.filter((e) => !(e.item_id && inBand.has(e.item_id)));
  renderGlance();   // v0.14.5: the Dragon is a button on the glance bar, no strip in the list
  const sGroup = selecting || !sessionsView ? [] : [renderSessions(sessionsView, { onOpen: openSessionEntry, onNew: openSheet,
    onRun: canRunCommand() ? openRunSheet : null })];
  if (!sorted.length && !needs.length && !sNeeds.length && !sGroup.length) {
    box.replaceChildren(el("p", { class: "empty" }, filterSlug
      ? "Nothing in this project needs you." : "Nothing needs you right now."), ...fold);
    return;
  }
  const swipeRow = (item) => attachSwipe(actRow(item), item);
  // 0.14.5: acknowledge-only flags fold under the decisions (select mode keeps one flat band)
  const notices = selecting ? [] : needs.filter(isNotice);
  const decisions = selecting ? needs : needs.filter((i) => !isNotice(i));
  // v0.12.2 G5.1: in select mode each heading carries its group's checkbox
  const heading = (key, name, list, count = list.length) => el("h2", null, el("span", { class: "name" }, name),
    el("span", { class: "n" }, String(count)), selecting ? groupCheck(key, name, list) : null);
  const band = needs.length || sNeeds.length ? [el("section", { class: "needs-band", "aria-label": "Needs you" },
    heading(NEEDS_GROUP, "Needs you", needs, needsCount(decisions, sNeeds, { all: selecting })),
    decisions.length || sNeeds.length ? null : el("p", { class: "band-empty" }, "No decisions waiting."),
    el("ol", { class: "rows" }, ...decisions.map(swipeRow),
      ...sessionNeedsRows(sNeeds, { onOpen: openSessionEntry, onAnswer: answerSession })),
    ...noticesFold(notices, swipeRow))] : [];
  box.replaceChildren(...band, ...sGroup, ...sorted.map((g) => el("section", { class: "group" },
    heading(g.slug, g.name, g.list), el("ol", { class: "rows" }, ...g.list.map(swipeRow)))), ...fold);
}

// -- list gestures and the hold strip (v0.12.2 G4) ---------------------------------------------------------------
// A phone list row takes two swipes. Right on a row the list may answer (rowEligible: waiting on the owner, not
// card-only, not laptop-source, not a TV draft, with a recommended option) holds that answer: POST /answer
// {option_id, text: "", updated, hold: true}; the row leaves the list and the hold strip shows "<Label> · <question>",
// "held <n> s" and Undo; the server commits after HOLD_MS (the TV's rule). Right on any other row reveals Open and
// opens its card on release: the sheet stays the only way to answer a card-only item, and no gesture raises it.
// Left on a needs-owner row is Later (this device only, R6); a quiet row has no Later and a left swipe does nothing.
// A horizontal move wins only past SWIPE_LOCK_PX with |dx| > |dy| (else the page scrolls and nothing fires); the
// action fires past min(SWIPE_FIRE_PX, SWIPE_FIRE_FRAC of the row's width). Reduced motion: the row never slides
// (the action still fires on release) and the strip has no bar. Pointer events where the browser has them (every
// current phone), touch events otherwise: both feed the same begin / move / end.
const SWIPE_LOCK_PX = 10;
const SWIPE_FIRE_PX = 96;
const SWIPE_FIRE_FRAC = 0.35;
const HOLD_MS = 20000;
const AUTO_BACK_MS = 900;   // v0.14.5: the answered line shows this long before the list comes back
const SWIPE_CLICK_MS = 400;   // a click on a row this soon after a swipe is the swipe's, not a tap
const NOTE_MS = 8000;
const STALE_LINE = "This changed; open it to answer.";
const LATE_LINE = "Too late to undo: the answer was sent.";
let holdState = null;          // { group, ids: [], label, title, until }: the newest hold only (R12)
let holdTick = null;           // the strip's one-second countdown
const holdHidden = new Map();  // id -> until: held from this page, off the list before /api/items says `held`
const laterLocal = new Map();  // id -> bool: a Later sent from this page, before its reply
let laterOpen = false;         // the Later fold's open state across redraws
let swipeUntil = 0;
let noteTimer = null;

function reducedMotion() {
  try {
    return Boolean(window.matchMedia("(prefers-reduced-motion: reduce)").matches);
  } catch (_) {
    return false;
  }
}

const isDraft = (item) => item.source === "tv" && (item.extra || {}).draft === true;
const heldNow = (item) => Boolean(item.held) || (holdHidden.get(item.id) || 0) > Date.now();
const isLater = (item) => (laterLocal.has(item.id) ? laterLocal.get(item.id) : item.later === true);
// On the phone list (band and groups): not held by anyone, not set aside on this device.
const listed = (item) => !heldNow(item) && !(needsYou(item) && isLater(item));
// Only what the engine queue holds: a needs-owner item with no options is not waiting (409, ruling T2-d).
// Hubs build Phase 7b: never a read-only card (a gmail-nightly question): the server refuses Later on it (409).
const laterable = (item) => item.state === "needs-owner" && needsYou(item)
  && Array.isArray(item.options) && item.options.length > 0 && cardOf(item).read_only !== true;

function recOption(item) {
  const options = cardOf(item).options;
  return (Array.isArray(options) ? options : []).find((o) => o && o.recommended && typeof o.id === "string"
    && o.id !== TEXT_OPTION) || null;
}

// May a swipe right (or a bulk answer) answer this item from the list? Never a card-only card (the floor), a laptop
// question or a TV draft (R5), anything not waiting on the owner or already held, or a card with no recommendation.
function rowEligible(item) {
  if (!item || item.state !== "needs-owner" || heldNow(item)) return false;
  if (cardOf(item).card_only === true || item.source === LAPTOP_SOURCE || isDraft(item)) return false;
  return recOption(item) !== null;
}

// What a swipe of `dx` on this row would do, as the word it reveals: null = nothing.
function swipeWord(item, dx) {
  if (dx > 0) return rowEligible(item) ? String(recOption(item).label || recOption(item).id) : "Open";
  return dx < 0 && laterable(item) ? "Later" : null;
}

function rowWidth(btn) {
  try {
    const w = Number(btn.getBoundingClientRect().width);
    return w > 0 ? w : 0;
  } catch (_) {
    return 0;
  }
}

// The row's gestures: `li` is the list item phoneRow made (its first child the row button). Returns `li`.
function attachSwipe(li, item) {
  const btn = (li.children || [])[0];
  if (!btn || typeof btn.addEventListener !== "function") return li;
  li.className = [li.className, "swipe"].filter(Boolean).join(" ");
  // the gesture in progress: {x0, y0, dir: null | "h" | "v", dx, dy, act, still, slid, press}
  let g = null;
  const slide = (dx) => {
    if (g.still) return;   // reduced motion: the row never moves
    if (dx || g.slid) btn.style.transform = dx ? `translateX(${dx}px)` : "";
    g.slid = g.slid || Boolean(dx);
  };
  const begin = (x, y) => {
    if (g && g.press !== null) clearTimeout(g.press);
    // v0.14.5: a gesture from within 24 px of a screen edge is the system's (Android Back), never a row swipe
    if (PHONE && (x < EDGE_PX || x > (window.innerWidth || 9999) - EDGE_PX)) { g = null; return; }
    g = { x0: x, y0: y, dir: null, dx: 0, dy: 0, act: null, still: reducedMotion(), slid: false, press: null };
    // v0.12.2 G5.1: held still for LONG_PRESS_MS (no move past SWIPE_LOCK_PX) = select mode with this row (or, in
    // select mode, a toggle). The redraw replaces this row, so the release's click is swallowed (pressHold).
    if (PHONE) {
      const mine = g;
      mine.press = setTimeout(() => {
        mine.press = null;
        if (g !== mine) return;
        g = null;
        pressHold();
        if (selecting) toggleSelect(item.id);
        else enterSelect(item.id);
      }, LONG_PRESS_MS);
    }
  };
  const move = (x, y, ev) => {
    if (!g || g.dir === "v") return;
    const dx = x - g.x0;
    const dy = y - g.y0;
    g.dy = dy;
    if (g.press !== null && Math.max(Math.abs(dx), Math.abs(dy)) > SWIPE_LOCK_PX) {
      clearTimeout(g.press);   // a move: not a long press
      g.press = null;
    }
    if (g.dir === null) {
      if (Math.abs(dx) > SWIPE_LOCK_PX && Math.abs(dx) > Math.abs(dy)) g.dir = "h";
      else if (Math.abs(dy) > SWIPE_LOCK_PX) g.dir = "v";   // a scroll: never an action
      if (g.dir !== "h") return;
    }
    if (ev && typeof ev.preventDefault === "function" && ev.cancelable !== false) ev.preventDefault();
    if (selecting) return;   // select mode: a tap toggles; no swipe action, no slide
    g.dx = dx;
    const word = swipeWord(item, dx);
    if (word && !g.act) {
      g.act = el("span", { class: "swipe-act", "aria-hidden": "true" });
      li.append(g.act);
    }
    if (g.act) {
      g.act.className = `swipe-act ${dx > 0 ? "right" : "left"}`;
      g.act.hidden = !word;
      if (word && g.act.textContent !== word) g.act.textContent = word;
    }
    slide(word ? dx : 0);
  };
  const finish = () => {
    const done = g;
    g = null;
    if (!done) return null;
    if (done.press !== null) clearTimeout(done.press);
    if (done.act && typeof done.act.remove === "function") done.act.remove();
    if (done.slid) btn.style.transform = "";
    return done;
  };
  const end = (x, y) => {
    const done = finish();
    if (!done || done.dir !== "h") return;
    swipeUntil = Date.now() + SWIPE_CLICK_MS;
    if (selecting) return;
    const dx = Number.isFinite(x) ? x - done.x0 : done.dx;
    const dy = Number.isFinite(y) ? y - done.y0 : done.dy;
    if (Math.abs(dx) <= Math.abs(dy)) return;   // locked early, travelled mostly vertical: never an action
    const width = rowWidth(btn);
    const fire = Math.min(SWIPE_FIRE_PX, width ? SWIPE_FIRE_FRAC * width : SWIPE_FIRE_PX);
    if (Math.abs(dx) < fire || !swipeWord(item, dx)) return;
    if (dx < 0) setLater(item, true);
    else if (rowEligible(item)) holdAnswer(item);
    else openPanel(item);
  };
  if (typeof window.PointerEvent === "function") {
    let pid = null;
    btn.addEventListener("pointerdown", (ev) => {
      if (ev.isPrimary === false || (ev.button || 0) !== 0) return;
      pid = ev.pointerId;
      begin(ev.clientX, ev.clientY);
    });
    btn.addEventListener("pointermove", (ev) => {
      if (pid === null || ev.pointerId !== pid) return;
      const was = g && g.dir;
      move(ev.clientX, ev.clientY, ev);
      if (g && g.dir === "h" && was !== "h") {
        try { btn.setPointerCapture(pid); } catch (_) { /* no capture: the row still gets its own moves */ }
      }
    });
    btn.addEventListener("pointerup", (ev) => {
      if (pid === null || ev.pointerId !== pid) return;
      pid = null;
      end(ev.clientX, ev.clientY);
    });
    btn.addEventListener("pointercancel", () => {   // the browser took the move (a vertical scroll)
      pid = null;
      finish();
    });
  } else {
    const first = (list) => (list && list.length ? list[0] : null);
    btn.addEventListener("touchstart", (ev) => {
      const t = first(ev.touches);
      if (t && ev.touches.length === 1) begin(t.clientX, t.clientY);
      else finish();
    }, { passive: true });
    btn.addEventListener("touchmove", (ev) => {
      const t = first(ev.touches);
      if (t) move(t.clientX, t.clientY, ev);
    }, { passive: false });
    // A touch keeps its first target even after a long press's redraw removed it (its events then never reach the
    // document), so the row's own touchend / touchcancel end the long press's click swallow too.
    btn.addEventListener("touchend", (ev) => {
      pressRelease();
      const t = first(ev.changedTouches);
      if (t) end(t.clientX, t.clientY);
      else finish();
    });
    btn.addEventListener("touchcancel", () => {
      pressRelease();
      finish();
    });
  }
  // a long press is select mode's, not the browser's menu
  btn.addEventListener("contextmenu", (ev) => { if (ev && typeof ev.preventDefault === "function") ev.preventDefault(); });
  return li;
}

// The list note under the strip: a refused swipe or undo, in words. Gone after NOTE_MS or at the next gesture.
function showNote(text) {
  const note = $("list-note");
  note.textContent = text;
  note.hidden = false;
  if (noteTimer !== null) clearTimeout(noteTimer);
  noteTimer = setTimeout(clearNote, NOTE_MS);
}

function clearNote() {
  if (noteTimer !== null) clearTimeout(noteTimer);
  noteTimer = null;
  const note = $("list-note");
  note.hidden = true;
  note.textContent = "";
}

// Swipe right on an eligible row: the recommended answer, held. 202: the strip. 409 card-only (the row's flag was
// stale): its card opens, no sheet. 409 stale: reload and say so. Anything else: the row is back, with the reason.
async function holdAnswer(item) {
  const rec = recOption(item);
  if (!rec) {
    openPanel(item);
    return;
  }
  clearNote();
  holdHidden.set(item.id, Date.now() + HOLD_MS);
  renderLists();
  const req = { option_id: rec.id, text: "", hold: true };
  if (typeof item.updated === "string") req.updated = item.updated;
  let code = 0;
  let body = null;
  try {
    ({ status: code, data: body } = await post(`/api/items/${encodeURIComponent(item.id)}/answer`, req));
  } catch (err) {
    body = { error: err.message };
  }
  if (code === 202 && body && body.held) {
    const ms = Number(body.held.ms) > 0 ? Number(body.held.ms) : HOLD_MS;
    showHold({ group: String(body.held.group || ""), ids: [item.id], label: String(body.held.label || rec.label || rec.id),
      title: String(cardOf(item).question || item.title || item.id), until: Date.now() + ms });
    renderLists();
    return;
  }
  holdHidden.delete(item.id);
  const error = body && body.error;
  if (code === 409 && error === "card-only") {
    openPanel(items.find((i) => i.id === item.id) || item);
    return;
  }
  if (code === 409 && error === "stale") {
    await load().catch(() => {});
    showNote(STALE_LINE);
    return;
  }
  renderLists();
  showNote(`Not held: ${error || "no answer from the desk"}`);
}

// The strip shows one hold (the newest group, R12): "<label> · <title>", "held <n> s", Undo and, with motion, a bar
// that empties over the window. Task 5's bulk answer passes {group, ids: [...], label: "Merge 3", title: ""}.
function showHold(hold) {
  holdState = { group: String(hold.group || ""), ids: [...(hold.ids || [])], label: String(hold.label || ""),
                title: String(hold.title || ""), until: Number(hold.until) || Date.now() + HOLD_MS };
  for (const id of holdState.ids) holdHidden.set(id, holdState.until);
  $("hold-line").textContent = [holdState.label, holdState.title].filter(Boolean).join(" · ");
  const bar = $("hold-bar");
  const still = reducedMotion();
  bar.hidden = still;
  if (still) bar.replaceChildren();
  else {
    const fill = el("span", { class: "hold-fill" });
    fill.style.animationDuration = `${Math.max(0, holdState.until - Date.now())}ms`;
    bar.replaceChildren(fill);   // a fresh node: the animation starts over for this hold
  }
  $("hold-strip").hidden = false;
  if (holdTick !== null) clearInterval(holdTick);
  holdTick = setInterval(tickHold, 1000);
  tickHold();
}

function tickHold() {
  if (!holdState) return;
  const left = holdState.until - Date.now();
  if (left <= 0) {   // the server commits it: the strip goes and the lists learn the new state
    endHold();
    renderLists();
    load().catch(() => {});
    return;
  }
  $("hold-count").textContent = `held ${Math.ceil(left / 1000)} s`;
}

function endHold() {
  holdState = null;
  if (holdTick !== null) clearInterval(holdTick);
  holdTick = null;
  $("hold-strip").hidden = true;
  $("hold-bar").replaceChildren();
}

// Undo on the strip (and Task 6's `u`): take the newest hold back. One id: POST /undo; a group of several:
// POST /api/bulk {action: "undo", group}. Undone rows come back; a hold already sent says so.
async function undoHold() {
  const hold = holdState;
  if (!hold) return;
  endHold();
  const undone = [];
  let refusal = "";
  try {
    if (hold.group && hold.ids.length > 1) {
      const { status, data } = await post("/api/bulk", { action: "undo", group: hold.group });
      if (status === 200 && data) {
        undone.push(...(Array.isArray(data.undone) ? data.undone : []));
        if (Array.isArray(data.late) && data.late.length) refusal = "too late";
        const changed = Array.isArray(data.changed) ? data.changed : [];
        for (const id of changed) holdHidden.delete(id);   // the server dropped those holds
        if (changed.length) refusal = "changed";            // answered or edited elsewhere: say so, as stale
      } else refusal = (data && data.error) || `HTTP ${status}`;
    } else {
      for (const id of hold.ids) {
        const { status, data } = await post(`/api/items/${encodeURIComponent(id)}/undo`, {});
        if (status === 200) undone.push(id);
        else {
          refusal = (data && data.error) || `HTTP ${status}`;
          if (status === 409 && refusal === "changed") holdHidden.delete(id);   // the server dropped the hold
        }
      }
    }
  } catch (err) {
    refusal = err.message;
  }
  for (const id of undone) {
    holdHidden.delete(id);
    const it = items.find((i) => i.id === id);
    if (it) delete it.held;
  }
  renderLists();
  if (refusal === "too late") showNote(LATE_LINE);
  else if (refusal === "changed") showNote(STALE_LINE);   // answered or edited elsewhere: reload, as stale
  else if (refusal) showNote(`Not undone: ${refusal}`);
  await load().catch(() => {});
}

// After a load: a reload inside a window shows this device's newest hold again (held.mine); another device's
// hold only keeps the row off the list. Under a second left is not worth a strip (and is what a load right after
// the strip's own end meets while the server's tick commits). The phone only (Task 5 brings the desk's strip).
function adoptHold() {
  if (!PHONE || holdState) return;
  const mine = items.filter((i) => i.held && i.held.mine === true && Number(i.held.ms_left) >= 1000);
  if (!mine.length) return;
  const top = mine.reduce((a, b) => (Number(b.held.ms_left) > Number(a.held.ms_left) ? b : a));
  const group = String(top.held.group || "");
  const ids = group ? mine.filter((i) => i.held.group === group).map((i) => i.id) : [top.id];
  const label = String(top.held.label || "");
  showHold({ group, ids, label: ids.length > 1 ? `${label} ${ids.length}` : label,
    title: ids.length > 1 ? "" : String(cardOf(top).question || top.title || top.id),
    until: Date.now() + Number(top.held.ms_left) });
}

// Later (swipe left) and Bring back: this device's set-aside (POST /later {later, updated}). The row moves at once;
// a refusal reloads (clearing a Later the server already dropped is harmless) and a stale Later says so.
async function setLater(item, later) {
  clearNote();
  laterLocal.set(item.id, later);
  renderLists();
  const req = { later };
  if (typeof item.updated === "string") req.updated = item.updated;
  let code = 0;
  let body = null;
  try {
    ({ status: code, data: body } = await post(`/api/items/${encodeURIComponent(item.id)}/later`, req));
  } catch (err) {
    body = { error: err.message };
  }
  laterLocal.delete(item.id);
  if (code === 200) {
    const it = items.find((i) => i.id === item.id);
    if (it) it.later = body && typeof body.later === "boolean" ? body.later : later;
    renderLists();
    return;
  }
  await load().catch(() => {});
  if (!later) return;
  const error = body && body.error;
  showNote(error === "stale" ? STALE_LINE : `Not set aside: ${error || "no answer from the desk"}`);
}

// The "Later (n)" fold at the foot of the phone list: those rows (a tap opens the card) with Bring back.
function laterFold(list) {
  if (!list.length) return [];
  const rows = list.map((item) => {
    const li = phoneRow(item);
    const back = el("button", { type: "button", class: "bring-back" }, "Bring back");
    back.addEventListener("click", () => { setLater(item, false); });
    li.append(back);
    return li;
  });
  const fold = el("details", { class: "later-fold" }, el("summary", null, `Later (${list.length})`),
    el("ol", { class: "rows" }, ...rows));
  fold.open = laterOpen;
  fold.addEventListener("toggle", () => { laterOpen = Boolean(fold.open); });
  return [fold];
}

// -- select mode (v0.12.2 G5) -------------------------------------------------------------------------------------
// A long press (LONG_PRESS_MS, no move past SWIPE_LOCK_PX) on a phone row enters select mode with that row selected;
// Task 6's desk keys enter it with `x` (enterSelect) and extend it with Shift-J / Shift-K (extendSelect). In select mode
// a tap toggles a row, each heading carries a "select group" checkbox, and the pill line is "N chosen", Cancel and one
// pill per kind in view. The bulk bar (a sibling of the list dock, which hides) holds Later, Open, Read and
// "<Label> <n>": the answer button counts only the rows a swipe may answer (rowEligible: never card-only, laptop or a
// draft) and shows only when they share one recommended label (R13). Card-only rows are counted on the line under
// it, never sent. Answer: POST /api/bulk {action: "answer", items: [{id, option_id, updated}]}, held as one group
// (the strip, Undo by group). Later: the needs-you rows only (quiet rows skipped and counted). Open walks the
// selection with Back (R14). Read marks rows read on this device (R8: localStorage `dragonos_read` {id: updated}, every
// access in try/catch; a page without storage keeps them for itself). Leaving: Cancel, Esc, the walk's last Back,
// Read, or an action that empties the selection.
const LONG_PRESS_MS = 500;
const READ_KEY = "dragonos_read";
const PRESS_CAP_MS = 10000;          // a long press whose release never arrives stops swallowing taps after this
const NEEDS_GROUP = "\u0000needs";   // selectGroup's key for the needs-you band
const KIND_WORDS = { pr: "PRs" };
const selection = new Set();
let selecting = false;
let selCursor = null;    // the row a toggle or extendSelect last touched
let walkQueue = null;    // bulkOpen: the selected ids still to open, in view order
let dockWas = null;      // the list dock's hidden flag before select mode
let pressHeld = false;   // a long press fired and its finger is still down
let bulkBusy = false;
let readMap = null;      // this page's copy of dragonos_read

// The rows in view, in the order the list shows them: the phone's band then its groups; the desk's deskRows.
function viewRows() {
  if (!PHONE) return deskRows();
  const view = phoneView();
  return [...view.needs, ...view.groups.flatMap((g) => g.list)];
}

function selectedItems() {
  const inView = viewRows().filter((i) => selection.has(i.id));
  const seen = new Set(inView.map((i) => i.id));
  return [...inView, ...items.filter((i) => selection.has(i.id) && !seen.has(i.id))];
}

const recLabel = (item) => String(recOption(item).label || recOption(item).id);
const kindWord = (kind) => KIND_WORDS[kind] || (kind ? `${kind[0].toUpperCase()}${kind.slice(1)}s` : "Other");

function redrawSelect() {
  renderFilter();
  renderLists();
  renderBulkBar();
}

// G5.5 (fix round 1, T5-g overturned): on the phone, select mode owns one history entry, so the system Back leaves
// it. enterSelect pushes it; a popstate while selecting exits (from the bulk Open walk's card too: the walk ends, the
// list shows); an exit of any other kind pops the entry it pushed (history.back), and that popstate is ignored.
let selHistory = false;   // our entry is on the history stack
let popsToIgnore = 0;     // popstates our own history.back() will cause
// v0.14.4: the phone's screen entry (card, brief, thread). Pushed when one opens from the list (not while select mode
// holds its own entry); a screen-to-screen move keeps it (screenSwitch); the in-app Back pops it (history.back, its
// popstate ignored); the system Back takes it, and onPopState shows the list.
let screenHistory = false;
let screenSwitch = false;
let listScrollY = 0;

function syncScreenHistory(name) {
  if (!PHONE) return;
  if (name === "list") {
    if (!screenHistory || screenSwitch) return;
    screenHistory = false;
    try {
      popsToIgnore += 1;
      history.back();
    } catch (_) {
      popsToIgnore = Math.max(0, popsToIgnore - 1);
    }
    return;
  }
  if (screenHistory || selHistory) return;
  try {
    history.pushState({ dragonosScreen: true }, "");
    screenHistory = true;
  } catch (_) { /* no history: the Back bars still work */ }
}

// The system Back took the screen entry: leave the screen the way its own Back does.
function screenBack() {
  if (screenNow === "card") cardBack();
  else if (screenNow === "thread" && thread && thread.sid) thread.leave();
  else showScreen("list");
}

function pushSelectHistory() {
  if (!PHONE || selHistory) return;
  try {
    history.pushState({ dragonosSelect: true }, "");
    selHistory = true;
  } catch (_) { /* no history: Cancel and Esc still leave */ }
}

function popSelectHistory() {
  if (!selHistory) return;
  selHistory = false;
  try {
    popsToIgnore += 1;
    history.back();
  } catch (_) {
    popsToIgnore = Math.max(0, popsToIgnore - 1);
  }
}

function onPopState() {
  if (popsToIgnore > 0) {
    popsToIgnore -= 1;
    return;
  }
  if (zoom && zoom.history) {   // v0.16.0: the system Back closes the image zoom first (it holds its own entry)
    closeZoom(true);
    return;
  }
  if (screenHistory && !(selecting && selHistory)) {
    screenHistory = false;   // the browser took our entry
    if (screenNow !== "list") screenBack();
    return;
  }
  if (!selecting || !selHistory) return;
  selHistory = false;   // the browser took our entry
  if (!$("card-screen").hidden) {   // Back during the walk: the walk ends with the list
    walkQueue = null;
    closePanel();
  } else if (screenNow !== "list") {   // review 0.14.4: a thread (or the brief) opened from the walk's card
    walkQueue = null;
    screenBack();
  }
  exitSelect();
}

// The hold strip rides above whichever dock shows: while the bulk bar is up (taller than the list dock with its count
// line) the list column carries data-select and the bar's measured height, and desk.css lifts .hold-dock over it.
function liftHoldDock(on) {
  const col = $("list-screen");
  if (!on) {
    delete col.dataset.select;
    if (col.style && typeof col.style.removeProperty === "function") col.style.removeProperty("--bulk-h");
    return;
  }
  col.dataset.select = "on";
  try {
    const h = Number($("bulk-bar").getBoundingClientRect().height);
    if (h > 0 && col.style && typeof col.style.setProperty === "function") col.style.setProperty("--bulk-h", `${Math.ceil(h) + 8}px`);
  } catch (_) { /* not measured: the CSS fallback height */ }
}

function enterSelect(id) {
  if (!selecting) {
    selecting = true;
    dockWas = Boolean($("list-dock").hidden);
    $("list-dock").hidden = true;
    $("bulk-bar").hidden = false;
    pushSelectHistory();
  }
  if (id) {
    selection.add(id);
    selCursor = id;
  }
  redrawSelect();
}

function toggleSelect(id) {
  if (!selecting) {
    enterSelect(id);
    return;
  }
  if (selection.has(id)) selection.delete(id);
  else selection.add(id);
  selCursor = id;
  redrawSelect();
}

// Task 6 (Shift-J / Shift-K): select the cursor row and the one `step` away, and move the cursor there.
function extendSelect(step) {
  const rows = viewRows();
  if (!rows.length) return false;
  const from = selCursor || (current ? current.id : null);
  const at = rows.findIndex((i) => i.id === from);
  const next = at < 0 ? rows[0] : rows[Math.min(rows.length - 1, Math.max(0, at + step))];
  if (at >= 0) selection.add(rows[at].id);
  selection.add(next.id);
  selCursor = next.id;
  if (selecting) redrawSelect();
  else enterSelect(next.id);
  return true;
}

// Every row of `list` selected already: unselect them all; else select them all.
function selectAll(list) {
  if (!list.length) return;
  const all = list.every((i) => selection.has(i.id));
  for (const i of list) {
    if (all) selection.delete(i.id);
    else selection.add(i.id);
  }
  if (selecting) redrawSelect();
  else enterSelect();
}

function selectGroup(slug) {
  const view = PHONE ? phoneView() : { needs: [], groups: [] };
  const list = slug === NEEDS_GROUP ? view.needs : ((view.groups.find((g) => g.slug === slug) || {}).list || []);
  selectAll(list);
}

function selectKind(kind) {
  selectAll(viewRows().filter((i) => (i.kind || "") === kind));
}

function exitSelect() {
  if (!selecting) return;
  selecting = false;
  selection.clear();
  selCursor = null;
  walkQueue = null;
  $("bulk-bar").hidden = true;
  $("list-dock").hidden = dockWas === null ? !PHONE : dockWas;
  dockWas = null;
  liftHoldDock(false);
  popSelectHistory();   // a no-op when the system Back already took the entry
  renderFilter();
  renderLists();
}

// After a load: rows gone from the page (or held) leave the selection; one emptied that way ends select mode.
function pruneSelection() {
  if (!selecting || !selection.size) return;
  for (const id of [...selection]) {
    const it = items.find((i) => i.id === id);
    if (!it || heldNow(it)) selection.delete(id);
  }
  if (!selection.size) exitSelect();
}

// The pill line in select mode: "N chosen", Cancel, and one pill per kind in view ("PRs 4"; pressed when every
// row of that kind is selected).
function renderSelectPills() {
  const counts = new Map();
  for (const i of viewRows()) {
    const k = i.kind || "";
    if (!counts.has(k)) counts.set(k, []);
    counts.get(k).push(i);
  }
  const cancel = el("button", { type: "button", class: "sel-cancel" }, "Cancel");
  cancel.addEventListener("click", exitSelect);
  $("filter").replaceChildren(el("span", { class: "sel-n", role: "status" }, `${selection.size} chosen`), cancel,
    ...[...counts.entries()].map(([kind, list]) => {
      const btn = el("button", { type: "button", class: "sel-kind",
        "aria-pressed": String(list.every((i) => selection.has(i.id))) }, `${kindWord(kind)} ${list.length}`);
      btn.addEventListener("click", () => selectKind(kind));
      return btn;
    }));
}

// A heading's 48 px "select group" checkbox (select mode only).
function groupCheck(key, name, list) {
  const all = list.length > 0 && list.every((i) => selection.has(i.id));
  const box = el("button", { type: "button", class: "sel-group", role: "checkbox", "aria-checked": String(all),
    "aria-label": `Select every row in ${name}` });
  box.addEventListener("click", () => selectGroup(key));
  return box;
}

function renderBulkBar() {
  if (!selecting) return;
  const sel = selectedItems();
  const eligible = sel.filter(rowEligible);
  const labels = new Set(eligible.map(recLabel));
  const ans = $("bulk-answer");
  ans.hidden = !(eligible.length && labels.size === 1);
  ans.textContent = ans.hidden ? "" : `${[...labels][0]} ${eligible.length}`;
  $("bulk-later").hidden = !PHONE;   // ruling F1: the desk has no Later fold, so no Later off the phone
  const cardOnly = sel.filter((i) => cardOf(i).card_only === true).length;
  const count = $("bulk-count");
  count.textContent = cardOnly ? `${cardOnly} card-only stay; open them one by one` : "";
  count.hidden = !cardOnly;
  for (const id of ["bulk-later", "bulk-open", "bulk-read", "bulk-answer"]) $(id).disabled = !sel.length || bulkBusy;
  liftHoldDock(true);   // after the count line is set: the bar's height includes it
}

// Task 6 (`a`): the focus goes to the bulk bar's first shown button.
function bulkFocus() {
  if (!selecting) return false;
  const btn = ["bulk-later", "bulk-open", "bulk-read", "bulk-answer"].map($).find((b) => !b.hidden && !b.disabled);
  if (!btn) return false;
  focusOn(btn);
  return true;
}

// The answer button: the eligible rows only (the card-only floor: never a card-only id in the body; the server
// refuses one anyway), each with its own recommended option, held under one group. Refused rows come back.
// v0.14.5: the one bulk hold (select mode's answer button and the notices' "Seen all"): every row its own recommended
// option, one POST /api/bulk, held under one group with the strip's Undo. `redraw` runs once the rows are off the list.
// Refused rows come back on the list; `note` says why.
async function postBulkHold(eligible, label, redraw, pick = recOption) {
  const until = Date.now() + HOLD_MS;
  for (const i of eligible) holdHidden.set(i.id, until);
  redraw();
  const req = { action: "answer", items: eligible.map((i) => {
    const entry = { id: i.id, option_id: pick(i).id };
    if (typeof i.updated === "string") entry.updated = i.updated;
    return entry;
  }) };
  let code = 0;
  let body = null;
  try {
    ({ status: code, data: body } = await post("/api/bulk", req));
  } catch (err) {
    body = { error: err.message };
  }
  const results = code === 200 && body && Array.isArray(body.results) ? body.results : [];
  const ok = new Set(results.filter((r) => r && r.ok === true).map((r) => String(r.id)));
  const done = eligible.filter((i) => ok.has(i.id));
  const failed = eligible.filter((i) => !ok.has(i.id));
  for (const i of failed) holdHidden.delete(i.id);
  if (done.length) {
    const ms = Number(body.ms) > 0 ? Number(body.ms) : HOLD_MS;
    const one = done.length === 1;
    showHold({ group: String(body.group || ""), ids: done.map((i) => i.id), label: one ? label : `${label} ${done.length}`,
      title: one ? String(cardOf(done[0]).question || done[0].title || done[0].id) : "", until: Date.now() + ms });
  }
  let note = "";
  if (failed.length) {
    const errs = results.filter((r) => r && r.ok !== true).map((r) => r.error);
    const error = errs[0] || (body && body.error) || "no answer from the desk";
    note = errs.includes("stale") ? STALE_LINE : `Not held: ${failed.length}: ${error}`;
  }
  return { done, failed, note };
}

async function bulkAnswer() {
  const eligible = selectedItems().filter(rowEligible);
  const labels = new Set(eligible.map(recLabel));
  if (bulkBusy || !eligible.length || labels.size !== 1) return;
  const label = [...labels][0];
  bulkBusy = true;
  clearNote();
  for (const i of eligible) selection.delete(i.id);
  let res;
  try {
    res = await postBulkHold(eligible, label, redrawSelect);
  } finally {
    bulkBusy = false;
  }
  for (const i of res.failed) selection.add(i.id);
  if (res.failed.length) {
    await load().catch(() => {});
    showNote(res.note);
  }
  if (!selection.size) exitSelect();
  else redrawSelect();
}

// Later: this device's set-aside for the needs-you rows selected; quiet rows are skipped (R6) and stay selected.
async function bulkLater() {
  if (bulkBusy) return;
  const sel = selectedItems();
  const needs = sel.filter(laterable);
  const skipped = sel.length - needs.length;
  clearNote();
  if (!needs.length) {
    if (skipped) showNote(`${skipped} not waiting on you: no Later`);
    return;
  }
  bulkBusy = true;
  for (const i of needs) {
    laterLocal.set(i.id, true);
    selection.delete(i.id);
  }
  redrawSelect();
  const req = { action: "later", later: true, items: needs.map((i) => {
    const entry = { id: i.id };
    if (typeof i.updated === "string") entry.updated = i.updated;
    return entry;
  }) };
  let code = 0;
  let body = null;
  try {
    ({ status: code, data: body } = await post("/api/bulk", req));
  } catch (err) {
    body = { error: err.message };
  }
  bulkBusy = false;
  const results = code === 200 && body && Array.isArray(body.results) ? body.results : [];
  const ok = new Set(results.filter((r) => r && r.ok === true).map((r) => String(r.id)));
  for (const i of needs) {
    laterLocal.delete(i.id);
    const it = items.find((x) => x.id === i.id);
    if (it && ok.has(i.id)) it.later = true;
  }
  const failed = needs.filter((i) => !ok.has(i.id));
  const notes = [];
  if (failed.length) {
    await load().catch(() => {});
    const errs = results.filter((r) => r && r.ok !== true).map((r) => r.error);
    notes.push(errs.includes("stale") ? STALE_LINE
      : `Not set aside: ${failed.length}: ${errs[0] || (body && body.error) || "no answer from the desk"}`);
  }
  if (skipped) notes.push(`${skipped} not waiting on you: no Later`);
  if (notes.length) showNote(notes.join(" "));
  if (!selection.size) exitSelect();
  else redrawSelect();
}

// Open: the first selected card; Back opens the next (cardBack), and after the last the list, select mode off.
function bulkOpen() {
  const sel = selectedItems();
  if (!sel.length) return;
  walkQueue = sel.slice(1).map((i) => i.id);
  openPanel(sel[0]);
}

// The card's Back (and the desk's close): the walk's next card, else close; the walk's end leaves select mode.
function cardBack() {
  if (walkQueue) {
    while (walkQueue.length) {
      const it = items.find((i) => i.id === walkQueue[0]);
      walkQueue.shift();
      if (it && !heldNow(it)) {
        openPanel(it);
        return;
      }
    }
    walkQueue = null;
    closePanel();
    exitSelect();
    return;
  }
  closePanel();
}

function readStamps() {
  if (readMap) return readMap;
  readMap = {};
  try {
    const raw = localStorage.getItem(READ_KEY);
    const saved = raw ? JSON.parse(raw) : null;
    if (saved && typeof saved === "object" && !Array.isArray(saved)) {
      for (const [id, stamp] of Object.entries(saved)) if (typeof stamp === "string") readMap[id] = stamp;
    }
  } catch (_) { /* storage off or unreadable: this page keeps its own */ }
  return readMap;
}

// Read on this device: the row's `updated` equals its read stamp (a change on the item makes it unread again).
function isRead(item) {
  return Boolean(item) && typeof item.updated === "string" && readStamps()[item.id] === item.updated;
}

function markRead(ids) {
  const map = readStamps();
  for (const id of ids) {
    const it = items.find((i) => i.id === id);
    if (it && typeof it.updated === "string") map[id] = it.updated;
  }
  for (const id of Object.keys(map)) if (!items.some((i) => i.id === id)) delete map[id];   // gone items drop out
  try {
    localStorage.setItem(READ_KEY, JSON.stringify(map));
  } catch (_) { /* storage off: read for this page only */ }
}

function bulkRead() {
  markRead([...selection]);
  exitSelect();
}

// A long press fired: swallow row clicks until its finger lifts (then SWIPE_CLICK_MS more), at most PRESS_CAP_MS.
function pressHold() {
  pressHeld = true;
  swipeUntil = Date.now() + PRESS_CAP_MS;
}

function pressRelease() {
  if (!pressHeld) return;
  pressHeld = false;
  swipeUntil = Date.now() + SWIPE_CLICK_MS;
}

// The project filter: "All projects", then each project with a live item, in /api/projects order (a slug with
// no project record shows as itself). A filter whose project has nothing live left falls back to all.
function renderFilter() {
  if (selecting) {   // v0.12.2 G5.1: the pill line is select mode's while it is on
    renderSelectPills();
    return;
  }
  const live =[...new Set(items.filter((i) => !CLOSED.has(i.state)).map((i) => i.project).filter(Boolean))];
  if (filterSlug && !live.includes(filterSlug)) filterSlug = null;
  const known = projectList.filter((p) => live.includes(p.slug)).map((p) => [p.slug, p.name || p.slug]);
  const extra = live.filter((slug) => !projectList.some((p) => p.slug === slug)).map((slug) => [slug, slug]);
  $("filter").replaceChildren(...[[null, "All projects"], ...known, ...extra].map(([slug, name]) => {
    const btn = el("button", { type: "button", "aria-pressed": String(slug === filterSlug) }, name);
    btn.addEventListener("click", () => {
      filterSlug = slug;
      renderFilter();
      renderLists();
    });
    return btn;
  }));
}

// v0.18.0: the planner fold and the Items status filter, both hidden while the planner is off.
function renderPlannerView() {
  const on = plannerOn(plannerView);
  if (!on) statusMode = "all";
  renderPlanner($("planner"), plannerView, { onPause: pauseProject, error: plannerError });
  const nav = $("status-filter");
  nav.hidden = !on;
  if (!on) {
    nav.replaceChildren();
    return;
  }
  renderStatusFilter(nav, statusMode, (mode) => {
    statusMode = mode;
    renderPlannerView();
    renderLists();
  });
}

async function pauseProject(slug, paused) {
  const what = paused ? "Pause" : "Resume";
  plannerError = "";
  try {
    const r = await post(`/api/projects/${encodeURIComponent(slug)}/pause`, { paused });
    if (r.status !== 200) {
      const why = r.data && typeof r.data.error === "string" ? r.data.error : `error ${r.status}`;
      plannerError = `${what} failed: ${why}`;
    }
  } catch (err) {
    plannerError = `${what} failed: ${netText(err) || "no answer"}`;
  }
  if (plannerError) renderPlannerView();
  else await load().catch(() => {});
}

// A brief link names an item id (OPS-12, or OPS-12@48cf4837 with a nonce): open its card.
function openById(id) {
  const plain = String(id).split("@")[0];
  const item = items.find((i) => i.id === id) || items.find((i) => i.id === plain);
  if (item) openPanel(item);
}

// The card panel sits beside the list (below it on a narrow screen, where opening scrolls to it).
function openPanel(item) {
  if (!current || current.id !== item.id) answered = null;
  placePosting = false;   // a POST left in flight by the last card must not disable this card's buttons
  renderPanel(item);
  $("panel").hidden = false;
  $("panel-empty").hidden = true;
  renderLists();  // marks the open row
  // A laptop question is answered, never worked: it has no lane (the desk refuses a start).
  $("lane").hidden = item.source === LAPTOP_SOURCE;
  if (item.source === LAPTOP_SOURCE) closeLane();
  else openLane(item);
  if (PHONE) showScreen("card");
  else if (narrow()) $("panel").scrollIntoView({ block: "start" });
  // Hearth B4: the opened card takes the focus (the panel, tabindex -1), so the keys that follow are not
  // swallowed by the row button a click left focused.
  if (deskKeysOn()) focusOn($("panel"));
}

function closePanel() {
  closeZoom();   // v0.16.0: never a zoom over the list
  closeLane();
  hideConfirm();
  current = null;
  chosen = null;
  cardCtl = null;
  placeCtl = null;
  replyBtn = null;
  answered = null;
  $("panel").hidden = true;
  $("panel-empty").hidden = false;
  renderLists();
  showScreen("list");   // the phone's back bar
}

function narrow() {
  try {
    return window.matchMedia("(max-width: 900px)").matches;
  } catch (_) {
    return false;
  }
}

// C13: a change frame named the open item. Redraw it only while the owner has neither pressed an option nor
// typed a note; otherwise keep what they are doing (an answer to a changed item then meets 409 stale).
// Only what the panel shows counts (the card without its server-side age, the state, the stamp, the
// options): an age tick alone is no redraw. A redraw keeps the Details / more-options disclosures open.
function panelKey(item) {
  const c = item && item.card && typeof item.card === "object" ? item.card : null;
  const card = c ? { ...c, meta: { ...(c.meta || {}), age: null } } : null;
  return JSON.stringify([card, item.state, item.updated, item.options, item.placement || null]);
}

function refreshOpenPanel() {
  if (!current || $("panel").hidden) return;
  const fresh = items.find((i) => i.id === current.id);
  if (!fresh || chosen !== null || $("answer-text").value !== "") return;
  if (panelKey(fresh) === panelKey(current)) return;
  const keep = { details: Boolean(cardCtl && cardCtl.details && cardCtl.details.open),
                 more: Boolean(cardCtl && cardCtl.more && cardCtl.more.open) };
  renderPanel(fresh);
  if (keep.details && cardCtl.details) cardCtl.details.open = true;
  if (keep.more && cardCtl.more) cardCtl.more.open = true;
}

// Plan 4c: laptop questions (filed by the laptop bridge). The body is the exact tool call or message,
// shown verbatim; "_text" is the free-text Reply, which needs the answer box filled in.
const LAPTOP_SOURCE = "laptop";
const FACE_KINDS = new Set(["permission", "relay"]);   // dragonos.cards.PERMISSION_KINDS
const TEXT_OPTION = "_text";
const DENY_ONLY_NOTE = "On the TV this is deny-only. Allow here runs it.";
let replyBtn = null;
let cardCtl = null;   // fillCard's {buttons, reply, press} for the open card

function laptopMeta(item) {
  const x = item.extra || {};
  return ["laptop", x.laptop_kind, x.tool_name, x.cwd].filter((p) => typeof p === "string" && p).join(" · ");
}

function syncReply() {
  if (chosen && isTextOption(chosen)) $("answer-btn").disabled = !$("answer-text").value.trim();   // Hubs Phase 6
  if (!replyBtn) return;
  const blank = !$("answer-text").value.trim();
  replyBtn.disabled = blank;
  if (blank && chosen === TEXT_OPTION) {
    chosen = null;
    replyBtn.setAttribute("aria-pressed", "false");
    $("answer-btn").disabled = true;
    $("answer-btn").textContent = "Answer";
  }
}

// Tap to talk (the answer box, Web Speech): shown on the phone and the desk (not the desk inside the TV page)
// with a speech API; on the desk the T key presses it. A tap listens
// once; a second tap stops. The words land in the answer box (after any text there) and nothing is sent: the
// owner presses Answer.
const SPEAK = "Talk";   // Hearth G3: the dock's Talk (was "Speak")
const LISTENING = "Listening…";
let recognizer = null;

let Recognition = null;   // the page's speech API (setupSpeech), or null: no Talk anywhere

function setupSpeech() {
  const api = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (EMBED || typeof api !== "function") return;   // Hearth G4: the desk card has Talk too (the T key)
  Recognition = api;
  const btn = $("talk-answer");
  btn.textContent = SPEAK;
  btn.hidden = false;
  btn.addEventListener("click", toggleTalk);
  $("list-talk").addEventListener("click", listTalk);
  renderListTalk();
}

// Hearth G3 (fix round 2): the list dock's Talk opens the top needs-you card (the first row of the needs band)
// and starts listening in its answer box: the card Talk's own path, inside the same tap (a browser may refuse
// to start speech after an await). With nothing needing the owner it is disabled with a visible reason; without
// a speech API it is hidden, as the card's Talk is.
const NOTHING_TO_TALK = "Nothing needs you";

function topNeed() {
  return shown(items.filter((i) => needsYou(i) && listed(i))).sort(newestFirst)[0] || null;   // G4: not held, not Later
}

function renderListTalk() {
  if (!PHONE) return;
  const btn = $("list-talk");
  const note = $("list-talk-note");
  if (!Recognition) {
    btn.hidden = true;
    note.hidden = true;
    return;
  }
  const top = topNeed();
  // v0.14.4: before the first list (or while it cannot load) nothing is known: never "Nothing needs you"
  const nothing = !listKnown ? (loadFailed ? "Can't reach the box" : "Loading…") : NOTHING_TO_TALK;
  btn.hidden = false;
  btn.disabled = !top;
  btn.title = top ? `Talk: ${cardOf(top).question || top.title || top.id}` : nothing;
  note.textContent = top ? "" : nothing;
  note.hidden = Boolean(top);
}

function listTalk() {
  const top = topNeed();
  if (!top || !Recognition) return;
  openPanel(top);
  if (!recognizer) toggleTalk();
}

function toggleTalk() {
  if (!Recognition) return;
  const btn = $("talk-answer");
  if (recognizer) {
    recognizer.stop();
    return;
  }
  const rec = new Recognition();
  rec.lang = navigator.language || "en-US";
  rec.interimResults = false;
  rec.maxAlternatives = 1;
  const done = () => {
    if (recognizer === rec) recognizer = null;
    btn.textContent = SPEAK;
    btn.setAttribute("aria-pressed", "false");
  };
  const forId = current && current.id;
  rec.onresult = (e) => {
    if (!current || current.id !== forId) {   // the card changed while listening: drop the words
      try { rec.stop(); } catch (_) { /* already stopped */ }
      return;
    }
    const words = String(e?.results?.[0]?.[0]?.transcript ?? "").trim();
    if (!words) return;
    const box = $("answer-text");
    const before = box.value.replace(/\s+$/, "");
    box.value = before ? `${before} ${words}` : words;
    syncReply();
  };
  rec.onend = done;
  rec.onerror = done;
  recognizer = rec;
  btn.textContent = LISTENING;
  btn.setAttribute("aria-pressed", "true");
  try {
    rec.start();
  } catch (_) {
    done();
  }
}

// -- v0.16.0: a card image full screen ------------------------------------------------------------------------------
// A tap on a card image opens it over everything (#image-zoom): pinch (two pointers) or the wheel zooms 1x-6x, one
// pointer pans a zoomed image, a double tap toggles 2.5x. It closes with ×, Esc, a tap on the dark around it, or the
// system Back: on the phone it holds its own history entry (the 0.14.4 model: the system Back takes it first, an
// in-app close pops it with its popstate ignored), so Back from the zoom returns to the card, not the list.
let zoom = null;   // {itemId, history, back, pointers, scale, x, y, pinch, pan}
const ZOOM_MAX = 6;

function zoomApply() {
  if (!zoom) return;
  $("zoom-img").style.transform = `translate(${zoom.x}px, ${zoom.y}px) scale(${zoom.scale})`;
  $("image-zoom").classList.toggle("zoomed", zoom.scale > 1.01);
}

function openZoom(list, i, itemId) {
  const im = Array.isArray(list) ? list[i] : null;
  if (!im || typeof im.url !== "string") return;
  if (zoom) closeZoom();
  const img = $("zoom-img");
  const alt = im.alt || im.label || "Image";
  img.setAttribute("alt", alt);
  img.setAttribute("src", im.url);
  $("zoom-cap").textContent = [im.label, im.caption].filter((s) => typeof s === "string" && s).join(" · ") || alt;
  zoom = { itemId: itemId || null, history: false, back: document.activeElement, pointers: new Map(),
           scale: 1, x: 0, y: 0, pinch: null, pan: null, taps: 0 };
  zoomApply();
  $("image-zoom").hidden = false;
  document.body.classList.add("zooming");
  if (PHONE) {
    try {
      history.pushState({ dragonosZoom: true }, "");
      zoom.history = true;
    } catch (_) { /* no history: × and Esc still close */ }
  }
  focusOn($("zoom-close"));
}

// fromPop: the system Back already took the zoom's history entry
function closeZoom(fromPop = false) {
  if (!zoom) return;
  const z = zoom;
  zoom = null;
  $("image-zoom").hidden = true;
  $("image-zoom").classList.remove("zoomed");
  $("zoom-img").removeAttribute("src");
  $("zoom-img").style.transform = "";
  document.body.classList.remove("zooming");
  if (z.history && !fromPop) {
    try {
      popsToIgnore += 1;
      history.back();
    } catch (_) {
      popsToIgnore = Math.max(0, popsToIgnore - 1);
    }
  }
  if (z.back && typeof z.back.focus === "function" && z.back.isConnected !== false) focusOn(z.back);
}

function zoomKey(ev) {
  if (!zoom || !ev) return false;
  if (ev.key === "Escape") {
    closeZoom();
    return true;
  }
  return false;
}

function zoomTo(scale, cx = null, cy = null) {
  if (!zoom) return;
  const next = Math.min(ZOOM_MAX, Math.max(1, scale));
  if (next <= 1) {
    zoom.x = 0;
    zoom.y = 0;
  } else if (cx !== null && cy !== null) {   // keep the point under the fingers (or the cursor) where it is
    const r = $("zoom-stage").getBoundingClientRect();
    const ox = cx - (r.left + r.width / 2);
    const oy = cy - (r.top + r.height / 2);
    zoom.x = ox - ((ox - zoom.x) * next) / zoom.scale;
    zoom.y = oy - ((oy - zoom.y) * next) / zoom.scale;
  }
  zoom.scale = next;
  zoomApply();
}

function pinchSpan() {
  const [a, b] = [...zoom.pointers.values()];
  return { d: Math.hypot(a.x - b.x, a.y - b.y) || 1, cx: (a.x + b.x) / 2, cy: (a.y + b.y) / 2 };
}

function zoomDown(ev) {
  if (!zoom) return;
  zoom.pointers.set(ev.pointerId, { x: ev.clientX, y: ev.clientY });
  try { $("zoom-stage").setPointerCapture(ev.pointerId); } catch (_) { /* not capturable */ }
  if (zoom.pointers.size === 2) {
    zoom.pinch = { ...pinchSpan(), scale: zoom.scale };
    zoom.pan = null;
  } else if (zoom.pointers.size === 1) {
    zoom.pan = { x: ev.clientX - zoom.x, y: ev.clientY - zoom.y, moved: false };
  }
}

function zoomMove(ev) {
  if (!zoom || !zoom.pointers.has(ev.pointerId)) return;
  zoom.pointers.set(ev.pointerId, { x: ev.clientX, y: ev.clientY });
  if (zoom.pinch && zoom.pointers.size === 2) {
    const now = pinchSpan();
    zoomTo(zoom.pinch.scale * (now.d / zoom.pinch.d), now.cx, now.cy);
  } else if (zoom.pan && zoom.pointers.size === 1 && zoom.scale > 1) {
    zoom.x = ev.clientX - zoom.pan.x;
    zoom.y = ev.clientY - zoom.pan.y;
    zoom.pan.moved = true;
    zoomApply();
  }
}

function zoomUp(ev) {
  if (!zoom) return;
  zoom.pointers.delete(ev.pointerId);
  if (zoom.pointers.size < 2) zoom.pinch = null;
  if (zoom.pointers.size === 1) {
    const [p] = [...zoom.pointers.values()];
    zoom.pan = { x: p.x - zoom.x, y: p.y - zoom.y, moved: true };
  }
}

function zoomWheel(ev) {
  if (!zoom) return;
  ev.preventDefault();
  zoomTo(zoom.scale * (ev.deltaY < 0 ? 1.2 : 1 / 1.2), ev.clientX, ev.clientY);
}

function zoomDouble(ev) {
  if (!zoom) return;
  zoomTo(zoom.scale > 1.01 ? 1 : 2.5, ev.clientX, ev.clientY);
}

// a tap on the dark around the image (not on it, not after a pan) closes
function zoomLayerClick(ev) {
  if (!zoom) return;
  if (ev.target === $("image-zoom") || (ev.target === $("zoom-stage") && zoom.scale <= 1.01)) closeZoom();
}

// Hubs build Phase 7b (queue-contract R7): how a gmail-nightly question is answered until a card path exists.
const READ_ONLY_NOTE = "Read-only here: answer by replying to the decision email with its nonce. "
  + "Card answers for mail are not built yet.";

const NOTE_HINT = "A note is not sent when you tap an option on this card. To send one, tap Back on the "
  + "confirm sheet, type the note, then press Answer.";

// The panel: the item's card (card.js fills the page's slots; a laptop permission's exact text is the face,
// any other raw body sits under Details) and the answer form. Also redrawn after a stale answer.
function renderPanel(item) {
  hideConfirm();
  current = item;
  chosen = null;
  const laptop = item.source === LAPTOP_SOURCE;
  // Hubs build Phase 7b: a read-only card (a gmail-nightly question) shows its options but is answered by email
  const readOnly = cardOf(item).read_only === true;
  const answerable = item.state === "needs-owner" && !readOnly;
  if (zoom && (!zoom.itemId || zoom.itemId !== item.id)) closeZoom();
  cardCtl = fillCard({
    title: $("panel-title"), meta: $("panel-meta"), why: $("panel-why"), face: $("panel-body"),
    options: $("options"), details: $("panel-details"), images: $("panel-images"), links: $("panel-links"),
  }, cardOf(item), item, { onPick: choose, onZoom: (list, i) => openZoom(list, i, item.id) });
  renderPlacement(item);
  $("panel-laptop").textContent = laptop ? laptopMeta(item) : "";
  $("panel-laptop").hidden = !laptop;
  const denyOnly = laptop && (item.extra || {}).voice_allowable === false;
  $("panel-laptop-note").textContent = denyOnly ? DENY_ONLY_NOTE : "";
  $("panel-laptop-note").hidden = !denyOnly;
  for (const btn of cardCtl.buttons) btn.disabled = !answerable;
  replyBtn = laptop ? cardCtl.reply : null;
  if (replyBtn) replyBtn.disabled = true;  // until the answer box has text
  $("panel-options").disabled = !answerable;
  $("panel-options").hidden = !answerable && !(readOnly && item.state === "needs-owner");   // read-only: shown, disabled
  $("answer-text").value = "";
  // Hearth S1: an option tap on a card_only card sends no note; say so beside the field (the field stays enabled).
  const hint = cardOf(item).card_only === true && !readOnly;
  $("note-hint").textContent = hint ? NOTE_HINT : "";
  $("note-hint").hidden = !hint;
  $("answer-btn").disabled = true;
  $("answer-btn").textContent = "Answer";
  // After an answer the item is closed: its redraws keep the answer's result line.
  const kept = answered && answered.id === item.id && !answerable ? answered : null;
  const result = $("panel-result");
  result.className = kept ? kept.cls : "result";
  result.textContent = kept ? kept.text : answerable ? ""
    : readOnly && item.state === "needs-owner" ? READ_ONLY_NOTE : `This item is ${item.state}; nothing to answer.`;
}

// card.js calls this for a pressed option (it has already set aria-pressed). It is the one pick path: there
// is no document delegate, so a click is never counted twice.
function choose(id) {
  if (!cardCtl || $("panel-options").disabled) return;
  hideConfirm();   // a new pick: the payload shown was for the old one
  chosen = id;
  cardCtl.press(id);
  $("answer-btn").disabled = false;
  // The phone's one Answer button names the pick: "Answer: Hold".
  if (PHONE) $("answer-btn").textContent = `Answer: ${pickLabel(id)}`;
  // Hearth S1: on a card_only card an option tap (not Reply) sends the probe at once; its 409 `confirm` raises
  // the sheet. A card without the field (an older box) keeps today's path: the tap only selects.
  // The probe needs the rendered stamp (`updated`: a stale flag answers 409 stale); without one, the 4-step path.
  // Hubs Phase 6: an option in the card's text_options (a release card's Ask for changes) works like Reply: no probe on
  // the tap, and Answer waits for text; then the usual 409 confirm and sheet.
  if (isTextOption(id)) {
    $("answer-btn").disabled = !$("answer-text").value.trim();
    return;
  }
  if (id !== TEXT_OPTION && cardOf(current).card_only === true && typeof current.updated === "string") probe(id);
}

function isTextOption(id) {
  const list = current && cardOf(current).text_options;
  return Array.isArray(list) && list.includes(id);
}

// The label of option `id` on the open card ("Reply" for the free-text option).
function pickLabel(id) {
  if (id === TEXT_OPTION) return "Reply";
  const option = ((current && cardOf(current).options) || []).find((o) => o && o.id === id);
  return (option && option.label) || id;
}

// The probe: the same answer POST with no note and no `confirm`. The server refuses a card-only item before
// any write (409 `confirm`) and checks `updated` first (409 `stale`), so it never commits (ledger R8).
// One probe in flight; a tap meanwhile only moves `chosen`, and when the reply comes back for an older pick it is
// dropped (sendAnswer's `pick`) and the latest pick is probed.
let probing = false;
async function probe(optionId) {
  if (probing || !current || typeof current.updated !== "string") return;
  const id = current.id;
  probing = true;
  try {
    await sendAnswer({ option_id: optionId, text: "", updated: current.updated }, { id, pick: optionId });
  } finally {
    probing = false;
  }
  if (current && current.id === id && chosen && chosen !== optionId && chosen !== TEXT_OPTION
      && cardOf(current).card_only === true && !pendingConfirm) {
    await probe(chosen);
  }
}

// -- card-only confirm (Plan 5a) ---------------------------------------------------
// A card-only answer comes back 409 `confirm` with the exact payload: the panel in the answer form shows it
// as a text node, Confirm resends the same option / text / updated with confirm = SHA-256 hex of that payload,
// Back closes the panel and sends nothing. The desk and the phone share this path.
// Hearth (G3): the panel is a bottom sheet on the phone; Confirm names the pick ("Confirm: <label>"); the
// digest line shows the first 12 hex of what Confirm sends; any Confirm within CONFIRM_GUARD_MS of the sheet
// appearing (or re-appearing with changed text) is ignored; a swipe down on the sheet is Back. When a Confirm
// meets a 409 `confirm` with a different payload, the sheet stays up: the banner, the old payload struck, the
// new one and its digest.
const CONFIRM_HEADING = "This is exactly what will happen:";
const CHANGED_BANNER = "This card changed. Read the new text before you confirm.";
const CARD_ONLY_NOTE = "answer on the desk";
const CONFIRM_GUARD_MS = 400;
const SWIPE_BACK_PX = 60;
let confirmCtl = null;       // {box, banner, old, payload, digest, ok, back}, built once inside the answer form
let pendingConfirm = null;   // {req, text, payload} while the panel is open
let confirmShownAt = 0;      // Date.now() when the sheet last appeared (or re-appeared changed)
let confirmSending = false;  // a Confirm resend in flight
// Final review I1: the 400 ms guard is a clock, and a held Enter outlasts it (autorepeat clicks a focused
// Confirm). So a keyboard activation of Confirm counts only when its key went down after the sheet appeared:
// `keyDownAt[key]` is when a key first went down (kept while it is held, cleared on keyup or blur), and an
// autorepeat keydown (`ev.repeat`) never counts. `keyBlocked` drops the click a blocked key would still make.
const CONFIRM_KEYS = new Set(["Enter", " ", "Spacebar"]);
const keyDownAt = {};
let keyBlocked = false;
// The page's one document keydown listener (below, with deskKey) calls this for a key pressed anywhere; Confirm's
// own keydown calls it first for a key pressed on Confirm.
function noteKeyDown(ev) {
  if (ev && typeof ev.key === "string" && !(ev.key in keyDownAt)) keyDownAt[ev.key] = Date.now();
}
document.addEventListener("keyup", (ev) => {   // bubble phase: Confirm's own keyup reads the time first
  if (ev && typeof ev.key === "string") delete keyDownAt[ev.key];
});
if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
  window.addEventListener("blur", () => { for (const k of Object.keys(keyDownAt)) delete keyDownAt[k]; });
}

// A key on Confirm: Enter clicks on keydown, Space on keyup; either is refused when held from before the sheet.
function confirmKey(ev) {
  if (!ev || !CONFIRM_KEYS.has(ev.key)) return;
  if (ev.type === "keydown") noteKeyDown(ev);
  const at = keyDownAt[ev.key];
  if (ev.repeat || at === undefined || at < confirmShownAt) {
    keyBlocked = true;
    ev.preventDefault();
  } else if (ev.type === "keydown") {
    keyBlocked = false;   // a fresh press, after the sheet appeared
  }
}

function confirmPanel() {
  if (confirmCtl) return confirmCtl;
  const banner = el("p", { class: "confirm-changed", id: "confirm-changed", role: "alert" }, CHANGED_BANNER);
  const old = el("del", { class: "confirm-old", id: "confirm-old" });
  const payload = el("p", { class: "confirm-payload", id: "confirm-payload" });
  const digest = el("p", { class: "confirm-digest", id: "confirm-digest" });
  const ok = el("button", { type: "button", class: "primary", id: "confirm-ok" }, "Confirm");
  const back = el("button", { type: "button", class: "secondary", id: "confirm-back" }, "Back");
  ok.addEventListener("click", confirmSend);
  ok.addEventListener("keydown", confirmKey);
  ok.addEventListener("keyup", confirmKey);
  back.addEventListener("click", hideConfirm);
  banner.hidden = true;
  old.hidden = true;
  const box = el("div", { class: "confirm", id: "confirm-panel", role: "group", "aria-labelledby": "confirm-h" },
    banner, el("p", { class: "confirm-h", id: "confirm-h" }, CONFIRM_HEADING), old, payload, digest,
    el("div", { class: "confirm-actions" }, back, ok));
  box.hidden = true;
  let startY = null;
  box.addEventListener("touchstart", (ev) => {
    const t = (ev.touches && ev.touches[0]) || (ev.changedTouches && ev.changedTouches[0]);
    startY = t && !(box.scrollTop > 0) ? t.clientY : null;   // a scroll inside the sheet is not Back
  });
  box.addEventListener("touchend", (ev) => {
    const t = ev.changedTouches && ev.changedTouches[0];
    if (startY !== null && t && t.clientY - startY > SWIPE_BACK_PX) hideConfirm();
    startY = null;
  });
  // the phone's scrim under the sheet (desk.css); a tap on it is Back, and it keeps taps off the card
  const scrim = el("div", { class: "confirm-scrim", id: "confirm-scrim", "aria-hidden": "true" });
  scrim.hidden = true;
  scrim.addEventListener("click", hideConfirm);
  $("answer-form").append(scrim, box);
  confirmCtl = { box, banner, old, payload, digest, ok, back, scrim };
  return confirmCtl;
}

// The panel shows the payload; the digest covers the box's confirm_text (card question, why, payload).
// An older box sends no confirm_text and hashes the payload alone. `previous` is the payload the sheet
// showed before (a Confirm that met a changed card): struck through under the banner when it differs.
function showConfirm(req, payload, text, previous, id = current && current.id) {
  const ctl = confirmPanel();
  const { confirm: _sent, ...base } = req;
  const hashed = text ?? payload;
  // H4/H7 "shown text = hashed text": the sheet shows what the digest covers (confirm_text; an older box's payload)
  const shown = { req: base, text: hashed, payload: hashed, id };   // `id`: the item this text is for
  keyBlocked = false;   // a key refused on an earlier sheet must not drop the click on this one
  pendingConfirm = shown;
  const changed = typeof previous === "string" && previous !== hashed;
  ctl.banner.hidden = !changed;
  ctl.old.hidden = !changed;
  ctl.old.replaceChildren(document.createTextNode(changed ? previous : ""));
  ctl.payload.replaceChildren(document.createTextNode(hashed));
  ctl.digest.replaceChildren();
  ctl.ok.replaceChildren(document.createTextNode(`Confirm: ${pickLabel(base.option_id)}`));
  ctl.ok.disabled = false;
  ctl.box.hidden = false;
  ctl.scrim.hidden = false;
  confirmShownAt = Date.now();
  // Hearth B4: on the desk, focus starts on Confirm (a visible ring); Enter on it is a native click, so the
  // 400 ms guard covers a held or doubled Enter.
  if (deskKeysOn()) focusOn(ctl.ok);
  $("answer-btn").disabled = true;   // Confirm or Back first
  $("panel-result").className = "result";
  $("panel-result").textContent = "";
  sha256Hex(hashed).then((hex) => {
    if (pendingConfirm === shown) ctl.digest.replaceChildren(document.createTextNode(`Digest ${hex.slice(0, 12)}`));
  }, () => {});
}

function hideConfirm() {
  pendingConfirm = null;
  if (!confirmCtl) return;
  confirmCtl.box.hidden = true;
  confirmCtl.scrim.hidden = true;
  confirmCtl.payload.replaceChildren();
  confirmCtl.old.replaceChildren();
  confirmCtl.digest.replaceChildren();
  confirmCtl.banner.hidden = true;
  confirmCtl.old.hidden = true;
  if (current && chosen) $("answer-btn").disabled = false;
}

async function confirmSend(ev) {
  if (!pendingConfirm || !current || confirmSending) return;
  if (keyBlocked && ev && ev.detail === 0) return;   // the click of a held key (confirmKey refused it)
  if (Date.now() - confirmShownAt < CONFIRM_GUARD_MS) return;   // a held, doubled or stray tap
  const shown = pendingConfirm;
  if (shown.id !== current.id) {   // never confirm one card's payload against another
    hideConfirm();
    return;
  }
  const { req, text } = shown;
  confirmCtl.ok.disabled = true;
  let confirm;
  try {
    confirm = await sha256Hex(text);
  } catch (err) {   // no digest, no send: Confirm stays usable and the line says why
    if (pendingConfirm !== shown || !current || current.id !== shown.id) return;
    confirmCtl.ok.disabled = false;
    $("panel-result").className = "result error";
    $("panel-result").textContent = `Not saved: ${(err && err.message) || "no digest"}`;
    return;
  }
  if (pendingConfirm !== shown || !current || current.id !== shown.id) return;   // Back, a pick, a card, meanwhile
  confirmSending = true;
  try {
    // the sheet stays up until the reply; it posts to the item the sheet is for
    await sendAnswer({ ...req, confirm }, { previous: shown.payload, id: shown.id });
  } finally {
    confirmSending = false;
  }
}

// SHA-256 hex of a string's UTF-8 bytes. crypto.subtle exists only in a secure context (https or localhost);
// the desk is also opened over plain http on the tailnet, so a small local SHA-256 stands in there.
async function sha256Hex(text) {
  const bytes = new TextEncoder().encode(text);
  const subtle = globalThis.crypto && globalThis.crypto.subtle;
  if (subtle && typeof subtle.digest === "function") {
    try {
      return toHex(new Uint8Array(await subtle.digest("SHA-256", bytes)));
    } catch (_) { /* the local one below */ }
  }
  return toHex(sha256Bytes(bytes));
}

function toHex(bytes) {
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

const SHA256_K = new Uint32Array([
  0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
  0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
  0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
  0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
  0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
  0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
  0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
  0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
]);

function sha256Bytes(msg) {
  const h = new Uint32Array([0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
    0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19]);
  const len = msg.length;
  const total = Math.ceil((len + 9) / 64) * 64;
  const data = new Uint8Array(total);
  data.set(msg);
  data[len] = 0x80;
  const view = new DataView(data.buffer);
  view.setUint32(total - 8, Math.floor(len / 0x20000000));   // the bit length, high word
  view.setUint32(total - 4, (len << 3) >>> 0);                 // low word
  const w = new Uint32Array(64);
  const rotr = (x, n) => (x >>> n) | (x << (32 - n));
  for (let off = 0; off < total; off += 64) {
    for (let i = 0; i < 16; i++) w[i] = view.getUint32(off + i * 4);
    for (let i = 16; i < 64; i++) {
      const x = w[i - 15];
      const y = w[i - 2];
      const s0 = rotr(x, 7) ^ rotr(x, 18) ^ (x >>> 3);
      const s1 = rotr(y, 17) ^ rotr(y, 19) ^ (y >>> 10);
      w[i] = (w[i - 16] + s0 + w[i - 7] + s1) >>> 0;
    }
    let [a, b, c, d, e, f, g, k] = h;
    for (let i = 0; i < 64; i++) {
      const t1 = (k + (rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25)) + ((e & f) ^ (~e & g)) + SHA256_K[i] + w[i]) >>> 0;
      const t2 = ((rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22)) + ((a & b) ^ (a & c) ^ (b & c))) >>> 0;
      k = g; g = f; f = e; e = (d + t1) >>> 0; d = c; c = b; b = a; a = (t1 + t2) >>> 0;
    }
    h[0] += a; h[1] += b; h[2] += c; h[3] += d; h[4] += e; h[5] += f; h[6] += g; h[7] += k;
  }
  const out = new Uint8Array(32);
  const ov = new DataView(out.buffer);
  for (let i = 0; i < 8; i++) ov.setUint32(i * 4, h[i]);
  return out;
}

async function answer(event) {
  event.preventDefault();
  if (!current || !chosen) return;
  if (chosen === TEXT_OPTION && current.source === LAPTOP_SOURCE && !$("answer-text").value.trim()) return;
  if (isTextOption(chosen) && !$("answer-text").value.trim()) return;   // Hubs Phase 6: text_options need text
  // `updated` is the stamp of the item as rendered: a change since then answers 409 stale.
  await sendAnswer({ option_id: chosen, text: $("answer-text").value, updated: current.updated });
}

// One answer POST: the form's, the probe (an option tap on a card_only card), or Confirm's resend of the same
// request with `confirm` (`previous`: the payload its sheet showed, which stays up until the reply).
// The reply belongs to the item it was sent for (`id`) and, for a probe, to the pick it was sent for (`pick`): a
// reply that comes back after the owner opened another card, went back to the list or picked another option is
// dropped, so a late 409 never raises a sheet over the wrong card (Confirm would post that card's payload).
async function sendAnswer(req, { previous, id = current && current.id, pick } = {}) {
  if (!id) return null;
  const result = $("panel-result");
  const btn = $("answer-btn");
  btn.disabled = true;
  // v0.14.4: the tap shows at once; the line and the button go back when the reply (or the timeout) comes
  const label = btn.textContent;
  btn.textContent = SENDING;
  result.className = "result";
  result.textContent = SENDING;
  const mine = () => Boolean(current) && current.id === id;
  try {
    const { status: code, data: body } = await post(`/api/items/${encodeURIComponent(id)}/answer`, req);
    if (!mine()) return null;   // another card, or the list, by now: this reply is not for what is on screen
    if (pick !== undefined && chosen !== pick) {   // a newer pick: its probe follows (probe())
      $("answer-btn").disabled = !chosen;
      if (code === 200) await load();   // the old pick committed after all: the lists learn it, never silent
      return null;
    }
    // Plan 5a: a card-only item. The desk and the phone confirm the exact payload; a TV session is refused.
    if (code === 409 && body && body.error === "confirm" && typeof body.payload === "string") {
      showConfirm(req, body.payload, typeof body.confirm_text === "string" ? body.confirm_text : undefined,
        previous, id);
      return null;
    }
    if (previous !== undefined) hideConfirm();   // the resend's reply is not another confirm
    if (code === 409 && body && body.error === "stale") {
      await staleAnswer(id);
      return null;
    }
    if (code === 409 && body && body.error === "card-only" && typeof body.payload === "string") {
      result.className = "result error";
      result.textContent = `${body.payload} (${CARD_ONLY_NOTE})`;
      $("answer-btn").disabled = !chosen;
      return;
    }
    if (code !== 200 || !body) {
      throw new Error((body && body.error) + (body && body.state ? ` (${body.state})` : ""));
    }
    // review 0.14.4: the answer is in from here on; a slow follow-up read must never say "Not saved"
    let status = null;
    try {
      status = await getJSON("/api/status");
    } catch (_) { status = null; }
    if (!mine()) {   // answered, but the owner has moved on: the lists still learn it
      await load().catch(loadError);
      return null;
    }
    const line = status && Array.isArray(status.ledger) ? [...status.ledger].reverse().find((l) => l.includes(id)) : null;
    result.className = body.queue_file ? "result error" : "result";
    let note = "";
    if (body.queue_file) note = `\nSaved, but the queue file was ${body.queue_file}`;
    else if (body.queue_branch) note = `\nQueue file projected on branch ${body.queue_branch}, uncommitted.`;
    result.textContent = (line || "answered") + note;
    $("panel-options").disabled = true;
    // The answer is in: nothing stays pressed (so a later change frame may redraw the panel, C13) and the
    // result line is kept across those redraws.
    // The sent note goes too: a note left in the box would hold every later redraw back.
    answered = { id, text: result.textContent, cls: result.className };
    const picked = (cardOf(current).options || []).find((o) => o && o.id === req.option_id);
    const pickedWord = picked ? String(picked.label || picked.id) : "";
    chosen = null;
    $("answer-text").value = "";
    $("answer-btn").textContent = "Answer";
    current = body;
    try {
      await load();
    } catch (err) {
      loadError(err);   // saved; the list is behind until the next good load (the connection line says so)
    }
    const fresh = items.find((i) => i.id === body.id);
    if (fresh && current && current.id === fresh.id) current = fresh;
    refreshLane();  // closing an item stops its lane
    // v0.14.5: on the phone an answer that settled the item goes back to the list by itself (saves the Back tap).
    // Not while a lane runs for it (the card shows its progress), nor once the owner has moved on.
    const settled = !fresh || (fresh.state !== "needs-owner" && fresh.state !== "in-progress");
    if (PHONE && settled) {
      const token = answered;   // review 0.14.5: a reopen of the same card makes a new `answered`, never bounced
      setTimeout(() => {
        if (screenNow !== "card" || answered !== token || !mine() || sheetOpen) return;
        cardBack();
        showNote(pickedWord ? `Answered: ${pickedWord}` : "Answered");
      }, AUTO_BACK_MS);
    }
  } catch (err) {
    if (!mine()) return null;   // the error is about a card no longer on screen
    if (previous !== undefined) hideConfirm();
    result.className = "result error";
    if (err && err.name === "TimeoutError") {
      // review 0.14.4: the box may still be writing it (a lane stop behind the answer waits for its wrap-up)
      result.textContent = "No answer from the box yet; it may still be saving. Check the list before answering again.";
      load().catch(loadError);
    } else if (err && err.name === "TypeError") {
      result.textContent = `Not saved: ${netText(err)}. Check the connection, then tap Answer again.`;
    } else {
      result.textContent = `Not saved: ${err.message}`;
    }
    $("answer-btn").disabled = !chosen;
  } finally {
    if (mine()) {   // a reply for a card no longer on screen leaves that screen's lines alone
      if (btn.textContent === SENDING) btn.textContent = label === SENDING ? "Answer" : label;
      if (result.textContent === SENDING) result.textContent = "";
    }
  }
  return null;
}
const SENDING = "Sending…";

// The item changed after the panel was drawn: reload, redraw it, and ask again.
async function staleAnswer(id) {
  await load();
  const fresh = items.find((i) => i.id === id);
  if (fresh && current && current.id === id) renderPanel(fresh);
  const result = $("panel-result");
  result.className = "result error";
  result.textContent = "This item changed; check it and answer again.";
}

// -- placement (Plan 5e) ---------------------------------------------------
// Where the lane runs and why, the needs chips (edited with a prompt for a comma list) and Move to
// laptop / box. A POST redraws only this slot from the reloaded row; errors read like the lane actions'.
// The capability words come from /api/status (the config's surface), never from a list in this file.
const needsPrompt = () => `Needs (comma list: ${((lastStatus && lastStatus.capability_words) || []).join(", ")})`;
let placeCtl = null;     // fillPlacement's {edit, move, result} for the open card
let placePosting = false;

function renderPlacement(item) {
  placeCtl = fillPlacement($("panel-placement"), item.placement, { onEditNeeds: editNeeds, onMove: moveTo });
  placeButtons();
}

function placeButtons() {
  if (!placeCtl) return;
  for (const b of [placeCtl.edit, placeCtl.move]) if (b) b.disabled = placePosting;
}

function placeResult(text, isError) {
  if (!placeCtl || !placeCtl.result) return;
  placeCtl.result.className = isError ? "result error" : "result";
  placeCtl.result.textContent = text;
}

async function placePost(action, path, body) {
  if (!current || placePosting) return false;
  const id = current.id;
  placePosting = true;
  placeButtons();
  placeResult(`${action}…`);
  let error = "";
  try {
    const { status, data } = await post(`/api/items/${encodeURIComponent(id)}/${path}`, body);
    if (status < 200 || status >= 300) error = (data && data.error) || `${action} failed: ${status}`;
  } catch (err) {
    error = `${action} failed: ${err.message}`;
  }
  placePosting = false;
  if (!current || current.id !== id) return false;   // the owner moved to another item meanwhile
  if (error) {
    placeButtons();
    placeResult(error, true);
    return false;
  }
  try {
    await load();
  } catch (_) { /* the next change frame reloads */ }
  const fresh = items.find((i) => i.id === id);
  if (current && current.id === id) {
    if (fresh) current = { ...current, placement: fresh.placement, extra: fresh.extra };
    renderPlacement(current);
  }
  return true;
}

function editNeeds(needs) {
  let text = null;
  try {
    text = window.prompt(needsPrompt(), needs.join(", "));
  } catch (_) {
    return;
  }
  if (text === null || !String(text).trim()) return;   // cancel or empty input: no change
  const words = [...new Set(String(text).split(",").map((w) => w.trim()).filter(Boolean))];
  placePost("needs", "needs", { needs: words });
}

async function moveTo(role) {
  if (await placePost(`move to ${roleWord(role)}`, "handoff", { to: role })) refreshLane();
}

// -- lane section --------------------------------------------------------
// One interval per open panel: one GET every 3 s while the panel is open and either the
// lane is busy (running or asking: transcript appends publish no event) or the event stream
// is down. An idle or stopped lane with the stream up waits for a lane change frame.
// Every GET/POST takes a token from laneSeq; a result is applied only for the item still open
// and only when its token is newer than laneApplied. A POST raises laneApplied when it starts
// (older GETs are dropped) and takes a fresh token when it answers (GETs started meanwhile lose).
const LANE_POLL_MS = 3000;
const REC = " (Recommended)";
let laneTimer = null;
let laneView = null;
let laneSeq = 0;
let laneApplied = 0;
let laneGet = null;       // token of the GET in flight for this panel, or null
let lanePosting = null;   // token of the POST in flight for this panel, or null
let laneCardKey = null;   // which prompt the pending card was built for
let lanePick = null;      // {question: Set(labels)} or {decision} for the pending card
let laneShown = [];       // JSON of each chat entry already rendered
let remoteHosts = new Set();  // lane hosts that run elsewhere and poll the box (status.hosts)

function laneUrl(action) {
  const base = `/api/items/${encodeURIComponent(current.id)}/lane`;
  return action ? `${base}/${action}` : base;
}

function openLane(item) {
  closeLane();
  laneView = null;
  laneCardKey = null;
  laneShown = [];
  laneApplied = ++laneSeq;  // anything still in flight for the previous panel is dropped
  laneGet = null;
  lanePosting = null;
  $("lane-chat").replaceChildren();
  $("lane-pending").replaceChildren();
  $("lane-pending").hidden = true;
  $("lane-status").textContent = "Loading lane…";
  $("lane-budget").hidden = true;
  $("lane-text").value = "";
  laneResult("");
  // v0.13.0 G14 (Task 19): the task's lane mode beside Start, ask (default) or auto; its next start copies it
  $("lane-mode").replaceChildren(taskModeChips(item, { post, onSet: () => { load().catch(() => {}); } }));
  laneButtons();
  const id = item.id;
  laneTimer = setInterval(() => {
    if (current && current.id === id && (!streamUp || laneBusy(laneView))) refreshLane();
  }, LANE_POLL_MS);
  refreshLane();
}

// A lane whose transcript can grow without a lane event: running, or waiting on a prompt.
function laneBusy(view) {
  const lane = view && view.lane;
  return Boolean(lane) && (lane.state === "running" || Boolean(lane.pending));
}

function closeLane() {
  if (laneTimer !== null) clearInterval(laneTimer);
  laneTimer = null;
}

// Apply a result only for the item still open and only if nothing newer was applied.
function laneFresh(id, seq) {
  return Boolean(current) && current.id === id && seq > laneApplied;
}

async function refreshLane() {
  if (!current || laneGet !== null || lanePosting !== null) return;
  const id = current.id;
  const seq = ++laneSeq;
  laneGet = seq;
  try {
    const view = await getJSON(laneUrl());
    if (laneFresh(id, seq)) {
      laneApplied = seq;
      renderLane(view);
    }
  } catch (err) {
    if (laneFresh(id, seq)) laneResult(`Lane not loaded: ${err.message}`, true);
  } finally {
    if (laneGet === seq) laneGet = null;
  }
}

function laneResult(text, isError) {
  const r = $("lane-result");
  r.className = isError ? "result error" : "result";
  r.textContent = text;
}

async function lanePost(action, body) {
  if (!current || lanePosting !== null) return false;
  const id = current.id;
  const started = ++laneSeq;
  laneApplied = started;  // GETs already in flight are older than this POST: drop them
  lanePosting = started;
  laneButtons();
  laneResult(`${action}…`);
  const mine = () => lanePosting === started && Boolean(current) && current.id === id;
  try {
    const { status, data } = await post(laneUrl(action), body);
    load().catch(() => {});  // lane_state / needs_you on the rows follow the lane
    if (!mine()) return false;  // the owner moved to another item meanwhile
    if (status < 200 || status >= 300) {
      laneResult((data && data.error) || `${action} failed: ${status}`, true);
      return false;
    }
    laneResult("");
    // Every lane POST answers with the fresh view; it supersedes GETs started meanwhile.
    const seq = ++laneSeq;
    lanePosting = null;
    if (data && "transcript" in data) {
      laneApplied = seq;
      renderLane(data);
    } else {
      await refreshLane();
    }
    return true;
  } catch (err) {
    if (mine()) laneResult(`${action} failed: ${err.message}`, true);
    return false;
  } finally {
    if (lanePosting === started) lanePosting = null;
    if (current && current.id === id) laneButtons();
  }
}

// The lane's host runs elsewhere and takes Start/Stop as requests, connected or not.
function laneRemote(view) {
  const lane = view && view.lane;
  return remoteHosts.has((lane && lane.host) || (current && projectHosts[current.project]));
}

// Start/Stop visibility and the busy state, from the last view.
function laneButtons() {
  const view = laneView;
  const lane = view && view.lane;
  const live = Boolean(lane) && lane.state !== "stopped";
  const noRunner = !view || (view.offline && !lane && !view.budget);
  const away = !view || (view.offline && !laneRemote(view));
  $("lane-start").hidden = away || live;
  $("lane-stop").hidden = away || !live || lane.state === "stop_requested";
  for (const id of ["lane-start", "lane-stop", "lane-send"]) $(id).disabled = lanePosting !== null || noRunner;
  $("lane-text").disabled = noRunner;
}

async function laneSend(event) {
  event.preventDefault();
  const box = $("lane-text");
  const text = box.value.replace(/[\r\n]+$/, "");
  if (!text.trim()) {
    laneResult("Type a message first.", true);
    return;
  }
  if (await lanePost("send", { text })) box.value = "";
}

function laneStatusText(view) {
  const lane = view.lane;
  if (lane && lane.state === "requested") return `Lane requested: waiting for the ${lane.host}.`;
  if (lane && lane.state === "stop_requested") return `Lane stopping: waiting for the ${lane.host}.`;
  if (lane && lane.state === "stopped" && laneStale(view.transcript)) {
    return `Lane stopped: the ${lane.host} did not pick this up in 24 h.`;
  }
  if (view.offline) {
    if (!lane && !view.budget) return "Lanes are not running on this desk.";
    const host = (lane && lane.host) || projectHosts[current.project] || "unknown";
    return `Lane offline (host ${host}); messages are queued until that host runs.`;
  }
  if (!lane) return "No lane yet.";
  if (lane.state === "running") return "Lane running…";
  if (lane.state === "stopped") return "Lane stopped; your next message resumes it.";
  const turns = lane.turns === 1 ? "1 turn" : `${lane.turns || 0} turns`;
  return `Lane ${lane.state} on ${lane.host} · ${turns}`;
}

// The last note says the remote host never took the start request (the box's 24 h stale).
function laneStale(transcript) {
  const notes = (transcript || []).filter((e) => e.kind === "note");
  return notes.length > 0 && String(notes[notes.length - 1].text || "").startsWith("lane request stale");
}

// v0.12.0 D6: "usage $a of $b" (API-equivalent USD today) when the project has a usage ceiling; "" when off.
function laneUsageText(view) {
  const u = view && view.usage;
  if (!u || typeof u.today !== "number" || typeof u.ceiling !== "number" || !(u.ceiling > 0)) return "";
  return `usage $${u.today.toFixed(2)} of $${u.ceiling.toFixed(2)}`;
}

function renderLane(view) {
  const before = laneView;
  laneView = view;
  const lane = view.lane;
  $("lane-status").textContent = laneStatusText(view);
  const budget = $("lane-budget");
  const parts = [];
  if (view.budget) {
    parts.push(`${view.budget.live} of ${view.budget.max} live · ${view.budget.today} of ${view.budget.ceiling} starts today`);
  }
  const usage = laneUsageText(view);
  if (usage) parts.push(usage);
  budget.hidden = !parts.length;
  budget.textContent = parts.join(" · ");
  laneButtons();
  renderPending(view);
  renderChat(view.transcript || []);
  // A prompt appeared or went away: refresh the bands so "needs you" and the chip follow.
  const had = Boolean(before && before.lane && before.lane.pending);
  if (before && had !== Boolean(lane && lane.pending)) load().catch(() => {});
}

// -- pending prompt card
function renderPending(view) {
  const box = $("lane-pending");
  const lane = view.lane;
  const prompt = lane && lane.pending;
  if (!prompt) {
    box.hidden = true;
    box.replaceChildren();
    laneCardKey = null;
    return;
  }
  const key = `${prompt.id}|${lane.state === "stopped"}|${view.offline}`;
  if (key === laneCardKey) return;  // keep the owner's picks across polls
  if (!laneCardKey || !laneCardKey.startsWith(`${prompt.id}|`)) {
    lanePick = prompt.kind === "question" ? {} : { decision: null };
  }
  laneCardKey = key;
  const parts = [];
  if (prompt.kind === "question") {
    for (const [qi, q] of (prompt.questions || []).entries()) {
      const text = String(q.question || "");
      if (!lanePick[text]) lanePick[text] = new Set();
      const opts = [...(q.options || [])].map((o) => String(o.label || ""))
        .sort((a, b) => (b.endsWith(REC) ? 1 : 0) - (a.endsWith(REC) ? 1 : 0));
      const descs = Object.fromEntries((q.options || []).map((o) => [String(o.label || ""), o.description]));
      parts.push(el("div", { class: "lane-q", role: "group", "aria-labelledby": `lane-q-${qi}` },
        el("p", { id: `lane-q-${qi}`, class: "lane-q-text" },
          q.header ? el("span", { class: "chip" }, q.header) : null, " ", text,
          q.multiSelect ? el("span", { class: "lane-hint" }, " (pick any)") : null),
        el("div", { class: "options" }, ...opts.map((label) => {
          const rec = label.endsWith(REC);
          const shown = rec ? label.slice(0, -REC.length) : label;
          const btn = el("button", {
            type: "button", class: "opt", title: descs[label] || null,
            "aria-pressed": String(lanePick[text].has(label)),
          }, shown, rec ? el("span", { class: "rec" }, "recommended") : null);
          btn.addEventListener("click", () => pickAnswer(text, label, Boolean(q.multiSelect), btn));
          return btn;
        }))));
    }
  } else {
    const gate = gateCard(prompt.tool, prompt.input);
    if (gate) {   // v0.13.2: the effect is the title, the command and cwd sit under Details
      parts.push(el("p", { class: "lane-q-text gate-title" }, gate.title), ...[gateDetails(gate)].filter(Boolean));
    } else {
      parts.push(el("p", { class: "lane-q-text" }, "Lane wants to run ", el("code", null, prompt.tool)));
      parts.push(el("pre", { class: "lane-input" }, JSON.stringify(prompt.input || {}, null, 2)));
    }
    parts.push(el("div", { class: "options" }, ...["allow", "deny"].map((d) => {
      const btn = el("button", {
        type: "button", class: "opt", "data-decision": d,
        "aria-pressed": String(lanePick.decision === d),
      }, d === "allow" ? "Allow" : "Deny");
      btn.addEventListener("click", () => pickDecision(d));
      return btn;
    })));
    if (lane.state === "stopped") {
      parts.push(el("p", { class: "lane-hint" },
        "The lane stopped before you answered; your reply is sent as a message and the lane will ask again if it still needs this."));
    }
  }
  const note = el("input", { id: "lane-reply-text", type: "text", autocomplete: "off", maxlength: "2000" });
  const reply = el("button", { type: "button", class: "primary", id: "lane-reply" }, "Reply");
  reply.addEventListener("click", () => laneReply(prompt, note.value));
  parts.push(el("label", { for: "lane-reply-text" }, "Note (optional)"), note, reply);
  box.replaceChildren(el("p", { class: "lane-card-h" }, "The lane asks you"), ...parts);
  box.hidden = false;
  updateReplyButton(prompt);
}

function pickAnswer(question, label, multi, btn) {
  const set = lanePick[question];
  if (multi) {
    if (set.has(label)) set.delete(label); else set.add(label);
  } else {
    set.clear();
    set.add(label);
    for (const b of btn.parentNode.querySelectorAll(".opt")) b.setAttribute("aria-pressed", "false");
  }
  btn.setAttribute("aria-pressed", String(set.has(label)));
  updateReplyButton(laneView.lane.pending);
}

function pickDecision(decision) {
  lanePick.decision = decision;
  for (const b of $("lane-pending").querySelectorAll("[data-decision]")) {
    b.setAttribute("aria-pressed", String(b.dataset.decision === decision));
  }
  updateReplyButton(laneView.lane.pending);
}

function updateReplyButton(prompt) {
  const btn = $("lane-reply");
  if (!btn || !prompt) return;
  btn.disabled = prompt.kind === "question"
    ? !(prompt.questions || []).every((q) => lanePick[String(q.question || "")]?.size)
    : !lanePick.decision;
}

async function laneReply(prompt, text) {
  const body = { prompt_id: prompt.id, text };
  if (prompt.kind === "question") {
    body.answers = {};
    for (const q of prompt.questions || []) {
      const text = String(q.question || "");
      const labels = [...lanePick[text]];
      body.answers[text] = q.multiSelect ? labels : labels[0];
    }
  } else {
    body.decision = lanePick.decision;
  }
  const btn = $("lane-reply");
  if (btn) btn.disabled = true;
  const ok = await lanePost("reply", body);
  if (!ok) updateReplyButton(prompt);
}

// -- chat
function chatEntry(e) {
  const kind = e.kind;
  if (kind === "text") return el("li", { class: "assistant" }, el("p", null, e.text || ""));
  if (kind === "owner") {
    if (e.role === "context") {
      return el("li", { class: "owner context" }, el("details", null,
        el("summary", null, "Item context"), el("p", null, e.text || "")));
    }
    return el("li", { class: "owner" }, el("p", null, e.text || ""));
  }
  if (kind === "queued" || kind === "delivery") {
    return el("li", { class: "owner queued" }, el("p", null, "queued · ", queuedText(e)));
  }
  if (kind === "delivered") return el("li", { class: "meta" }, `delivered${e.error ? ` · ${e.error}` : ""}`);
  if (kind === "tool_use") {
    return el("li", { class: "tool" }, el("details", null,
      el("summary", null, e.name || "tool"), el("pre", null, String(e.input ?? ""))));
  }
  if (kind === "tool_result") {
    return el("li", { class: e.is_error ? "tool error" : "tool" }, el("details", null,
      el("summary", null, e.is_error ? "result · error" : "result"), el("pre", null, e.text || "")));
  }
  return el("li", { class: "meta" }, metaText(e));
}

function answerText(e) {
  if (e.decision) return e.decision;
  return Object.entries(e.answers || {})
    .map(([q, a]) => `${q}: ${Array.isArray(a) ? a.join(", ") : a}`).join("; ");
}

function queuedText(e) {
  if (!e.prompt_id) return e.text || "";
  const extra = e.text ? ` · ${e.text}` : "";
  return `reply ${answerText(e)}${extra}`;
}

function metaText(e) {
  const t = e.t ? new Date(e.t).toLocaleTimeString() : "";
  const at = t ? ` · ${t}` : "";
  switch (e.kind) {
    case "prompt":
      return e.prompt_kind === "permission"
        ? `lane asked to run ${e.tool}${at}`
        : `lane asked: ${(e.questions || []).map((q) => q.question).join("; ")}${at}`;
    case "answer":
      return `you answered ${answerText(e)}${e.text ? ` · ${e.text}` : ""}${at}`;
    case "result": {
      const bits = [e.is_error ? `turn ended: ${e.subtype}` : "turn done"];
      if (e.num_turns !== undefined && e.num_turns !== null) bits.push(e.num_turns === 1 ? "1 turn" : `${e.num_turns} turns`);
      if (typeof e.cost_usd === "number") bits.push(`$${e.cost_usd.toFixed(4)}`);
      return bits.join(" · ") + at;
    }
    case "system":
      return `system · ${e.subtype || ""}${at}`;
    case "note":
      return `note · ${e.text || ""}${at}`;
    default:
      return `${e.kind || "entry"}${at}`;
  }
}

function renderChat(transcript) {
  const chat = $("lane-chat");
  const keys = transcript.map((e) => JSON.stringify(e));
  // The transcript is a tail: append when what is shown is still its prefix, else rebuild.
  const prefix = laneShown.length <= keys.length && laneShown.every((k, i) => k === keys[i]);
  if (prefix && laneShown.length === keys.length) return;
  const nearEnd = chat.scrollHeight - chat.scrollTop - chat.clientHeight < 40;
  if (prefix) {
    chat.append(...transcript.slice(laneShown.length).map(chatEntry));
  } else {
    chat.replaceChildren(...transcript.map(chatEntry));
  }
  laneShown = keys;
  if (nearEnd || !prefix) chat.scrollTop = chat.scrollHeight;
}

document.addEventListener("click", (e) => {
  const rowBtn = e.target.closest(".row");
  if (rowBtn) {
    if (Date.now() < swipeUntil) return;   // v0.12.2 G4: the click a swipe's release makes is not a tap
    const item = items.find((i) => i.id === rowBtn.dataset.id);
    if (item && selecting) toggleSelect(item.id);   // v0.12.2 G5.1: in select mode a tap toggles the row
    else if (item) openPanel(item);
  }
});
document.addEventListener("input", (e) => {
  if (e.target === $("answer-text")) syncReply();
});
$("answer-form").addEventListener("submit", answer);
$("lane-compose").addEventListener("submit", laneSend);
$("lane-text").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); laneSend(e); }
});
$("lane-start").addEventListener("click", () => lanePost("start", {}));
$("lane-stop").addEventListener("click", () => lanePost("stop", {}));
// v0.16.0: the image zoom
$("zoom-close").addEventListener("click", () => closeZoom());
$("image-zoom").addEventListener("click", zoomLayerClick);
$("zoom-stage").addEventListener("pointerdown", zoomDown);
$("zoom-stage").addEventListener("pointermove", zoomMove);
for (const name of ["pointerup", "pointercancel"]) $("zoom-stage").addEventListener(name, zoomUp);
$("zoom-stage").addEventListener("wheel", zoomWheel, { passive: false });
$("zoom-stage").addEventListener("dblclick", zoomDouble);
$("panel-close").addEventListener("click", cardBack);   // cardBack = closePanel outside bulk Open's walk (G5.3)
$("card-back").addEventListener("click", cardBack);
// v0.12.2 G5: the bulk bar (shown by select mode only), and the release that ends a long press's click swallow (it
// bubbles here from any row)
$("bulk-bar").hidden = true;
$("bulk-answer").addEventListener("click", () => { bulkAnswer(); });
$("bulk-later").addEventListener("click", () => { bulkLater(); });
$("bulk-open").addEventListener("click", bulkOpen);
$("bulk-read").addEventListener("click", bulkRead);
for (const name of ["pointerup", "pointercancel", "touchend", "touchcancel"]) {
  document.addEventListener(name, pressRelease);
}
try {
  window.addEventListener("popstate", onPopState);   // G5.5: the system Back leaves select mode
} catch (_) { /* no window events here: Cancel and Esc still leave */ }
$("brief-back").addEventListener("click", () => showScreen("list"));
$("hold-undo").addEventListener("click", () => { undoHold(); });   // v0.12.2 G4: the hold strip's Undo
$("brief-link").addEventListener("click", () => showScreen("brief"));
$("tick-now").addEventListener("click", tickNow);
$("run-cmd").addEventListener("click", () => openRunSheet());
$("theme").addEventListener("click", toggleTheme);
// v0.12.2 G3.2: the template keeps the quiet-hours line, Notify, Theme and the layout link in #list-tools (under
// the phone's list, out of its 104 px sticky header). The desk and the TV page keep them in the header, where they
// were: put them back before the "?" button (the same order as before the move).
if (!PHONE) {
  const anchor = $("keys-btn");
  if (typeof anchor.before === "function") {
    for (const id of ["quiet-hours", "notify", "theme", "mode-switch"]) anchor.before($(id));
  }
  // v0.14.5: the live strip sits in the phone's glance panel; the desk keeps it in the list, where it was
  const panel = $("glance-panel");
  if (typeof panel.before === "function") panel.before($("live-strip"));
}
setInterval(refreshOrchestrator, 30000);  // the header line only: one GET

// -- the desk's keyboard layer (Hearth B4) ------------------------------------------------------------------
// Desk mode only (not the phone, not the desk inside the TV page). One document keydown listener; a handled key
// is preventDefault-ed. Ignored when the target is an input, textarea, select, button or contenteditable (Esc
// still works from a button: the sheet's Confirm holds the focus) and with Ctrl, Alt or Meta; letters
// case-insensitive. A single desk answer commits at once, as before; only the selection's bulk answer is held (u).
const KEYS = [
  ["J / K", "next / previous row"],
  ["1 – 9", "pick that option"],
  ["Enter", "answer"],
  ["Esc", "close the sheet, this list, the card"],
  ["D", "details"],
  ["L", "the lane message box"],
  ["/", "the project filter"],
  ["T", "talk"],
  ["X", "select / unselect this row"],
  ["Shift-J / Shift-K", "extend the selection down / up"],
  ["A", "act on the selection (focus its bar)"],
  ["U", "undo the held answer"],
  ["?", "these keys"],
];
const KEY_IGNORED = new Set(["INPUT", "TEXTAREA", "SELECT", "BUTTON"]);

function deskKeysOn() {
  const d = (document.documentElement && document.documentElement.dataset) || {};
  return d.mode === "desk" && !d.embed;
}

function focusOn(node) {
  try {
    node.focus({ preventScroll: true });
  } catch (_) { /* not focusable here */ }
}

function renderKeys() {
  const box = $("keys-legend");
  box.replaceChildren(el("h2", { class: "keys-h" }, "Keys"),
    el("dl", { class: "keys" }, ...KEYS.flatMap(([k, what]) => [el("dt", null, el("kbd", null, k)), el("dd", null, what)])));
}

function legendOpen() {
  return !$("keys-legend").hidden;
}

function toggleLegend(open = !legendOpen()) {
  $("keys-legend").hidden = !open;
  $("keys-btn").setAttribute("aria-expanded", String(open));
}

// The rows as the desk shows them: Needs you, In progress, then (while the fold is open) Blocked, Done today
// and Proposals.
function deskRows() {
  const fold = $("fold").open ? [...blockedList(), ...doneTodayList(), ...proposalList()] : [];
  return [...needsList(), ...flowList(), ...fold];
}

function moveRow(step) {
  const rows = deskRows();
  if (!rows.length) return false;
  const at = current && !$("panel").hidden ? rows.findIndex((i) => i.id === current.id) : -1;
  const next = at < 0 ? rows[0] : rows[Math.min(rows.length - 1, Math.max(0, at + step))];
  if (selecting) selCursor = next.id;   // v0.12.2 Task 6: x and Shift-J / Shift-K start from the row last moved to
  if (!current || current.id !== next.id || $("panel").hidden) openPanel(next);
  return true;
}

function cardOpen() {
  return Boolean(current) && !$("panel").hidden;
}

// v0.12.2 G5.5: Esc leaves select mode on the phone's list screen (a phone with a keyboard; the desk's Esc is
// deskKey's, after the sheet, the legend and the card). Not from inside a text field.
function selectEsc(ev) {
  if (!PHONE || !selecting || !ev || ev.key !== "Escape" || !$("card-screen").hidden) return false;
  const tag = ev.target && typeof ev.target.tagName === "string" ? ev.target.tagName.toUpperCase() : "";
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return false;
  exitSelect();
  return true;
}

// true when the key was the desk's (the listener then calls preventDefault)
function deskKey(ev) {
  if (!ev || !deskKeysOn() || ev.ctrlKey || ev.altKey || ev.metaKey) return false;
  const key = typeof ev.key === "string" ? (ev.key.length === 1 ? ev.key.toLowerCase() : ev.key) : "";
  const t = ev.target || {};
  const tag = typeof t.tagName === "string" ? t.tagName.toUpperCase() : "";
  if (t.isContentEditable === true) return false;
  if (KEY_IGNORED.has(tag) && !(key === "Escape" && tag === "BUTTON")) return false;
  const sheet = Boolean(pendingConfirm);
  switch (key) {
    case "j": return ev.shiftKey === true ? extendSelect(1) : moveRow(1);   // v0.12.2 G6: Shift extends the selection
    case "k": return ev.shiftKey === true ? extendSelect(-1) : moveRow(-1);
    case "x": {   // select or unselect the cursor row (the one last moved to, else the open card, else the first)
      const rows = deskRows();
      const at = rows.find((i) => i.id === selCursor) || rows.find((i) => cardOpen() && current.id === i.id) || rows[0];
      if (!at) return false;
      toggleSelect(at.id);
      return true;
    }
    case "a": return bulkFocus();
    case "u":
      if (!holdState) return false;
      undoHold();
      return true;
    case "Enter":
      if (!cardOpen() || !chosen || sheet || $("answer-btn").disabled) return false;
      answer(ev);   // the form's submit handler
      return true;
    case "Escape":
      if (sheet) {
        hideConfirm();
        focusOn($("panel"));   // the focus leaves the hidden Confirm for the card
      } else if (legendOpen()) toggleLegend(false);
      else if (cardOpen()) cardBack();   // closePanel, or bulk Open's next card (G5.3)
      else if (selecting) exitSelect();
      else return false;
      return true;
    case "d": {
      const box = cardOpen() && cardCtl && cardCtl.details;
      if (!box) return false;
      box.open = !box.open;
      return true;
    }
    case "l":
      if (!cardOpen() || $("lane").hidden) return false;
      focusOn($("lane-text"));
      return true;
    case "/": {
      const buttons = [...$("filter").children || []];
      const btn = buttons.find((b) => b.getAttribute && b.getAttribute("aria-pressed") === "true") || buttons[0];
      if (!btn) return false;
      focusOn(btn);
      return true;
    }
    case "t":
      if (!cardOpen() || !Recognition || $("talk-answer").hidden) return false;
      toggleTalk();
      return true;
    case "?":
      toggleLegend();
      return true;
    default:
      if (/^[1-9]$/.test(key)) {
        const btn = cardOpen() && cardCtl ? cardCtl.buttons[Number(key) - 1] : null;
        if (!btn || btn.disabled || $("panel-options").disabled) return false;
        choose(btn.dataset.option);
        return true;
      }
      return false;
  }
}

// -- events ----------------------------------------------------------------
// change frames are hints: a burst of them becomes one load() after CHANGE_DEBOUNCE_MS.
const CHANGE_DEBOUNCE_MS = 250;
let streamUp = false;
let wasDown = false;
let changeTimer = null;

function onFrame(frame) {
  if (thread && frame && (frame.type === "thread" || (frame.type === "change" && frame.kind === "session"))) {
    thread.onFrame(frame);   // Task 19: the open thread's frames, and a re-read when its record changed
  }
  if (!frame || frame.type !== "change") return;
  if (frame.kind === "lane" && current && frame.key === current.id) refreshLane();
  if (frame.kind === "session" && PHONE) loadSessions().catch(() => {});
  if (frame.kind !== "lane" && current && frame.key === current.id) panelDirty = true;
  if (changeTimer !== null) clearTimeout(changeTimer);
  changeTimer = setTimeout(() => {
    changeTimer = null;
    load().catch(() => {});
  }, CHANGE_DEBOUNCE_MS);
}

function onStreamState(state) {
  streamUp = state === "open";
  if (!streamUp) {
    wasDown = true;
    if (streamDownSince === null) streamDownSince = Date.now();
    if (connTimer !== null) clearTimeout(connTimer);
    connTimer = setTimeout(() => { connTimer = null; renderConn(); }, RECONNECT_SHOW_MS);
    return;
  }
  streamDownSince = null;
  renderConn();
  if (wasDown) {  // frames may have been missed while the stream was down
    wasDown = false;
    load().catch(softLoadError);
    if (current) refreshLane();
    if (thread && thread.sid) thread.resync().catch(() => {});   // Task 19: watch again, ?after=<last n>, partial
  }
}

// -- theme -------------------------------------------------------------------
// "Theme: light|dark" names the theme in use; a press flips it and keeps the choice (boot.js applies it on
// the next load). With storage off the toggle still works for this page. The embedded desk stays dark (C6).
const THEME_KEY = "dragonos_theme";

function themeNow() {
  const forced = document.documentElement?.dataset?.theme;
  if (forced === "dark" || forced === "light") return forced;
  try {
    return window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  } catch (_) {
    return "light";
  }
}

function themeLabel() {
  $("theme").textContent = `Theme: ${themeNow()}`;
}

function toggleTheme() {
  const next = themeNow() === "dark" ? "light" : "dark";
  if (document.documentElement) document.documentElement.dataset.theme = next;
  try {
    localStorage.setItem(THEME_KEY, next);
  } catch (_) { /* storage off: this page keeps the choice until it reloads */ }
  themeLabel();
}

// -- Notify me (Plan 5b, phone only) ---------------------------------------------------------------
// Shown only on a secure page with PushManager and Notification and a server key (GET /api/push/key not null).
// off "Notify me": a tap asks permission, subscribes with the key and POSTs the subscription; on "Notifications
// on": a tap unsubscribes and POSTs {endpoint}; blocked (permission denied): disabled. An existing
// subscription shows on and is POSTed again on every load (the server dedupes by endpoint).
const NOTIFY_LABELS = { off: "Notify me", on: "Notifications on", blocked: "Notifications blocked" };
let notifyKey = null;     // the server key as bytes, once offered
let notifyState = "off";

function showNotify(state) {
  notifyState = state;
  const btn = $("notify");
  btn.textContent = NOTIFY_LABELS[state];
  btn.disabled = state === "blocked";
  btn.dataset.state = state;
  btn.hidden = false;
}

// base64url (no padding) -> the bytes applicationServerKey takes
function keyBytes(text) {
  const b64 = text.replace(/-/g, "+").replace(/_/g, "/");
  const bin = atob(b64 + "=".repeat((4 - (b64.length % 4)) % 4));
  return Uint8Array.from(bin, (c) => c.charCodeAt(0));
}

const pushReady = () => "PushManager" in window && "Notification" in window;

// Hearth G3: "Quiet 22:00 to 07:00; major items still ring" from the key reply's quiet_hours; hidden when it is
// "" (or not a window) and while push is off on this page.
const QUIET_WINDOW = /^(\d{2}:\d{2})-(\d{2}:\d{2})$/;
function renderQuiet(spec) {
  const line = $("quiet-hours");
  const m = typeof spec === "string" ? QUIET_WINDOW.exec(spec) : null;
  line.textContent = m ? `Quiet ${m[1]} to ${m[2]}; major items still ring` : "";
  line.hidden = !m;
}

async function setupNotify() {
  renderQuiet("");
  if (!window.isSecureContext || !("serviceWorker" in navigator) || !pushReady()) return;
  let key = null;
  let quiet = "";
  try {
    ({ key, quiet_hours: quiet = "" } = await getJSON("/api/push/key"));
  } catch (_) {
    return;
  }
  if (typeof key !== "string" || !key) return;
  renderQuiet(quiet);
  notifyKey = keyBytes(key);
  if (Notification.permission === "denied") {
    showNotify("blocked");
    return;
  }
  showNotify("off");
  try {
    const sub = await (await navigator.serviceWorker.ready).pushManager.getSubscription();
    if (sub) {
      showNotify("on");
      post("/api/push/subscribe", sub.toJSON()).catch(() => {});
    }
  } catch (_) { /* no subscription to read: stays off */ }
}

// The page came back to the front (or out of the back/forward cache): the permission or the subscription may have
// changed in the browser settings. Re-read both; never POST again (setupNotify did that on load).
async function refreshNotify() {
  if (!notifyKey || !pushReady()) return;
  if (Notification.permission === "denied") {
    showNotify("blocked");
    return;
  }
  try {
    const sub = await (await navigator.serviceWorker.ready).pushManager.getSubscription();
    showNotify(sub ? "on" : "off");
  } catch (_) { /* cannot read it: the label stays */ }
}

async function toggleNotify() {
  const btn = $("notify");
  if (btn.disabled || !notifyKey) return;
  const was = notifyState;
  btn.disabled = true;   // one tap at a time
  try {
    if (was === "on") {
      const sub = await (await navigator.serviceWorker.ready).pushManager.getSubscription();
      if (sub) {
        const { endpoint } = sub;
        await sub.unsubscribe();
        await post("/api/push/unsubscribe", { endpoint });
      }
      showNotify("off");
      return;
    }
    // the permission prompt first, inside the tap (a browser may refuse it after an await)
    const permission = await Notification.requestPermission();
    if (permission !== "granted") {
      showNotify(permission === "denied" ? "blocked" : "off");
      return;
    }
    const reg = await navigator.serviceWorker.ready;
    const sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: notifyKey });
    const { status } = await post("/api/push/subscribe", sub.toJSON());
    if (status === 200) {
      showNotify("on");
    } else {   // the server did not keep it (push turned off since): drop it here too
      await sub.unsubscribe().catch(() => {});
      showNotify("off");
    }
  } catch (_) {
    showNotify(was);
  }
}

// -- #item=<id> (a notification tap) -------------------------------------------------------------------
// After the first load and on hashchange: open that item's card; the hash is cleared whether it is found or
// not (an item answered elsewhere is simply not in the list: the list stays, no error).
// v0.14.4: push.py sends the full id, nonce included (OPS-12@48cf4837): the "@" was refused here, so a tap on such a
// notice opened the list, not the card. Either form opens it now (openById's rule).
const ITEM_HASH = /^#item=([A-Za-z0-9._-]{1,80}(?:(?:@|%40)[A-Za-z0-9]{1,40})?)$/;
let firstLoaded = false;

function openFromHash() {
  const hash = globalThis.location?.hash || "";
  if (firstLoaded && sessionFromHash(hash)) {   // v0.13.0 G6: #session=<sid> opens that session's thread
    const sid = sessionFromHash(hash);
    try {
      history.replaceState(null, "", location.pathname + location.search);
    } catch (_) { /* no history: the hash stays */ }
    openThread(sid);
    return;
  }
  if (!firstLoaded || !hash.startsWith("#item=")) return;
  const m = ITEM_HASH.exec(hash);
  try {
    history.replaceState(null, "", location.pathname + location.search);
  } catch (_) { /* no history: the hash stays */ }
  const id = m ? m[1].replace("%40", "@") : "";
  const item = id && (items.find((i) => i.id === id) || items.find((i) => i.id === id.split("@")[0])
    || items.find((i) => i.id.split("@")[0] === id));
  if (item) openPanel(item);
}

try {
  window.addEventListener("hashchange", openFromHash);
} catch (_) { /* no window events here: the first load still reads the hash */ }

if (PHONE) {
  setupLiveness();
  $("notify").addEventListener("click", toggleNotify);
  try {
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible") {
        refreshNotify().catch(() => {});
        loadSessions().catch(() => {});
      }
    });
    window.addEventListener("pageshow", () => { refreshNotify().catch(() => {}); loadSessions().catch(() => {}); });
    window.addEventListener("focus", () => { loadSessions().catch(() => {}); });
  } catch (_) { /* no page events here: the label is read on load only */ }
  setupSpeech();
  setupThread();
  $("phone-list").hidden = false;
  $("phone-status").hidden = false;
  $("list-dock").hidden = false;
  $("brief-link").hidden = false;
  showScreen("list");
} else if (!EMBED) {
  setupSpeech();
} else {
  $("fold").open = true;   // the TV page keeps its lists in view (Plan 5e: unchanged); desk.css hides the summary
}
renderKeys();
document.addEventListener("keydown", (ev) => {
  noteKeyDown(ev);   // I1: when a key went down, for Confirm's held-key check
  if (zoomKey(ev) || selectEsc(ev) || deskKey(ev)) ev.preventDefault();
});
$("keys-btn").addEventListener("click", () => toggleLegend());
modeSwitch();
themeLabel();
try {
  window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", themeLabel);
} catch (_) { /* no media queries here: the label is set once */ }
// v0.14.4: a failed first load says so with Retry (connLine); the next good load clears it and opens #item=<id>
// (loaded()). The embedded desk keeps its old error line.
function firstLoad() {
  if (EMBED) {
    load().then(() => { firstLoaded = true; }, (err) => {
      document.querySelector("main").prepend(el("p", { class: "errors" }, `Desk failed to load: ${err.message}`));
    });
    return;
  }
  renderConn();
  load().catch(loadError);
}
if (!EMBED) {
  try {
    // the system Back restores the list's place itself (showScreen), never the browser
    if ("scrollRestoration" in history) history.scrollRestoration = "manual";
    // review 0.14.4: a reload (or a discarded tab coming back) on a screen or select entry starts on the list; step
    // off that entry so the next system Back is not a dead one
    const st = history.state;
    if (PHONE && st && (st.dragonosScreen || st.dragonosSelect)) {
      popsToIgnore += 1;
      history.back();
    }
  } catch (_) { /* no history */ }
  try {
    document.addEventListener("visibilitychange", () => { if (document.visibilityState === "visible") resume(); });
    window.addEventListener("pageshow", (ev) => { if (ev && ev.persisted) resume(); });
    window.addEventListener("online", resume);
  } catch (_) { /* no page events here */ }
}
if (!EMBED) {
  try { $("update-reload").addEventListener("click", () => { reloadForUpdate(); }); } catch (_) { /* no bar */ }
  if (PHONE) keepStorage();
}
if (EMBED) {
  // Inside the TV page: no hello (the cookie is the TV's session and must stay that), no stream (a tv
  // session has one, the TV's); the bands reload on a timer instead.
  firstLoad();
  setInterval(() => load().catch(() => {}), EMBED_RELOAD_MS);
} else {
  // Every /api route needs the session: the first load waits for the hello.
  setHello({ token: deviceToken(), device: VIEW, mode: VIEW });
  hello().catch(() => null).finally(() => {
    firstLoad();
    // v0.14.4: the server's keepalive comes every 15 s; 40 s of silence is a dead socket
    stream = openStream(onFrame, { onState: onStreamState, watchdogMs: 40000 });
    liveCtl = startLiveStrip($("live-strip"), getJSON, { onView: onLiveView });   // 0.14.5: the glance bar counts it
    if (PHONE) setupNotify().catch(() => {});
  });
}


// ==== v0.14.5: live pill, glance bar, one-tap row actions, notices fold (phone) ==================================

// querySelectorAll as a list, empty where the page has none (the node test pages)
function qsa(sel) {
  try { return Array.from(document.querySelectorAll(sel) || []); } catch (_) { return []; }
}

function clockOfMs(ms) {
  if (!ms) return "never";
  const d = new Date(ms);
  const pad = (n) => String(n).padStart(2, "0");
  return `${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

// What the page knows about its own link, in one word: live | reconnecting | offline | loading.
function linkState() {
  let online = true;
  try { online = navigator.onLine !== false; } catch (_) { online = true; }
  if (!listKnown) return loadFailed ? "offline" : "loading";
  if (loadFailed || !online) return "offline";
  const now = Date.now();
  if (softFail) return now - heardAt() >= OFFLINE_AFTER_MS ? "offline" : "reconnecting";   // v0.14.6
  // review 0.14.5: Live needs the stream open AND heard lately (the keepalive comes every 15 s). A stream that never
  // opened, or went quiet, counts as down from the last time the page heard the box.
  const heard = Math.max(lastSyncAt, (stream && stream.heard) || 0);
  let down = streamDownSince !== null ? now - streamDownSince : 0;
  if (stream && !stream.up) down = Math.max(down, now - heard);
  else if (stream && now - heard > SILENT_MS) down = Math.max(down, now - heard - SILENT_MS + RECONNECT_SHOW_MS);
  if (down >= RECONNECT_SHOW_MS) return down >= OFFLINE_AFTER_MS ? "offline" : "reconnecting";
  return "live";
}

function renderPill() {
  if (!PHONE) return;
  const pill = document.getElementById("live-pill");
  if (!pill) return;
  const state = linkState();
  const heard = Math.max(lastSyncAt, (stream && stream.heard) || 0);
  let text;
  if (refreshing) text = "Refreshing…";
  else if (Date.now() < flashUntil && state === "live") text = "Updated just now";
  else if (state === "live") {
    const s = Math.max(0, Math.round((Date.now() - heard) / 1000));
    text = `Live · checked ${s < 60 ? `${s} s` : `${Math.floor(s / 60)} m`} ago`;
  } else if (state === "reconnecting") text = `Reconnecting… · last sync ${clockOfMs(lastSyncAt)}`;
  else if (state === "offline") text = `Offline · last sync ${clockOfMs(lastSyncAt)}`;
  else text = "Loading…";
  const label = $("live-pill-text");
  if (label.textContent !== text) label.textContent = text;
  pill.hidden = false;
  pill.dataset.state = refreshing ? "refreshing" : state;
  pill.setAttribute("aria-label", `${text}. Tap to refresh.`);
  const root = document.documentElement;
  if (root && root.dataset && root.dataset.link !== state) {
    root.dataset.link = state;   // desk.css washes a list that is not live; the row buttons follow
    for (const b of qsa("#phone-list .row-act, #phone-list .notices-all")) b.disabled = state === "offline";
  }
}

// The pill's tap and the pull: the same read the Retry button does, then the sessions and the live strip.
async function refreshNow() {
  if (refreshing) return;
  refreshing = true;
  renderPill();
  try {
    await retryNow();
    await loadSessions().catch(() => {});
    if (liveCtl) liveCtl.refresh();
    if (!loadFailed) flashUntil = Date.now() + 1500;
  } finally {
    refreshing = false;
    renderPill();
  }
}

// Every 30 s: re-word each age on the list from its stamp (no redraw: a finger may be on a row).
function tickAges() {
  for (const n of qsa("#phone-list .age[data-stamp]")) {
    const text = ageText(n.dataset.stamp);
    if (text && n.textContent !== text) n.textContent = text;
  }
  if (liveView && liveAt) renderLive($("live-strip"), liveView, Math.round((Date.now() - liveAt) / 1000));
  renderGlance();
}

function setupLiveness() {
  $("live-pill").addEventListener("click", refreshNow);
  $("glance-all").addEventListener("click", () => {
    glanceOpen = false;
    renderGlance();
    const g = document.querySelector("#phone-list .sessions-group");
    if (g && typeof g.scrollIntoView === "function") g.scrollIntoView({ block: "start" });
  });
  const visible = () => { try { return document.visibilityState !== "hidden"; } catch (_) { return true; } };
  try {
    setInterval(() => { if (visible()) renderPill(); }, 1000);
    setInterval(() => { if (visible()) tickAges(); }, 30000);
  } catch (_) { /* no timers here */ }
  try {
    window.addEventListener("offline", renderPill);
    window.addEventListener("online", renderPill);
  } catch (_) { /* no window events here */ }
  // Pull to refresh: from the very top of the list only, a mostly vertical pull; passive listeners, so a scroll is
  // never blocked, and a row swipe (which locks on a horizontal move) is untouched.
  let p = null;
  const ptr = $("ptr");
  const reset = () => { p = null; ptr.hidden = true; };
  try {
    document.addEventListener("touchstart", (ev) => {
      p = null;
      if (screenNow !== "list" || sheetOpen || selecting || (window.scrollY || 0) > 0 || !ev.touches || ev.touches.length !== 1) return;
      p = { x: ev.touches[0].clientX, y: ev.touches[0].clientY, dy: 0 };
    }, { passive: true });
    document.addEventListener("touchmove", (ev) => {
      if (!p || !ev.touches || !ev.touches.length) return;
      const dx = ev.touches[0].clientX - p.x;
      p.dy = ev.touches[0].clientY - p.y;
      if (Math.abs(dx) > Math.abs(p.dy) || p.dy < 0) { reset(); return; }
      if (p.dy > 24) {
        ptr.hidden = false;
        ptr.textContent = p.dy > PTR_FIRE_PX ? "Release to refresh" : "Pull to refresh";
        ptr.dataset.ready = String(p.dy > PTR_FIRE_PX);
      }
    }, { passive: true });
    document.addEventListener("touchend", () => {
      const fire = p && p.dy > PTR_FIRE_PX;
      reset();
      if (fire) refreshNow();
    }, { passive: true });
    document.addEventListener("touchcancel", reset, { passive: true });
  } catch (_) { /* no touch events here */ }
}

function onLiveView(view, at) {
  if (view) { liveView = view; liveAt = at; } else liveAt = 0;
  renderGlance();
}

// The glance bar under the filter: "Sessions 3 · 1 needs you" opens the panel (the live rows, the hosts, today's
// counts); "Dragon offline 7 h ›" opens the Dragon thread.
function renderGlance() {
  if (!PHONE) return;
  const bar = document.getElementById("glance");
  if (!bar) return;
  const rows = liveView && liveView.enabled === true && Array.isArray(liveView.sessions) ? liveView.sessions : [];
  const wait = rows.filter((s) => s && s.status === "needs you").length;
  const sess = el("button", { type: "button", class: `gl-btn gl-sessions${wait ? " waits" : ""}`,
    "aria-expanded": String(glanceOpen), "aria-controls": "glance-panel" },
    el("span", { class: "gl-name" }, rows.length ? "Sessions" : "Status"),
    rows.length ? el("span", { class: "gl-n" }, String(rows.length)) : null,
    wait ? el("span", { class: "gl-wait" }, `${wait} ${wait === 1 ? "needs" : "need"} you`) : null,
    liveView && !liveAt ? el("span", { class: "gl-stale" }, "not updated") : null,
    el("span", { class: "gl-caret", "aria-hidden": "true" }, glanceOpen ? "▴" : "▾"));
  sess.addEventListener("click", () => { glanceOpen = !glanceOpen; renderGlance(); });
  const kids = [sess];
  const pinned = sessionsView && sessionsView.pinned;
  if (pinned) {
    const off = dragonOffline();
    const word = off ? "offline" : String(pinned.state || "");
    const age = typeof pinned.age === "number" ? fmtAge(pinned.age) : String(pinned.age || "");
    const dr = el("button", { type: "button", class: `gl-btn gl-dragon${off ? " offline" : ""}`,
      "aria-label": `Dragon, ${word} ${age}. Open the thread.` },
      el("span", { class: "mark", "aria-hidden": "true" }), el("span", { class: "gl-name" }, "Dragon"),
      el("span", { class: "gl-state" }, [word, age].filter(Boolean).join(" ")),
      el("span", { class: "gl-chev", "aria-hidden": "true" }, "›"));
    dr.addEventListener("click", () => openSessionEntry(pinned));
    kids.push(dr);
  }
  bar.replaceChildren(...kids);
  bar.hidden = selecting;
  $("glance-panel").hidden = selecting || !glanceOpen;
  const noLink = rows.some((s) => s && !(typeof s.url === "string" && s.url.startsWith("https://claude.ai/code/")));
  $("live-foot").textContent = noLink
    ? "A row without › is a terminal session with Remote Control off: answer it on that machine, or turn on Remote Control there (/remote-control) and it opens here."
    : "";
  $("live-foot").hidden = !noLink;
}

// A notice: a flag that only wants "Seen" (one option, recommended), never major, never card-only, not the brief card.
// It folds under the decisions and does not count in "need you" (dragonos/notices.py is the
// server's copy of this rule).
// v0.15.0: an alert with only its alert pair (Investigate, Ignore) is still a notice.
const ALERT_PAIR = ["investigate", "ignore", "seen", "ok"];
function isNotice(item) {
  if (!item || item.kind !== "flag" || item.state !== "needs-owner" || item.major === true) return false;
  if (item.source === "brief" || cardOf(item).card_only === true) return false;
  const options = cardOf(item).options;
  if (!Array.isArray(options) || recOption(item) === null) return false;
  return options.length === 1 || options.every((o) => o && ALERT_PAIR.includes(o.id));
}
// v0.15.0: the notices' bulk answer on an alert is "seen" (close, no 24 h mute, never a bulk Investigate; the server
// closes an alert on any id that is not an alert action), else the row's recommended option.
const ignoreOption = (item) => (cardOf(item).options || []).find((o) => o && o.id === "ignore") || null;
const bulkNoticeOption = (item) => (ignoreOption(item) ? { id: "seen" } : recOption(item));

// One tap may answer this row from the list: what a swipe right may answer, and never a major item.
const inlineOK = (item) => rowEligible(item) && item.major !== true;

// The needs tile with its one-tap action: a real button beside the row button (never inside it). The row's own chip
// stays as an invisible spacer of the same size, so the question and meta never run under the button.
function actRow(item) {
  const li = phoneRow(item);
  if (!needsYou(item) || selecting) return li;
  const btn = (li.children || [])[0];
  if (!btn) return li;
  const chip = Array.from(btn.children || []).find((n) => /(^|\s)chip(\s|$)/.test(n.className || "")
    && !/lane-asks/.test(n.className || ""));
  if (inlineOK(item)) {
    const label = recLabel(item);
    if (chip) { chip.className = `${chip.className} ghost`; chip.setAttribute("aria-hidden", "true"); }
    const act = el("button", { type: "button", class: "row-act",
      "aria-label": `${label}: ${cardOf(item).question || item.title || item.id}` }, label);
    act.disabled = linkState() === "offline";
    act.addEventListener("click", (ev) => {
      ev.stopPropagation();
      if (Date.now() < swipeUntil || linkState() === "offline") return;
      holdAnswer(item);   // the same held answer a swipe right sends: 20 s, Undo on the strip
    });
    li.append(act);
    li.className = [li.className, "has-act"].filter(Boolean).join(" ");
  } else if (chip) {
    // card-only, major or a laptop question: the card is the only place to answer; no pill that looks like a button
    chip.className = `${chip.className} words`;
    chip.textContent = cardOf(item).card_only === true ? "confirm on the card" : `suggested: ${chip.textContent}`;
  }
  return li;
}

// "Seen all N": the notices through the same bulk hold select mode's answer button sends (postBulkHold).
async function seenAll(list) {
  const eligible = list.filter(inlineOK);
  if (bulkBusy || !eligible.length || linkState() === "offline") return;
  bulkBusy = true;
  clearNote();
  let res;
  try {
    res = await postBulkHold(eligible, "Seen", renderLists, bulkNoticeOption);
  } finally {
    bulkBusy = false;
  }
  if (res.failed.length) {
    await load().catch(() => {});
    showNote(res.note);
  } else renderLists();
}

function noticesFold(list, makeRow) {
  if (!list.length) return [];
  const newest = list[0];
  const toggle = el("button", { type: "button", class: "notices-toggle", "aria-expanded": String(noticesOpen) },
    el("span", { class: "nt-name" }, "Notices"), el("span", { class: "nt-n" }, String(list.length)),
    el("span", { class: "nt-peek" }, noticesOpen ? ""
      : [cardOf(newest).question || newest.title, ageText(newest.updated)].filter(Boolean).join(" · ")),
    el("span", { class: "nt-caret", "aria-hidden": "true" }, noticesOpen ? "▴" : "▾"));
  toggle.addEventListener("click", () => { noticesOpen = !noticesOpen; renderPhoneList(); });
  const n = list.filter(inlineOK).length;
  const all = n ? el("button", { type: "button", class: "notices-all" }, `Seen all ${n}`) : null;
  if (all) {
    all.disabled = linkState() === "offline";
    all.addEventListener("click", () => { seenAll(list); });
  }
  const head = el("div", { class: "notices-head" }, toggle, all);
  const rows = noticesOpen ? [el("ol", { class: "rows notices-rows" }, ...list.map(makeRow))] : [];
  return [el("section", { class: `notices${noticesOpen ? " open" : ""}`, "aria-label": "Notices" }, head, ...rows)];
}


// ==== v0.14.6: new-version bar, kept storage =======================================================================

// /api/status after a good load: the first version seen is this page's build; another one later means the box was
// updated under an open page (a deploy while the app sat in the background). The embedded desk (inside the TV page)
// shows no bar: the TV has no new-version reload yet (ledger, Deferred).
function checkVersion(status) {
  const v = status && typeof status.version === "string" ? status.version : "";
  if (!v || EMBED) return;
  if (!pageVersion) { pageVersion = v; return; }
  if (v === pageVersion || v === newerVersion) return;
  newerVersion = v;
  renderUpdate();
}

function renderUpdate() {
  const bar = $("update-bar");
  if (!bar) return;
  bar.hidden = !newerVersion;
  $("update-text").textContent = newerVersion ? `New version ${newerVersion}` : "";
  const btn = $("update-reload");
  btn.disabled = updating;
  btn.textContent = updating ? "Updating…" : "Reload";
  btn.setAttribute("aria-label", `Reload for DragonOS ${newerVersion}`);
}

// Reload: ask the service worker to check for a new sw.js first (its install skips waiting and its activate claims
// the page, Plan 5b), wait for the new worker to take over (at most SW_UPDATE_WAIT_MS), then reload. No worker, no
// new sw.js or an error: reload at once. The page itself and its modules are no-cache, so the reload brings them.
async function reloadForUpdate() {
  if (updating) return;
  updating = true;
  renderUpdate();
  try {
    const sw = typeof navigator !== "undefined" ? navigator.serviceWorker : null;
    const reg = sw && typeof sw.getRegistration === "function" ? await sw.getRegistration() : null;
    if (reg && typeof reg.update === "function") {
      const took = new Promise((resolve) => {
        const timer = setTimeout(resolve, SW_UPDATE_WAIT_MS);
        sw.addEventListener("controllerchange", () => { clearTimeout(timer); resolve(); }, { once: true });
      });
      await Promise.race([reg.update().catch(() => null), new Promise((r) => setTimeout(r, SW_UPDATE_WAIT_MS))]);
      if (reg.installing || reg.waiting) await took;
    }
  } catch (_) { /* reload anyway */ }
  location.reload();
}

// The pairing token lives in localStorage: ask the browser to keep this origin's storage (no eviction under storage
// pressure), so the phone stays signed in across weeks away. Chrome decides silently (an installed app is granted);
// a refusal changes nothing.
function keepStorage() {
  try {
    const st = navigator.storage;
    if (!st || typeof st.persist !== "function" || !window.isSecureContext) return;
    Promise.resolve(typeof st.persisted === "function" ? st.persisted() : false)
      .then((yes) => (yes ? true : st.persist())).catch(() => {});
  } catch (_) { /* no storage manager */ }
}
