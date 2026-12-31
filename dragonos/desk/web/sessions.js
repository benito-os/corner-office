// The phone's Sessions group and the session rows of the Needs-you band (v0.13.0 G6, Task 18). Plain DOM nodes,
// no HTML strings: names, last lines and card text are session text, never parsed as markup.
//
//   renderSessions(view, opts)   the "Sessions" group: Dragon pinned, live, recent, "More", "New session"
//   sessionNeedsRows(entries, opts)   the rows desk.js appends to the Needs-you band (after the items)
//   mergeSessionNeeds(entries)   newest card first; cards with no stamp keep the server's order after them
//   sessionFromHash(hash)        "#session=S-3" -> "S-3"
//   setThreadOpener(fn) / openThread(sid, opts)   the thread screen (Task 19) registers itself here
//   createThread(root, deps)     the thread screen (Task 19): header, log, inline card, Done row, end cards, compose
//   newSessionSheet(ctx, deps)   the new-session sheet (Task 19): where, folder, name, mode, Start
//   runCommandSheet(ctx, deps)   the "Run a command" sheet (hook v3 Task 18): command, folder, exact-text confirm
//   taskModeChips(item, deps)   the item card's lane mode chip, ask or auto (Task 19, G14)
//
// A session row is not swipeable or selectable: a tap opens the thread. A Needs-you row answers inline only when
// the card allows a plain tap (not card-only, one question, no multi-select); everything else opens the thread.

import { fmtAge } from "./card.js";

const SESSION_HASH = /^#session=([A-Za-z0-9._-]{1,80})$/;

function h(tag, cls, ...kids) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  for (const k of kids) {
    if (k === null || k === undefined || k === false || k === "") continue;
    node.append(typeof k === "string" || typeof k === "number" ? document.createTextNode(String(k)) : k);
  }
  return node;
}

export function sessionFromHash(hash) {
  const m = SESSION_HASH.exec(String(hash || ""));
  return m ? m[1] : null;
}

let opener = null;
export function setThreadOpener(fn) { opener = typeof fn === "function" ? fn : null; }
export function openThread(sid, opts) { if (opener) opener(sid, opts || {}); return Boolean(opener); }

const STATE_WORDS = { working: "working", asks: "asks", idle: "idle", "waiting-host": "waiting for the laptop",
                      parked: "parked", closed: "closed" };

const ageOf = (age) => (typeof age === "number" ? fmtAge(age) : String(age || ""));

// One list row: state dot, name, age, `where · folder · mode · state`, the last line, the task badge.
// The pinned Dragon row's meta is `box · <state word>` and it always has a last line; the aria-label is built from
// the same strings the row shows.
export function sessionRow(row, { onOpen } = {}) {
  const waits = Boolean(row.waits_on_owner);
  const lastLine = String(row.last_line || "") || (row.pinned ? "Say something" : "");
  const waitingHost = /waiting for the laptop/i.test(lastLine) || row.state === "waiting-host";
  const stateWord = STATE_WORDS[row.state] || row.state;
  const where = (row.pinned ? [row.host, stateWord] : [row.host, row.folder, row.mode, stateWord])
    .filter(Boolean).join(" · ");
  const btn = h("button", `row session-row${waits ? " waits" : ""}${row.pinned ? " pinned" : ""}`);
  btn.type = "button";
  btn.dataset.sid = row.sid || "";
  btn.dataset.item = row.item_id || "";
  btn.dataset.state = row.state || "";
  const head = h("span", "head", h("span", "name", row.name || row.sid || row.item_id),
    row.item_id ? h("span", "chip badge", row.item_id) : null, h("span", "age", ageOf(row.age)));
  btn.append(h("span", `dot ${waits ? "waits" : String(row.state || "")}`), head,
    h("span", "meta", where), h("span", `last${waitingHost ? " away" : ""}`, lastLine));
  btn.setAttribute("aria-label", [row.name, waits ? "waiting on you" : "", where, lastLine].filter(Boolean).join(", "));
  btn.addEventListener("click", () => { if (onOpen) onOpen(row); });
  return h("li", null, btn);
}

// H7: the 48 px Dragon strip above the Needs-you band: dragon mark, name, state word, age, last line; a tap opens
// the thread. The pinned row in the Sessions group stays. Final review I-3: `offline` (from /api/status `dragon`:
// the Dragon host has not polled within the lease window) shows "offline" in place of the record's state word.
export function dragonStrip(row, { onOpen, offline = false } = {}) {
  const stateWord = offline ? "offline" : (STATE_WORDS[row.state] || row.state || "");
  const lastLine = String(row.last_line || "") || "Say something";
  const mark = h("span", "mark");
  mark.setAttribute("aria-hidden", "true");
  const btn = h("button", offline ? "dragon-strip offline" : "dragon-strip", mark, h("span", "name", row.name || "Dragon"),
    h("span", "state", stateWord), h("span", "age", ageOf(row.age)), h("span", "last", lastLine));
  btn.type = "button";
  btn.dataset.sid = row.sid || "";
  btn.setAttribute("aria-label", ["Dragon", stateWord, ageOf(row.age), lastLine].filter(Boolean).join(", "));
  btn.addEventListener("click", () => { if (onOpen) onOpen(row); });
  return btn;
}

// view = {pinned, live, recent, more, memory_line} (GET /api/sessions). Returns the whole group (a <section>).
export function renderSessions(view, { onOpen, onNew, onMore, onRun } = {}) {
  const v = view || {};
  const live = v.live || [];
  const recent = v.recent || [];
  const total = (v.pinned ? 1 : 0) + live.length + recent.length;
  const rows = h("ol", "rows");
  if (v.pinned) rows.append(sessionRow({ ...v.pinned, pinned: true }, { onOpen }));
  if (live.length) rows.append(h("li", "sub", "Live"), ...live.map((r) => sessionRow(r, { onOpen })));
  if (recent.length) rows.append(h("li", "sub", "Recent"), ...recent.map((r) => sessionRow(r, { onOpen })));
  if (v.more > 0) {
    const more = h("button", "more-btn", `More (${v.more})`);
    more.type = "button";
    more.addEventListener("click", () => { if (onMore) onMore(v.more); });
    rows.append(h("li", "more", more));
  }
  const add = h("button", "new-session", "New session");
  add.type = "button";
  add.addEventListener("click", () => { if (onNew) onNew(); });
  // hook v3 H-R1: "Run a command" sits beside "New session" only when desk.js has a laptop to offer (onRun)
  let run = null;
  if (typeof onRun === "function") {
    run = h("button", "run-command", "Run a command");
    run.type = "button";
    run.addEventListener("click", () => onRun());
  }
  const memory = v.memory_line ? h("p", "memory-line", v.memory_line) : null;
  return h("section", "group sessions-group",
    h("h2", null, h("span", "name", "Sessions"), h("span", "n", String(total))), memory, rows,
    h("div", "sessions-foot", add, run));
}

// -- Needs you -----------------------------------------------------------------------------------------------
const stamp = (e) => {
  const t = Date.parse((e.card || {}).created || "");
  return Number.isNaN(t) ? null : t;
};

export function mergeSessionNeeds(entries) {
  const list = (entries || []).map((e, i) => ({ e, i, t: stamp(e) }));
  list.sort((a, b) => (a.t === null) - (b.t === null) || (b.t ?? 0) - (a.t ?? 0) || a.i - b.i);
  return list.map((x) => x.e);
}

// The inline answers a plain tap may send for this entry: [{label, body}]; [] = open the thread to answer.
export function inlineAnswers(entry) {
  const card = entry.card || {};
  if (!entry.sid || card.card_only) return [];
  if (card.kind === "record") {
    const words = { record_all: "Record all", record_none: "Record none" };
    return (card.options || []).filter((o) => words[o]).map((o) => ({
      label: words[o], body: { card: "record", option: o } }));
  }
  if (card.kind === "permission") {
    return [{ label: "Allow", body: { prompt_id: card.id, option: "allow" } },
            { label: "Deny", body: { prompt_id: card.id, option: "deny" } }];
  }
  const qs = card.questions || [];
  if (card.kind === "question" && qs.length === 1 && !qs[0].multiSelect) {
    return (qs[0].options || []).filter((o) => o && o.label).map((o) => ({
      label: String(o.label), body: { prompt_id: card.id, option: String(o.label) } }));
  }
  return [];
}

// v0.13.2 hook v3: a gate card (tool "gate:<tool>", input {effect, command, cwd, verb}; lanes/gate.py _shim_call)
// is titled `<tool word> [<verb>] <effect>` ("git push would force-update origin/main") with the command and cwd
// kept under a closed Details. The verb is the one serve sent (Task 11 minor: never read from the command text,
// which the shim's caller spells); a missing or odd one is left out. null for any other call. Shared by the
// session thread and the desk's lane box.
export function gateCard(tool, input) {
  const m = /^gate:(\S+)$/.exec(String(tool || ""));
  const i = input && typeof input === "object" ? input : null;
  if (!m || !i || typeof i.effect !== "string" || !i.effect) return null;
  const command = typeof i.command === "string" ? i.command : "";
  const verb = typeof i.verb === "string" && /^[a-z][a-z-]*$/i.test(i.verb) ? i.verb : "";
  const word = verb ? `${m[1]} ${verb}` : m[1];
  return { title: `${word} ${i.effect}`, command, cwd: typeof i.cwd === "string" ? i.cwd : "" };
}

// The command and cwd under a closed Details; null when there is neither (Task 11 minor: no empty Details).
export function gateDetails(g) {
  if (!g.command && !g.cwd) return null;
  const box = h("details", "gate-details");
  box.append(h("summary", null, "Details"));
  if (g.command) box.append(h("code", null, g.command));
  if (g.cwd) box.append(h("code", "cwd", `in ${g.cwd}`));
  return box;
}

function question(entry) {
  const card = entry.card || {};
  const gate = card.kind === "permission" ? gateCard(card.tool, card.input) : null;
  if (gate) return `${gate.title}${entry.name ? ` in ${entry.name}` : ""}?`;
  if (card.kind === "permission") return `Allow ${card.tool || "this"}${entry.name ? ` in ${entry.name}` : ""}?`;
  if (card.kind === "question") return String(((card.questions || [])[0] || {}).question || card.title || "");
  return String(card.title || card.question || "");
}

// onOpen(entry): a tap on the row; onAnswer(entry, body): a tap on an inline answer.
export function sessionNeedsRows(entries, { onOpen, onAnswer } = {}) {
  return mergeSessionNeeds(entries).map((entry) => {
    const btn = h("button", "row needs session-row waits");
    btn.type = "button";
    btn.dataset.sid = entry.sid || "";
    btn.dataset.item = entry.item_id || "";
    btn.append(h("span", "dot waits"), h("span", "q", question(entry)),
      h("span", "meta", `${entry.name || entry.sid || entry.item_id} · ${(entry.card || {}).kind || "card"}`));
    btn.addEventListener("click", () => { if (onOpen) onOpen(entry); });
    const chips = inlineAnswers(entry).map((a) => {
      const chip = h("button", "chip answer", a.label);
      chip.type = "button";
      chip.addEventListener("click", () => { if (onAnswer) onAnswer(entry, a.body); });
      return chip;
    });
    return h("li", "session-need", btn, chips.length ? h("div", "answers", ...chips) : null);
  });
}

// -- the thread (Task 19) --------------------------------------------------------------------------------------
// One screen per open session. Open: POST watch, then GET /api/sessions/<sid> (the record with its open card and end
// cards, the last page of entries, the partial). Live thread frames follow (type "thread", this sid only): `delta`
// text streams into one bubble with a cursor until the block's `text` frame replaces it; `tool` is one muted line;
// `card` draws the open card inline; `answer` clears it; `done` ends the turn (the Done row when no card is open);
// `state` updates the header. An entry or frame whose `n` is at or below the last one drawn is a duplicate.
// Reconnect (resync): watch again, GET ?after=<last n>, the partial into the same bubble. A state or card frame past
// the last n, or a `change` frame for this sid, reads what no frame carries (owner entries, notes, end cards).

const enc = encodeURIComponent;
const displayHost = (role) => (role === "vps" || role === "box" ? "box" : String(role || ""));
const CONFIRM_HEADING = "This is exactly what will happen:";
const TALK = "Talk";
const RING_BELL = "\u{1F514}";
const THREAD_PAGE = 200;   // session_routes THREAD_PAGE: entries per read
const LISTENING = "Listening…";

function button(cls, label, onClick) {
  const b = h("button", cls, label);
  b.type = "button";
  if (onClick) b.addEventListener("click", onClick);
  return b;
}

function press(btn, on) { btn.setAttribute("aria-pressed", on ? "true" : "false"); }

function clip(text, max = 160) {
  const t = String(text || "").replace(/\s+/g, " ").trim();
  return t.length > max ? `${t.slice(0, max - 1)}…` : t;
}

function clockOf(ms) {
  const d = new Date(ms);
  return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
}

// A tool call's input in one short line: the command or path it names, else its JSON.
function inputLine(input) {
  if (typeof input === "string") return input;
  const i = input || {};
  for (const k of ["command", "file_path", "path", "pattern", "url", "query"]) {
    if (typeof i[k] === "string" && i[k]) return i[k];
  }
  try { return JSON.stringify(i); } catch (_) { return ""; }
}

function toolText(name, input, outcome) {
  return [`▸ ${[name, clip(inputLine(input), 200)].filter(Boolean).join(" ")}`, outcome].filter(Boolean).join(" · ");
}

function answerLine(e) {
  if (e.decision) return `answered: ${e.decision}`;
  const vals = Object.values(e.answers || {}).map((v) => (Array.isArray(v) ? v.join(", ") : String(v)));
  return `answered: ${vals.join(" / ") || "sent"}`;
}

// deps: {getJSON(url), post(url, body) -> {status, data}, sha256(text) -> hex, recognition() -> the speech API or
// null, onBack(), changed() (the lists re-read), onTask(item_id)}. Returns {open, leave, onFrame, resync,
// renderCompose, parts}.
export function createThread(root, deps = {}) {
  const { getJSON, post } = deps;
  let sid = null;
  let rec = null;            // the session record (GET's `session`), kept current by frames
  // The cursor (fix round 1, I-1): `seen` holds every entry n drawn or read; `floor` is the last n with every n at or
  // below it seen (the ?after= cursor); `maxSeen` the highest. A framed entry above floor + 1 leaves a hole (an entry
  // with no frame of its own: a confirm note, a message sent from another device), and the hole is read.
  let seen = new Set();
  let floor = 0;
  let maxSeen = 0;
  let queued = false;        // a catch-up read waits behind the one in flight
  let rows = [];             // [{key, node}] in log order: key = the entry's n (a pending message sits just after)
  let live = null;           // {n, text, node}: the block streaming in
  let own = [];              // {text, row}: the owner's messages drawn before their transcript entry came back
  let lastText = "";
  let turnOver = false;
  let doneAt = 0;
  let gen = 0;               // bumped on every open and leave: a late read for another thread is dropped
  let busy = false;          // one POST at a time
  let sending = false;       // an owner send is in flight (H7: Send cannot fire twice)
  let pendingRow = null;     // {key, node}: "sending…" / "starting…", until the first delta/text/tool/card frame
  let pending = null;        // {body, digest, endId} or {target: {path, body}, digest}: the confirm sheet's answer
  let listening = null;
  let cardKey = null;        // the open card as drawn (its picks survive a redraw)
  let reading = Promise.resolve();
  const endNodes = new Map();
  const answeredEnd = new Set();

  const url = (action, id = sid) => `/api/sessions/${enc(id)}${action ? `/${action}` : ""}`;

  // -- the skeleton, built once; open() refills it
  const name = h("h2", "thread-name");
  const badge = h("span", "chip badge");
  const mode = button("mode-btn", "", () => toggleModeMenu());
  mode.setAttribute("aria-haspopup", "true");
  const where = h("span", "where");
  const ring = button("ring", RING_BELL, () => toggleRing());
  ring.setAttribute("aria-label", "Ring anyway");
  ring.title = "Ring anyway";
  const stop = button("secondary stop", "Stop", async () => { const d = await act("stop", {}); if (d) setState(d); });
  const modeMenu = h("div", "mode-menu");
  modeMenu.hidden = true;
  modeMenu.setAttribute("role", "group");
  modeMenu.setAttribute("aria-label", "Mode");
  const hint = h("p", "note empty-hint");
  hint.hidden = true;
  const log = h("ol", "thread-log");
  log.setAttribute("aria-live", "polite");
  const cardSlot = h("div", "thread-cardslot");
  const doneSlot = h("div", "thread-done");
  const endSlot = h("div", "thread-end");
  const result = h("p", "result");
  result.setAttribute("role", "status");
  const field = h("textarea", "field");
  field.setAttribute("rows", "2");
  field.setAttribute("maxlength", "8000");
  field.setAttribute("aria-label", "Message");
  field.setAttribute("placeholder", "Say or type…");
  field.setAttribute("enterkeyhint", "send");
  field.addEventListener("input", () => grow());
  field.addEventListener("keydown", (ev) => keySend(ev));
  const mic = button("mic", TALK, () => toggleTalk());
  press(mic, false);
  const sendBtn = h("button", "primary send", "Send");
  sendBtn.type = "submit";
  const compose = h("form", "thread-compose", field, mic, sendBtn);
  compose.addEventListener("submit", (ev) => { if (ev && ev.preventDefault) ev.preventDefault(); send(); });
  const reopen = button("primary reopen", "Reopen", async () => { const d = await act("reopen", {}); if (d) setState(d); });
  reopen.hidden = true;
  const confirmPayload = h("code", "payload");
  const confirmDigest = h("p", "digest");
  const confirm = h("section", "session-confirm", h("h3", null, CONFIRM_HEADING), confirmPayload, confirmDigest,
    h("div", "acts", button("primary", "Confirm", () => {
      if (pending && pending.target) confirmOther(pending);
      else if (pending) reply(pending.body, pending.digest, pending.endId);
    }),
      button("secondary", "Back", () => hideConfirm())));
  confirm.setAttribute("role", "dialog");
  confirm.setAttribute("aria-label", "Confirm the answer");
  confirm.hidden = true;
  const head = h("header", "thread-head", button("back", "Back", () => leave()),
    h("div", "title", name, h("span", "sub", where, badge)), stop, ring);
  root.replaceChildren(
    head,
    modeMenu, hint, log, cardSlot, doneSlot, endSlot, result, compose, reopen, confirm);

  function say(text, isError) {
    result.className = isError ? "result error" : "result";
    result.textContent = text || "";
  }

  // -- header: name, host · mode (the mode menu between turns), the task badge, Ring anyway, Stop while working
  function renderHead() {
    if (!rec) return;
    name.textContent = rec.name || rec.sid || sid;
    mode.textContent = `${rec.mode || ""} ▾`;
    mode.disabled = rec.state === "working" || rec.state === "closed";
    mode.setAttribute("aria-label", `Mode: ${rec.mode || ""}. Change it`);
    where.replaceChildren(document.createTextNode(`${displayHost(rec.host)} · `), mode);
    badge.textContent = rec.item_id || "";
    badge.hidden = !rec.item_id;
    press(ring, Boolean(rec.ring_anyway));
    stop.hidden = rec.state !== "working";
    if (mode.disabled) modeMenu.hidden = true;
  }

  function setState(data) {
    if (rec && data && typeof data.state === "string") rec.state = data.state;
    renderAll();
  }

  function toggleModeMenu() {
    if (!rec || mode.disabled) return;
    if (!modeMenu.hidden) {
      modeMenu.hidden = true;
      return;
    }
    const modes = displayHost(rec.host) === "box" ? ["auto", "ask", "bypass"] : ["auto", "ask"];   // G7: bypass box only
    modeMenu.replaceChildren(...modes.map((m) => {
      const chip = button(`chip${m === rec.mode ? " rec" : ""}`, m, () => setMode(m));
      press(chip, m === rec.mode);
      return chip;
    }));
    modeMenu.hidden = false;
  }

  async function setMode(m) {
    modeMenu.hidden = true;
    const data = await act("mode", { mode: m });
    if (!data || !rec) return;
    rec.mode = data.mode || rec.mode;
    renderHead();
    if (data.applied === false) say("The new mode applies after this turn.");
  }

  async function toggleRing() {
    if (!rec) return;
    const data = await act("ring", { on: !rec.ring_anyway });
    if (data && rec && typeof data.ring_anyway === "boolean") {
      rec.ring_anyway = data.ring_anyway;
      renderHead();
    }
  }

  // One POST to /api/sessions/<sid>/<action>: the answer on 2xx, else null (the error is said).
  async function act(action, body) {
    if (!sid || busy) return null;
    const id = sid;
    busy = true;
    try {
      const { status, data } = await post(url(action), body);
      if (id !== sid) return null;
      if (status < 200 || status >= 300) {
        say((data && data.error) || `${action} failed: ${status}`, true);
        return null;
      }
      say("");
      if (deps.changed) deps.changed();
      return data || {};
    } catch (err) {
      if (id === sid) say(`${action} failed: ${err.message}`, true);
      return null;
    } finally {
      busy = false;
    }
  }

  // -- the log
  const bubble = (cls, text) => h("li", `msg ${cls}`, String(text || ""));

  function paintLive() {
    const cursor = h("span", "cursor");
    cursor.setAttribute("aria-hidden", "true");
    live.node.replaceChildren(document.createTextNode(live.text), cursor);
  }

  // A key just after everything drawn (a frame that lost its n, a message not stored yet).
  const tailKey = () => (rows.length ? rows[rows.length - 1].key : maxSeen) + 0.001;

  // Put a node in the log by its key: appended when it is the newest, else the log is laid out again in order (an
  // entry read late, after later frames).
  function place(node, key) {
    const row = { key, node };
    if (!rows.length || rows[rows.length - 1].key <= key) {
      rows.push(row);
      log.append(node);
    } else {
      rows.push(row);
      relayout();
    }
    renderHint();
    return row;
  }

  function relayout() {
    rows.sort((a, b) => a.key - b.key);
    log.replaceChildren(...rows.map((r) => r.node));
  }

  // H7: an empty thread says what it is; the hint goes the moment anything is drawn.
  function renderHint() {
    const empty = Boolean(rec) && !rows.length;
    hint.hidden = !empty;
    if (!empty) return;
    const where = displayHost(rec.host);
    hint.textContent = rec.pinned
      ? `Dragon · ${where} · all your context. Ask anything; it answers here.`
      : `${baseName(rec.folder) || rec.folder || "A new folder"} on ${where}, mode ${rec.mode || "auto"}. Your first message starts it.`;
  }

  // H4/H7: the pending row. Drawn client-side the moment the owner sends (local sends and a start's first message
  // never get a `queued` frame); a `queued` frame moves it to "starting…"; the first delta/text/tool/card frame (or
  // a read that brings the session's own entries) clears it. A `delivered` frame alone is not success: it changes
  // nothing, and with no row (an error ack cleared it) it is ignored.
  function showPending(text) {
    if (!pendingRow) {
      const node = h("li", "note pending", text);
      node.setAttribute("role", "status");
      pendingRow = place(node, tailKey());
    } else {
      pendingRow.node.replaceChildren(document.createTextNode(text));
    }
  }

  function clearPending() {
    if (!pendingRow) return;
    const gone = pendingRow;
    pendingRow = null;
    rows = rows.filter((r) => r !== gone);
    log.replaceChildren(...rows.map((r) => r.node));
    renderHint();
  }

  function mark(n) {
    if (!n) return;
    seen.add(n);
    if (n > maxSeen) maxSeen = n;
    while (seen.has(floor + 1)) seen.delete(++floor);   // below the floor nothing is asked again
  }

  const isSeen = (n) => Boolean(n) && (n <= floor || seen.has(n));

  function liveBlock(n) {
    if (live && live.n === n) return live;
    endLive();
    live = { n, text: "", node: h("li", "msg dr live") };
    place(live.node, n || tailKey());
    return live;
  }

  function endLive(text) {
    if (!live) return;
    live.node.className = "msg dr";
    live.node.replaceChildren(document.createTextNode(text === undefined ? live.text : text));
    live = null;
  }

  // The owner's own message comes back as a transcript entry: the bubble drawn at send takes its n.
  function adopt(text, n) {
    const at = own.findIndex((o) => o.text === String(text || ""));
    if (at < 0) return false;
    const [o] = own.splice(at, 1);
    if (n && o.row.key !== n) {
      o.row.key = n;
      if (pendingRow && pendingRow.key < n) pendingRow.key = n + 0.1;
      relayout();
    }
    return true;
  }

  // One stored entry (a read's) or a framed one; false when its n was already drawn or read.
  function addEntry(e) {
    const n = Number(e.n) || 0;
    if (isSeen(n)) return false;
    mark(n);
    if (e.kind === "tool" && n > 1) mark(n - 1);   // a tool frame carries its result's n; the call is the n before
    const key = n || tailKey();
    switch (e.kind) {
      case "owner":
        if (e.role === "context") break;
        if (n >= maxSeen) turnOver = false;
        if (!adopt(e.text, n)) place(bubble("me", e.text), key);
        break;
      case "text":
        clearPending();
        turnOver = false;
        lastText = String(e.text || "");
        if (live && (live.n === n || !n)) endLive(lastText);
        else place(bubble("dr", lastText), key);
        break;
      case "tool_use":   // a stored call (its tool_result entry adds nothing to the line)
        clearPending();
        turnOver = false;
        place(h("li", "tool", toolText(e.name, e.input)), key);
        break;
      case "tool":       // a live frame: the call and its outcome in one line
        clearPending();
        turnOver = false;
        place(h("li", "tool", toolText(e.name, e.input, e.ok === false ? (e.result || "error") : "ok")), key - 0.5);
        break;
      case "note":
        place(h("li", "note", String(e.text || "")), key);
        break;
      case "delivered":   // a host's ack of a queued send; an `error` one means it was not sent (or was cancelled)
        if (e.error) unsend(String(e.error), e.send_id);
        break;
      case "answer":
        place(h("li", "note", answerLine(e)), key);
        break;
      case "result":   // final review T14: a stored result (a catch-up read, no done frame) ends the row too
        clearPending();
        endLive();
        turnOver = true;
        doneAt = Date.now();
        break;
      default:
        break;
    }
    return true;
  }

  // A framed entry: drawn, then a hole below it (an entry with no frame) is read.
  function addFramed(e) {
    if (addEntry(e) && maxSeen > floor) catchUp();
  }

  function showPartial(p) {
    const n = Number(p && p.n) || 0;
    if (!p || !p.text || isSeen(n)) return;
    liveBlock(n).text = String(p.text);
    paintLive();
  }

  // -- the open card, inline (honey border); a card-only one goes through the confirm sheet
  function renderCard() {
    const p = rec && rec.pending;
    const key = p ? p.id : null;
    if (key === cardKey) return;
    cardKey = key;
    cardSlot.replaceChildren(...(p ? [cardNode(p)] : []));
    if (!p && pending && !pending.endId && !pending.target) hideConfirm();
  }

  function cardNode(p) {
    const box = h("div", "thread-card");
    const gate = p.kind === "permission" ? gateCard(p.tool, p.input) : null;
    if (p.kind === "permission") {   // one Allow/Deny block for a gate card and any other call (Task 11 minor)
      const what = gate ? [h("p", "q gate-title", gate.title), gateDetails(gate)].filter(Boolean)
        : [h("code", null, [p.tool, inputLine(p.input)].filter(Boolean).join(" "))];
      box.append(...[h("span", "k", "Allow?"), ...what,   // native append prints a null as "null"
        p.card_only ? h("span", "why", "Card-only: you confirm exactly what runs.") : null,
        h("div", "acts", button("secondary", "Allow", () => reply({ prompt_id: p.id, option: "allow" })),   // Allow and Deny weigh the same
          button("secondary", "Deny", () => reply({ prompt_id: p.id, option: "deny" })))].filter(Boolean));
      return box;
    }
    const qs = (p.questions || []).filter((q) => q && typeof q === "object");
    const single = qs.length === 1 && !qs[0].multiSelect;
    const picks = {};
    const answer = single ? null : button("primary", "Answer", () => reply({ prompt_id: p.id, answers: { ...picks } }));
    if (answer) answer.disabled = true;
    box.append(h("span", "k", (qs.length === 1 && qs[0].header) || "Question"));
    for (const q of qs) {
      const text = String(q.question || "");
      const chips = [];
      for (const o of q.options || []) {
        if (!o || !o.label) continue;
        const label = String(o.label);
        const chip = button("chip", label, () => {
          if (single) {
            reply({ prompt_id: p.id, option: label });
            return;
          }
          if (q.multiSelect) {
            const cur = new Set(picks[text] || []);
            if (cur.has(label)) cur.delete(label); else cur.add(label);
            if (cur.size) picks[text] = [...cur]; else delete picks[text];
            press(chip, cur.has(label));
          } else {
            picks[text] = label;
            for (const c of chips) press(c, c === chip);
          }
          answer.disabled = Object.keys(picks).length < qs.length;
        });
        press(chip, false);
        if (o.description) chip.title = String(o.description);
        chips.push(chip);
      }
      box.append(h("p", "q", text), h("div", "chips", ...chips));
    }
    if (p.card_only) box.append(h("span", "why", "Card-only: you confirm exactly what is sent."));
    if (answer) box.append(h("div", "acts", answer));
    return box;
  }

  // POST /reply; a 409 `confirm` opens the sheet with the server's payload and the digest of its confirm text.
  async function reply(body, digest, endId) {
    if (!sid || busy) return;
    const id = sid;
    busy = true;
    try {
      const { status, data } = await post(url("reply"), digest ? { ...body, confirm: digest } : body);
      if (id !== sid) return;
      if (status === 409 && data && data.error === "confirm" && typeof data.confirm_text === "string") {
        await showConfirm(body, data, endId);
        return;
      }
      hideConfirm();
      if (status < 200 || status >= 300) {
        say((data && data.error) || `Answer failed: ${status}`, true);
        catchUp();
        return;
      }
      say("");
      if (body.prompt_id && rec && rec.pending && rec.pending.id === body.prompt_id) rec.pending = null;
      if (endId) answeredEnd.add(endId);
      renderAll();
      if (deps.changed) deps.changed();
      if (endId) catchUp();
    } catch (err) {
      if (id === sid) say(`Answer failed: ${err.message}`, true);
    } finally {
      busy = false;
    }
  }

  async function showConfirm(body, data, endId) {
    const digest = await deps.sha256(data.confirm_text);
    pending = { body, digest, endId };
    confirmPayload.textContent = data.confirm_text;   // H4 (S-4): exactly the text the digest covers
    confirmDigest.textContent = `confirm ${digest.slice(0, 12)}`;
    confirm.hidden = false;
  }

  function hideConfirm() {
    pending = null;
    confirm.hidden = true;
  }

  // F-6: Dragon's card-only answer comes back as serve's own `card` frame with `confirm: true` (H4: serve strips
  // that key from every host frame) for the named item's or the other session's card, never Dragon's own: the
  // confirm sheet opens with its confirm_text, and Confirm answers that card (an item: /answer; a session, whose
  // sid is `ref`: /reply), with the digest of exactly the text shown here.
  function confirmTarget(f) {
    if (typeof f.item_id === "string" && f.item_id) {
      const body = { option_id: String(f.option || "") };
      if (typeof f.updated === "string" && f.updated) body.updated = f.updated;
      return { path: `/api/items/${enc(f.item_id)}/answer`, body };
    }
    const p = f.prompt;
    if (typeof f.ref !== "string" || !f.ref || !p || !p.id) return null;
    if (p.kind === "permission") return { path: url("reply", f.ref), body: { prompt_id: p.id, option: f.option } };
    let answers;
    try { answers = JSON.parse(String(f.option)); } catch (err) { return null; }
    return { path: url("reply", f.ref), body: { prompt_id: p.id, answers } };
  }

  async function dragonConfirm(f) {
    const target = confirmTarget(f);
    say(`Needs your confirm: ${f.ref}`);
    if (!target || typeof f.confirm_text !== "string") return;
    const id = sid;
    const digest = await deps.sha256(f.confirm_text);
    if (id !== sid) return;
    pending = { target, digest };
    confirmPayload.textContent = f.confirm_text;   // H4 (S-4): exactly the text the digest covers
    confirmDigest.textContent = `confirm ${digest.slice(0, 12)}`;
    confirm.hidden = false;
  }

  async function confirmOther(p) {
    if (busy) return;
    busy = true;
    try {
      const { status, data } = await post(p.target.path, { ...p.target.body, confirm: p.digest });
      hideConfirm();
      if (status < 200 || status >= 300) {
        say((data && data.error) || `Answer failed: ${status}`, true);
        return;
      }
      say("");
      if (deps.changed) deps.changed();
    } catch (err) {
      say(`Answer failed: ${err.message}`, true);
    } finally {
      busy = false;
    }
  }

  // -- the Done row: the turn's last line, Keep talking, Make it a task, Close (none for Dragon or a task's session)
  function renderDone() {
    if (!rec || !turnOver || live || rec.pending || rec.state === "closed") {
      doneSlot.replaceChildren();
      return;
    }
    const chips = [button("chip rec", "Keep talking", () => field.focus())];
    if (!rec.pinned && !rec.item_id) {
      chips.push(button("chip", "Make it a task", () => makeTask()), button("chip", "Close", () => closeSession()));
    }
    doneSlot.replaceChildren(h("div", "done-row", h("b", null, `Done · ${clockOf(doneAt || Date.now())}`),
      lastText ? h("p", "note", clip(lastText)) : null, h("div", "chips", ...chips)));
  }

  async function makeTask() {
    const data = await act("task", {});
    if (!data || !rec || !data.item_id) return;
    rec.item_id = data.item_id;
    renderAll();
    say(`Now task ${data.item_id}.`);
    if (deps.onTask) deps.onTask(data.item_id);
  }

  async function closeSession() {
    const data = await act("close", {});
    if (!data) return;
    setState(data);
    catchUp();   // the record card follows the close
  }

  // -- end cards (record, home-change): the card's own toggles, answered through /reply
  function renderEnd() {
    const cards = ((rec && rec.end_cards) || []).filter((c) => c && c.id && !answeredEnd.has(c.id));
    const nodes = cards.map((c) => endNodes.get(c.id) || endNodes.set(c.id, endCard(c)).get(c.id));
    for (const id of [...endNodes.keys()]) if (!cards.some((c) => c.id === id)) endNodes.delete(id);
    endSlot.replaceChildren(...nodes);
  }

  function endCard(c) {
    if (c.kind === "home-change") return homeCard(c);
    if (c.kind === "owner-command") {   // hook v3 H-R1: the owner's own command: text only, no answers
      return h("div", "end-card owner-command", h("span", "k", String(c.title || "Run a command")),
        h("p", "shell", `${c.shell || OWNER_COMMAND_LINE} · ${c.state || "queued"}${c.line ? ` · ${c.line}` : ""}`),
        h("pre", "exact", String(c.command || "")), h("p", "lab", String(c.folder || "")));
    }
    if (c.kind !== "record") return h("div", "end-card", h("p", "title", String(c.title || c.kind || "")));
    const skip = new Set();
    const revert = new Set();
    const toggle = (set, key, label, data) => {
      const t = button("chip toggle", label, () => {
        if (set.has(key)) set.delete(key); else set.add(key);
        press(t, set.has(key));
      });
      Object.assign(t.dataset, data);
      press(t, false);
      return t;
    };
    const lines = (c.lines || []).filter((l) => l && l.id).map((l) => h("li", "end-line",
      h("span", "text", String(l.text || l.id)), toggle(skip, l.id, "Skip", { line: l.id })));
    const memory = (c.memory || []).filter(Boolean).map((path) => h("li", "end-line",
      h("code", "path", String(path)), toggle(revert, path, "Revert", { memory: path })));
    const send = (option) => reply({ card: "record", option, skip: option === "record_all" ? [...skip] : [],
      revert: [...revert] }, null, c.id);
    return h("div", "end-card", h("span", "k", "Record?"), h("p", "title", String(c.title || "")),
      lines.length ? h("ul", "end-lines", ...lines) : null,
      memory.length ? h("p", "lab", "Memory files changed") : null,
      memory.length ? h("ul", "end-lines", ...memory) : null,
      h("div", "acts", button("primary", "Record all", () => send("record_all")),
        button("secondary", "Record none", () => send("record_none"))));
  }

  // harden H5 (S-8): serve's ``claudehome.pending.file_cut``: the flag, the cut line's suffix, or a binary file
  const DIFF_CUT = "\n... (diff cut: the full file is in the session host's home-pending copy)\n";
  const BINARY_DIFF = "(binary file changed)\n";
  const fileCut = (f) => {
    const d = String(f.diff || "");
    return f.cut === true || d.endsWith(DIFF_CUT) || d === BINARY_DIFF;
  };

  // R-S2: the reply names the card it answers: its id and serve's ``home_digest`` of its files (sha256 of the
  // sorted files' sha256 joined by "\n"), so a card swapped on serve after it was drawn is refused (409).
  async function homeReply(c, accept, decline) {
    const shas = (Array.isArray(c.files) ? c.files : []).filter((f) => f && typeof f === "object")
      .map((f) => String(f.sha256 || "")).sort();
    let digest;
    try {
      digest = await deps.sha256(shas.join("\n"));
    } catch (err) {   // no digest, no send
      say(`Answer failed: ${(err && err.message) || "no digest"}`, true);
      return;
    }
    await reply({ card: "home-change", card_id: c.id, digest, accept, decline }, null, c.id);
  }

  function homeCard(c) {
    const shown = (c.files || []).filter((f) => f && f.path);
    // a cut diff is not reviewable here, and a guarded card (Hubs build Phase 8: agents/, changed only in the
    // Claude home repo) has nothing to accept: Decline only
    if (c.guarded === true || shown.some(fileCut)) {
      const declineAll = () => homeReply(c, [], shown.map((f) => f.path));
      return h("div", "end-card", h("span", "k", c.guarded === true ? "Agent definition change" : "Skill change"),
        h("p", "title", String(c.title || "")),
        h("p", "lab", c.guarded === true ? String(c.note || "")
          : "too large to review on the phone: decline, or review on the laptop"),
        h("ul", "end-files", ...shown.map((f) => h("li", "end-file", h("code", "path", String(f.path)),
          h("pre", "diff", String(f.diff || ""))))),
        h("div", "acts", button("secondary", "Decline", declineAll)));
    }
    const choice = new Map();   // path -> true (accept) | false (decline); a file left out is declined
    const files = shown.map((f) => {
      // Hubs build Phase 8: a guarded file (agents/) has no Accept: it is declined, never committed
      const acc = f.guarded === true ? null : button("chip", "Accept", () => pick(true));
      const dec = button("chip", "Decline", () => pick(false));
      if (acc) acc.dataset.path = f.path;
      dec.dataset.path = f.path;
      if (acc) press(acc, false);
      press(dec, false);
      const pick = (on) => {
        choice.set(f.path, on);
        if (acc) press(acc, on);
        press(dec, !on);
      };
      return h("li", "end-file", h("code", "path", String(f.path)), h("pre", "diff", String(f.diff || "")),
        h("div", "chips", ...(acc ? [acc, dec] : [dec])));
    });
    const answer = () => homeReply(c, [...choice].filter(([, on]) => on).map(([p]) => p),
      [...choice].filter(([, on]) => !on).map(([p]) => p));
    return h("div", "end-card", h("span", "k", "Skill change"), h("p", "title", String(c.title || "")),
      h("ul", "end-files", ...files), h("div", "acts", button("primary", "Answer", answer)));
  }

  // -- compose: type or talk into the field; only Send sends
  function renderCompose() {
    const closed = Boolean(rec) && rec.state === "closed";
    compose.hidden = closed;
    reopen.hidden = !closed;
    mic.hidden = typeof (deps.recognition ? deps.recognition() : null) !== "function";
  }

  // H7: Send cannot fire twice. At once: the field is read-only, Send is disabled, the owner's bubble and the
  // pending row are drawn. Success clears the field; an error (or a refused POST) takes the bubble and the row back,
  // frees both controls and keeps the text.
  function lockCompose(on) {
    sending = on;
    field.readOnly = on;
    sendBtn.disabled = on;
  }

  async function send() {
    if (sending) return;
    const text = String(field.value || "").replace(/[\r\n]+$/, "");
    if (!text.trim()) {
      say("Type a message first.", true);
      return;
    }
    const forSid = sid;
    lockCompose(true);
    const mine = { text, row: place(bubble("me", text), tailKey()), posting: true };
    own.push(mine);
    showPending("sending…");
    turnOver = false;
    renderDone();
    const data = await act("send", { text });
    if (forSid !== sid) return;   // the thread moved on: open() reset the compose
    if (!data) {
      own = own.filter((o) => o !== mine);
      rows = rows.filter((r) => r !== mine.row);
      clearPending();
      log.replaceChildren(...rows.map((r) => r.node));
      renderHint();
      lockCompose(false);
      field.value = text;
      grow();
      if (!result.textContent) say("Not sent. Try again.", true);
      return;
    }
    mine.posting = false;
    if (!own.includes(mine)) return;   // an early error ack took it while the POST was out: unsend() restored all
    if (data.send_id) mine.send_id = data.send_id;
    lockCompose(false);
    field.value = "";
    grow();
    if (pendingRow) showPending("starting…");
  }

  // The host refused or cancelled a send serve had queued: the row and the bubble go, the text comes back.
  // With the send's id the named bubble goes (a later send keeps its own); without one, the last unnamed.
  function unsend(why, sendId) {
    clearPending();
    let at = -1;
    if (sendId) {
      at = own.findIndex((o) => o.send_id === sendId);
      // The ack can beat the POST reply that names its bubble: fall back only to a bubble still waiting on that
      // reply, never the newest unnamed one (old acks are replayed on catch-up). No match at all: an ack of a send
      // this page no longer shows (or already took back): nothing to take.
      if (at < 0) at = own.findIndex((o) => o.posting && !o.send_id);
    } else {
      for (let i = own.length - 1; i >= 0 && at < 0; i--) if (!own[i].send_id) at = i;
      if (at < 0) at = own.length - 1;
    }
    const mine = at >= 0 ? own.splice(at, 1)[0] : null;
    if (mine) {
      rows = rows.filter((r) => r !== mine.row);
      log.replaceChildren(...rows.map((r) => r.node));
      if (!String(field.value || "").trim()) field.value = mine.text;
      grow();
    }
    lockCompose(false);
    renderHint();
    say(why, true);
  }

  // Auto-grow to the content; CSS caps it at eight lines.
  function grow() {
    if (!field.style) return;
    field.style.height = "auto";
    if (field.scrollHeight) field.style.height = `${field.scrollHeight}px`;
  }

  // Ctrl/Cmd+Enter sends; Enter alone sends only with a fine pointer (a phone's Enter is a new line).
  function keySend(ev) {
    if (!ev || ev.key !== "Enter" || ev.isComposing) return;
    const fine = typeof globalThis.matchMedia === "function" && globalThis.matchMedia("(pointer: fine)").matches;
    if (ev.ctrlKey || ev.metaKey || (fine && !ev.shiftKey)) {
      if (ev.preventDefault) ev.preventDefault();
      send();
    }
  }

  function toggleTalk() {
    const Api = deps.recognition ? deps.recognition() : null;
    if (typeof Api !== "function") return;
    if (listening) {
      try { listening.stop(); } catch (_) { /* already stopped */ }
      return;
    }
    const r = new Api();
    r.lang = (globalThis.navigator && globalThis.navigator.language) || "en-US";
    r.interimResults = false;
    r.maxAlternatives = 1;
    const forSid = sid;
    const done = () => {
      if (listening === r) listening = null;
      mic.textContent = TALK;
      press(mic, false);
    };
    r.onresult = (e) => {
      if (sid !== forSid) return;
      const words = String(e?.results?.[0]?.[0]?.transcript ?? "").trim();
      if (!words) return;
      const before = String(field.value || "").replace(/\s+$/, "");
      field.value = before ? `${before} ${words}` : words;   // into the field, never sent
    };
    r.onend = done;
    r.onerror = done;
    listening = r;
    mic.textContent = LISTENING;
    press(mic, true);
    try { r.start(); } catch (_) { done(); }
  }

  function stopTalk() {
    if (!listening) return;
    const r = listening;
    listening = null;
    try { r.stop(); } catch (_) { /* already stopped */ }
  }

  function renderAll() {
    renderHint();
    renderHead();
    renderCard();
    renderDone();
    renderEnd();
    renderCompose();
  }

  // -- reads and frames
  // after = null: the open read (the last page; its oldest entry is where the thread starts). Otherwise the entries
  // after `after`: every n the server has there, in order, so a hole below the highest one returned has no entry
  // (the floor moves past it); a full page reads on.
  async function read(after) {
    if (!sid) return;
    const id = sid;
    const g = gen;
    let data;
    try {
      data = await getJSON(after !== null ? `${url()}?after=${after}` : url());
    } catch (err) {
      if (g === gen) say(`Thread not loaded: ${err.message}`, true);
      return;
    }
    if (g !== gen || id !== sid || !data) return;
    if (data.session) rec = data.session;
    const entries = Array.isArray(data.entries) ? data.entries : [];
    for (const e of entries) addEntry(e);
    const top = entries.reduce((m, e) => Math.max(m, Number(e.n) || 0), 0);
    while (floor < top) mark(floor + 1);   // not returned below the top (or before the open page): no entry there
    showPartial(data.partial);
    renderAll();
    if (after !== null && entries.length >= THREAD_PAGE) catchUp();
  }

  function catchUp() {
    if (queued) return reading;   // one read waits at most: it starts from the floor as it is then
    queued = true;
    reading = reading.then(() => { queued = false; return read(floor); }).catch(() => {});   // never stalls the next
    return reading;
  }

  function onFrame(f) {
    if (!f || !sid) return;
    if (f.type === "change") {
      if (f.kind === "session" && (f.sid || f.key) === sid) catchUp();
      return;
    }
    if (f.type !== "thread" || f.sid !== sid) return;
    const n = Number(f.n) || 0;
    switch (f.kind) {
      case "pending":   // serve's own frame: only a row that is still drawn moves ("delivered" changes nothing)
        if (pendingRow && f.stage === "queued") showPending("starting…");
        else if (pendingRow && f.stage === "delivered") catchUp();   // an error ack is a stored entry with no frame
        return;
      case "delta":
        if (isSeen(n)) return;
        clearPending();
        liveBlock(n).text += String(f.text || "");
        paintLive();
        turnOver = false;
        renderDone();
        return;
      case "text":
        clearPending();
        addFramed({ kind: "text", n, text: f.text });
        renderDone();
        return;
      case "tool":
        clearPending();
        addFramed({ ...f, kind: "tool" });
        renderDone();
        return;
      case "answer":
        // hook v3: only serve's own answer frame hides the card (a host's frame loses `by` on the way in)
        if (f.by === "serve" && rec && rec.pending && rec.pending.id === f.prompt_id) rec.pending = null;
        addFramed({ ...f, kind: "answer" });
        renderAll();
        return;
      case "card":
        if (f.confirm === true) {   // F-6, H4: serve's confirm for another card; Dragon's own card slot is untouched
          dragonConfirm(f);
          if (n > maxSeen) catchUp();
          return;
        }
        clearPending();
        if (rec) rec.pending = f.prompt || null;
        renderAll();
        if (n > maxSeen) catchUp();   // a card frame carries the last n: past ours, entries were missed
        return;
      case "done":
        clearPending();
        addFramed({ kind: "result", n });
        if (f.turn && f.turn !== "owner") turnOver = false;   // a system turn ends with no Done row
        renderDone();
        return;
      case "state":
        if (f.state === "closed") clearPending();   // not idle: serve saves the record (idle) just before it queues
        if (rec && f.state) rec.state = f.state;
        renderAll();
        if (n > maxSeen || f.state === "closed") catchUp();
        return;
      default:
        return;
    }
  }

  function unwatch(id) {
    Promise.resolve(post(url("unwatch", id), {})).catch(() => {});
  }

  async function open(id, { focus = false } = {}) {
    if (sid && sid !== id) unwatch(sid);
    gen += 1;
    const g = gen;
    sid = id;
    rec = null;
    seen = new Set();
    floor = 0;
    maxSeen = 0;
    queued = false;
    rows = [];
    live = null;
    own = [];
    pendingRow = null;
    lockCompose(false);
    grow();
    lastText = "";
    turnOver = false;
    doneAt = 0;
    cardKey = null;
    endNodes.clear();
    answeredEnd.clear();
    hideConfirm();
    stopTalk();
    modeMenu.hidden = true;
    name.textContent = id;
    where.replaceChildren();
    badge.hidden = true;
    stop.hidden = true;
    for (const slot of [log, cardSlot, doneSlot, endSlot]) slot.replaceChildren();
    hint.hidden = true;
    say("");
    field.value = "";
    compose.hidden = false;
    reopen.hidden = true;
    renderCompose();
    if (focus) field.focus();   // Start: the first owner message is the first turn
    try { await post(url("watch"), {}); } catch (_) { /* the read still draws the thread */ }
    if (g !== gen) return;
    reading = read(null).catch(() => {});
    await reading;
  }

  function leave() {
    if (sid) unwatch(sid);
    sid = null;
    rec = null;
    gen += 1;
    hideConfirm();
    stopTalk();
    if (deps.onBack) deps.onBack();
  }

  async function resync() {
    if (!sid) return;
    const id = sid;
    try { await post(url("watch"), {}); } catch (_) { /* the read still catches up */ }
    if (id === sid) await catchUp();
  }

  return {
    open, leave, onFrame, resync, renderCompose,
    get sid() { return sid; },
    parts: { name, where, badge, mode, modeMenu, ring, stop, hint, head, log, cardSlot, doneSlot, endSlot, result, compose, field,
             mic, reopen, confirm },
  };
}

// -- the new-session sheet (Task 19) -----------------------------------------------------------------------------
// Where (Box, default, its free figure when the status names one; Laptop with its state), Folder (New folder…, the
// projects on that host, folders of that host's sessions in the list), Name (follows the folder until edited), Mode
// (auto default, ask every time, bypass on the box only), the sync line, Start. Start POSTs /api/sessions and hands
// the sid to onStarted(sid, {focus: true}): no message is sent, so no turn runs before the owner's first one.

const NEW_FOLDER_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;
const MODE_LABELS = { auto: "auto", ask: "ask every time", bypass: "bypass" };
const SYNC_LINE = "Memory, CLAUDE.md map and skills sync first";
const BOX_ROLES = ["box", "vps"];
const NEW_KEY = "\u0000new";
const START_WHY = "Pick a folder or name a new one";

function baseName(folder) {
  const parts = String(folder || "").split(/[\\/]+/).filter(Boolean);
  return parts[parts.length - 1] || "";
}

// A project's folder on `host`: the laptop's path, or on the box its box path, else its slug (a folder under the
// box's projects/), unless the project names its paths and none on the box.
function projectFolder(p, host) {
  const paths = (p && p.paths) || {};
  if (host === "laptop") return typeof paths.laptop === "string" && paths.laptop ? paths.laptop : null;
  if (typeof paths.box === "string" && paths.box) return paths.box;
  const named = Object.keys(paths);
  return !named.length || named.some((r) => BOX_ROLES.includes(r)) ? p.slug || null : null;
}

// H7: a host is up when it says so; the box with no word either way counts as up (the old default).
function hostUp(status, host) {
  const h = (((status && status.hosts) || {})[host]) || {};
  return host === "laptop" ? h.connected === true : h.connected !== false;
}

function whereMeta(status, host) {
  const hosts = (status && status.hosts) || {};
  if (host === "laptop") return (hosts.laptop || {}).connected ? "awake" : "asleep · starts when it wakes";
  const box = hosts.box || {};
  if (box.connected === false) return "not connected · starts when it is back";
  return box.free ? `always on · ${box.free} free` : "always on";
}

// The sync line with the chosen host's last Claude home pull (harden K-1: status.hosts.<role>.last_pull).
function syncText(status, host) {
  const pull = (((status && status.hosts) || {})[host] || {}).last_pull;
  const at = typeof pull === "string" ? Date.parse(pull) : NaN;
  return Number.isNaN(at) ? SYNC_LINE : `${SYNC_LINE} (last pull ${clockOf(at)})`;
}

// ctx: {status (GET /api/status), projects (GET /api/projects), sessions (GET /api/sessions)}; deps: {post,
// onStarted(sid, opts), onCancel()}. Returns the sheet (a <section>).
export function newSessionSheet(ctx = {}, deps = {}) {
  const sessions = ctx.sessions || {};
  const rows = [...(sessions.live || []), ...(sessions.recent || [])].filter((r) => r && r.sid && r.folder);
  let host = hostUp(ctx.status, "box") ? "box" : hostUp(ctx.status, "laptop") ? "laptop" : "box";
  let pick = NEW_KEY;
  let modeNow = "auto";
  let nameTouched = false;
  let posting = false;
  let hinted = false;     // the result line holds the "why Start is off" hint (not a start's own word)
  let errored = false;

  const folderList = () => {
    const out = [];
    const seen = new Set();
    for (const p of ctx.projects || []) {
      const folder = projectFolder(p, host);
      if (!folder || seen.has(folder)) continue;
      seen.add(folder);
      out.push({ key: `p:${folder}`, label: String(p.name || p.slug), folder });
    }
    for (const r of rows) {
      if (r.host !== host || seen.has(r.folder)) continue;
      seen.add(r.folder);
      out.push({ key: `f:${r.folder}`, label: baseName(r.folder) || r.folder, folder: r.folder });
    }
    out.push({ key: NEW_KEY, label: "New folder…" });   // H7: last
    return out;
  };
  // H7: the most recent folder on this host (live sessions first, then recent), else its first project.
  const defaultPick = () => {
    const list = folderList();
    for (const r of rows) {
      if (r.host !== host) continue;
      const hit = list.find((f) => f.key !== NEW_KEY && f.folder === r.folder);
      if (hit) return hit.key;
    }
    const first = list.find((f) => f.key.startsWith("p:"));
    return first ? first.key : NEW_KEY;
  };
  const chosen = () => folderList().find((f) => f.key === pick) || null;
  const newName = () => String(newInput.value || "").trim();
  const defaultName = () => {
    const f = chosen();
    if (!f) return "";
    return f.key === NEW_KEY ? newName() : f.label;
  };
  const folderPath = () => {
    const f = chosen();
    if (!f) return null;
    return f.key === NEW_KEY ? (NEW_FOLDER_RE.test(newName()) ? `_new/${newName()}` : null) : f.folder;
  };

  const whereOpts = ["box", "laptop"].map((role) => {
    const label = role === "box" ? "Box" : "Laptop";
    const meta = whereMeta(ctx.status, role);
    const b = button(hostUp(ctx.status, role) ? "where-opt" : "where-opt down", null, () => setHost(role));
    b.append(h("span", "name", label), h("span", "m", meta));
    b.setAttribute("aria-label", `${label} ${meta}`);
    b.dataset.host = role;
    return b;
  });
  const folderChips = h("div", "chips folders");
  const newInput = h("input", "new-folder");
  newInput.type = "text";
  newInput.setAttribute("aria-label", "New folder name");
  newInput.setAttribute("placeholder", "folder-name");
  newInput.setAttribute("maxlength", "64");
  newInput.setAttribute("autocapitalize", "off");
  newInput.addEventListener("input", () => refresh());
  const nameInput = h("input", "session-name");
  nameInput.type = "text";
  nameInput.setAttribute("aria-label", "Name");
  nameInput.setAttribute("maxlength", "80");
  nameInput.addEventListener("input", () => {
    nameTouched = String(nameInput.value || "").trim() !== "";
    refresh();
  });
  const modeChips = h("div", "chips modes");
  const warn = h("p", "live-warn");
  const syncLine = h("p", "sync-line");   // the chosen host's last pull (refresh)
  const result = h("p", "result");
  result.setAttribute("role", "status");
  const startBtn = button("primary start", "Start", () => start());
  const cancelBtn = button("secondary", "Cancel", () => { if (deps.onCancel) deps.onCancel(); });

  function setHost(role) {
    host = role;
    if (modeNow === "bypass" && role !== "box") modeNow = "auto";
    if (!folderList().some((f) => f.key === pick)) pick = defaultPick();
    refresh();
  }

  function refresh() {
    for (const b of whereOpts) press(b, b.dataset.host === host);
    const folders = folderList();
    folderChips.replaceChildren(...folders.map((f) => {
      const chip = button(`chip folder-chip${f.key === pick ? " rec" : ""}`, f.label, () => {
        pick = f.key;
        refresh();
      });
      press(chip, f.key === pick);
      return chip;
    }));
    newInput.hidden = pick !== NEW_KEY;
    if (!nameTouched) nameInput.value = defaultName();
    const modes = host === "box" ? ["auto", "ask", "bypass"] : ["auto", "ask"];
    modeChips.replaceChildren(...modes.map((m) => {
      const chip = button(`chip mode-chip${m === modeNow ? " rec" : ""}`, MODE_LABELS[m], () => {
        modeNow = m;
        refresh();
      });
      press(chip, m === modeNow);
      return chip;
    }));
    const path = folderPath();
    const there = path ? rows.find((r) => r.host === host && r.folder === path
      && !["parked", "closed"].includes(r.state)) : null;
    warn.textContent = there ? `${there.name || there.sid} is live in this folder` : "";
    warn.hidden = !there;
    syncLine.textContent = syncText(ctx.status, host);
    startBtn.disabled = posting || !path;
    // H7: a disabled Start says why (never over a start's own word or an error)
    if (!posting && !path && !errored) {
      say(START_WHY, false, true);
    } else if (hinted && path) {
      say("");
    }
  }

  function say(text, isError, isHint) {
    result.className = isError ? "result error" : "result";
    result.textContent = text || "";
    hinted = Boolean(isHint);
    errored = Boolean(isError);
  }

  async function start() {
    const f = chosen();
    const path = folderPath();
    if (!f || !path || posting) return;
    const isNew = f.key === NEW_KEY;
    const body = { host, folder: isNew ? newName() : path, name: String(nameInput.value || "").trim() || defaultName(),
                   mode: modeNow, new_folder: isNew };
    posting = true;
    refresh();
    say("Starting…");
    try {
      const { status, data } = await deps.post("/api/sessions", body);
      if (status >= 200 && status < 300 && data && data.sid) {
        say("");
        if (deps.onStarted) deps.onStarted(data.sid, { focus: true });
      } else {
        say((data && data.error) || `Start failed: ${status}`, true);
      }
    } catch (err) {
      say(`Start failed: ${err.message}`, true);
    } finally {
      posting = false;
      refresh();
    }
  }

  const lab = (text) => h("p", "lab", text);
  const sheet = h("section", "session-sheet",
    h("h3", null, "New session"),
    h("div", "field-group", lab("Where"), ...whereOpts),
    h("div", "field-group", lab("Folder"), folderChips, newInput),
    h("div", "field-group", lab("Name"), nameInput),
    h("div", "field-group", lab("Mode"), modeChips),
    warn, syncLine, result, h("div", "acts", startBtn, cancelBtn));
  sheet.setAttribute("role", "dialog");
  sheet.setAttribute("aria-label", "New session");
  // H7: a focused input scrolls into view above the keyboard
  sheet.addEventListener("focusin", (ev) => {
    const t = ev && ev.target;
    if (t && typeof t.scrollIntoView === "function") t.scrollIntoView({ block: "nearest" });
  });
  pick = defaultPick();
  refresh();
  return sheet;
}

// -- the "Run a command" sheet (hook v3 H-R1, Task 18) ------------------------------------------------------------
// A command field and a folder under the laptop root. "Review" POSTs /api/sessions/owner-command without `confirm`;
// serve answers 409 card-only with the exact text it will bind (payload_text) and its digest. The confirm view shows
// that text verbatim (as text, never HTML) and the line `PowerShell 7, as you`; "Run it" POSTs again with
// confirm = payload_digest. The digest has no nonce, so "Run it" disables itself on the first click and stays off
// until serve has answered (and for good when the answer never arrived: the record may exist).
// ctx: {status (owner_command.laptop_root), projects, sessions}; deps: {post, onSent(sid), onCancel()}.

export const OWNER_COMMAND_LINE = "PowerShell 7, as you";

const slashed = (p) => String(p || "").replace(/\\/g, "/").replace(/\/+$/, "");
const underRoot = (root, folder) => {
  const r = slashed(root).toLowerCase();
  const f = slashed(folder).toLowerCase();
  return f === r || f.startsWith(`${r}/`);
};

export function runCommandSheet(ctx = {}, deps = {}) {
  const root = slashed(((ctx.status || {}).owner_command || {}).laptop_root);
  const choices = [{ label: baseName(root) || root, folder: root }];
  const seen = new Set([root.toLowerCase()]);
  const offer = (label, folder) => {
    const f = slashed(folder);
    if (!f || seen.has(f.toLowerCase()) || !underRoot(root, f)) return;
    seen.add(f.toLowerCase());
    choices.push({ label: label || baseName(f) || f, folder: f });
  };
  for (const p of ctx.projects || []) offer(String(p.name || p.slug || ""), projectFolder(p, "laptop"));
  const sessions = ctx.sessions || {};
  for (const r of [...(sessions.live || []), ...(sessions.recent || [])]) {
    if (r && r.host === "laptop" && r.folder) offer("", r.folder);
  }

  let posting = false;
  let sent = false;      // a confirm was sent: it never goes again from this sheet
  let pending = null;    // {text, digest, command, folder} while the confirm view shows

  const commandField = h("textarea", "command-field");
  commandField.setAttribute("aria-label", "Command");
  commandField.setAttribute("rows", "4");
  commandField.setAttribute("spellcheck", "false");
  commandField.setAttribute("autocapitalize", "off");
  commandField.setAttribute("autocomplete", "off");
  commandField.setAttribute("placeholder", "Get-Date");
  const folderField = h("input", "folder-field");
  folderField.type = "text";
  folderField.setAttribute("aria-label", "Folder");
  folderField.setAttribute("autocapitalize", "off");
  folderField.setAttribute("spellcheck", "false");
  folderField.value = root;
  const folderChips = h("div", "chips folders");
  const result = h("p", "result");
  result.setAttribute("role", "status");
  const say = (text, isError) => {
    result.className = isError ? "result error" : "result";
    result.textContent = text || "";
  };

  const reviewBtn = button("primary review", "Review", () => review());
  const cancelBtn = button("secondary", "Cancel", () => { if (deps.onCancel) deps.onCancel(); });
  const runBtn = button("primary run-it", "Run it", () => runIt());
  const backBtn = button("secondary", "Back", () => back());
  const exact = h("pre", "exact");
  const form = h("div", "run-form",
    h("div", "field-group", h("p", "lab", "Command"), commandField),
    h("div", "field-group", h("p", "lab", "Folder"), folderChips, folderField),
    h("div", "acts", reviewBtn, cancelBtn));
  const confirm = h("div", "run-confirm",
    h("p", "lab", CONFIRM_HEADING), h("p", "shell", OWNER_COMMAND_LINE), exact,
    h("div", "acts", runBtn, backBtn));
  confirm.hidden = true;

  const paintChips = () => {
    folderChips.replaceChildren(...choices.map((c) => {
      const chip = button("chip folder-chip", c.label, () => {
        folderField.value = c.folder;
        paintChips();
      });
      press(chip, slashed(folderField.value).toLowerCase() === c.folder.toLowerCase());
      return chip;
    }));
  };
  folderField.addEventListener("input", paintChips);
  const checkReady = () => {
    reviewBtn.disabled = posting || !String(commandField.value || "").trim() || !String(folderField.value || "").trim();
  };
  commandField.addEventListener("input", checkReady);
  folderField.addEventListener("input", checkReady);

  function back() {
    if (sent) return;
    pending = null;
    exact.textContent = "";
    confirm.hidden = true;
    form.hidden = false;
    say("");
    checkReady();
  }

  async function review() {
    const command = String(commandField.value || "");
    const folder = String(folderField.value || "").trim();
    if (posting || !command.trim() || !folder) return;
    posting = true;
    checkReady();
    say("Checking…");
    try {
      const { status, data } = await deps.post("/api/sessions/owner-command", { command, folder });
      const ok = status === 409 && data && data.error === "card-only"
        && typeof data.payload_text === "string" && typeof data.payload_digest === "string";
      if (!ok) {
        say((data && data.error) || `Not accepted: ${status}`, true);
      } else if (!data.payload_text.endsWith(command)) {
        say("The laptop text does not match what you typed; nothing was sent", true);   // never run a different text
      } else {
        pending = { text: data.payload_text, digest: data.payload_digest, command, folder };
        exact.textContent = data.payload_text;   // text, never HTML
        form.hidden = true;
        confirm.hidden = false;
        runBtn.disabled = false;
        say("");
      }
    } catch (err) {
      say(`Not checked: ${err.message}`, true);
    } finally {
      posting = false;
      checkReady();
    }
  }

  async function runIt() {
    if (!pending || posting || sent) return;
    posting = true;
    runBtn.disabled = true;   // no nonce in the digest: one click, one POST
    backBtn.disabled = true;
    say("Sending…");
    const { command, folder, digest } = pending;
    try {
      const { status, data } = await deps.post("/api/sessions/owner-command", { command, folder, confirm: digest });
      if (status >= 200 && status < 300 && data && data.sid) {
        sent = true;
        say("");
        if (deps.onSent) deps.onSent(data.sid);
      } else {
        say((data && data.error) || `Not run: ${status}`, true);
        backBtn.disabled = false;   // refused: nothing was created, the owner may go back (or retry from the form)
      }
    } catch (err) {
      sent = true;   // the answer never came: the record may exist, so no second send from this sheet
      say(`No answer (${err.message}). Check the Sessions list before trying again.`, true);
    } finally {
      posting = false;
    }
  }

  const sheet = h("section", "session-sheet run-sheet",
    h("h3", null, "Run a command"),
    h("p", "sync-line", `On the laptop · ${OWNER_COMMAND_LINE} · under ${root}`),
    form, confirm, result);
  sheet.setAttribute("role", "dialog");
  sheet.setAttribute("aria-label", "Run a command");
  sheet.addEventListener("focusin", (ev) => {
    const t = ev && ev.target;
    if (t && typeof t.scrollIntoView === "function") t.scrollIntoView({ block: "nearest" });
  });
  paintChips();
  checkReady();
  return sheet;
}

// -- the item card's lane mode chip (Task 19, G14) -----------------------------------------------------------------
// ask (default) or auto, from the item's extra.lane_mode; a tap POSTs /api/items/<id>/mode. Never bypass: nothing
// unattended runs in bypass.
export function taskModeChips(item, deps = {}) {
  let current = ((item && item.extra) || {}).lane_mode === "auto" ? "auto" : "ask";
  let posting = false;
  const note = h("span", "note");
  const chips = ["ask", "auto"].map((m) => {
    const b = button("chip", m, () => pick(m));
    b.dataset.mode = m;
    return b;
  });
  const paint = () => {
    for (const c of chips) {
      c.className = `chip${c.dataset.mode === current ? " rec" : ""}`;
      press(c, c.dataset.mode === current);
    }
  };
  async function pick(m) {
    if (posting || m === current || !item) return;
    posting = true;
    try {
      const { status, data } = await deps.post(`/api/items/${enc(item.id)}/mode`, { mode: m });
      if (status >= 200 && status < 300) {
        current = (data && data.lane_mode) || m;
        note.textContent = "";
        paint();
        if (deps.onSet) deps.onSet(current);
      } else {
        note.textContent = (data && data.error) || `Mode not set: ${status}`;
      }
    } catch (err) {
      note.textContent = `Mode not set: ${err.message}`;
    } finally {
      posting = false;
    }
  }
  paint();
  const box = h("span", "task-mode", h("span", "lab", "Mode"), ...chips, note);
  box.setAttribute("role", "group");
  box.setAttribute("aria-label", "Lane mode");
  return box;
}
