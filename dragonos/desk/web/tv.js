// Dragon TV client. Speaks the dragon frames over client.js on the same
// origin: frames in on the /api/events stream, frames out as JSON POSTs.
// Plain ES module, no network beyond the same origin. See
// dragonos/voice/protocol.py for the message types.
import { hello, helloInfo, openStream, post, setHello } from "./client.js";

const IDLE_WIPE_MS = 60_000;            // no voice/TTS for 60 s -> wipe + black
const IDLE_READING_MS = 180_000;        // UX-10: ... 180 s while a question is on screen in an owner session
const DPAD_FOCUS_MS = 8_000;            // chip focus (and OK = select) expires after this
const DRIFT_EVERY_MS = 4 * 60_000;      // OLED care: whole canvas drifts a few px
const DRIFT_STEPS = [[0, 0], [3, 2], [-2, 4], [-4, -1], [2, -3], [-1, -4], [4, 1]];
const ZOOM_FADE_MS = 750;               // half of the zoom cross-fade
const CAPTION_FADE_MS = 1000;           // caption swaps fade out, then in
const MIC_ERROR_MS = 3000;
const BANNER_MS = 5000;                 // arrival banner holds this long, then fades
const QUEUE_LINES = 4;                  // Hearth B6: four compact rows at most (+ "and N more")
const QUEUE_TITLE_CHARS = 48;           // Plan 5c: a strip row is the card question, clipped with "…"
const SAY_GAIN = 0.5;
const STATES = ["black", "pending", "talking", "thinking", "mark", "clear"];
const CLEAR_FADE_MS = 60_000;          // all clear: "Nothing waiting. HH:MM", then black after this
// Hearth B3 (ledger R4): the undo strip. Its deadline is set from held.ms when the frame arrives; the seconds
// and the burn-down bar update every HELD_TICK_MS while it is shown.
const HELD_TICK_MS = 250;
// Hearth G2: the dragon's line on a card the TV cannot answer by voice (not a laptop card), while nothing is said.
const CARD_ONLY_LINE = "This one needs your card, not your voice. Choose here, then confirm the exact words on your phone or desk.";
// Long cards: the text scrolls by itself; LEFT/RIGHT (or "scroll up/down") scroll faster.
// Approvals stay locked on the server until the client reports seen_end (the bottom was on screen).
const SCROLL_PX_S = 40;                 // auto-scroll speed
const SCROLL_START_MS = 2000;           // pause before auto-scroll starts on a new card
const SCROLL_PAUSE_MS = 3000;           // auto-scroll waits this long after a manual scroll
const SCROLL_KEY_PX = 240;              // one LEFT/RIGHT press
const SCROLL_ALIVE_MS = 10_000;         // while auto-scrolling, tell the server we are busy reading (idle wipe)
const SEEN_SLACK_PX = 4;
// Which options need the card read to the end comes from the server (options[].locked, one source of truth);
// a frame without the flag is treated as locked.
const SCROLL_VISIBLE = new Set(["pending", "thinking", "talking"]);  // only these show the payload
const reducedMotion = (() => {
  try { return !!(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches); }
  catch { return false; }
})();
// Source labels in the strip and the banner (the server uses the same words).
const SOURCE_LABEL = { laptop: "LAPTOP", routine: "OPS", conversation: "TV" };

const $ = (id) => document.getElementById(id);
const el = {
  fit: $("fit"), stage: $("stage"), dragonCol: $("dragon-col"), art: $("dragon-art"), mark: $("mark"),
  caption: $("caption"), payload: $("payload"), label: $("label"), title: $("title"),
  body: $("body"), artifact: $("artifact"), options: $("options"), hint: $("hint"), tvImages: $("tv-images"),
  typebox: $("typebox"), queue: $("queue"), banner: $("banner"), allclear: $("allclear"),
  scroller: $("scroller"), more: $("more"), progress: $("progress"), help: $("help"),
  held: $("held"), heldText: $("held-text"), heldBar: $("held-bar"), readnote: $("readnote"),
};
const HELP_MS = 30_000;                 // the help card stays this long unless a key or a new card comes first

const token = new URLSearchParams(location.search).get("token") || "";

let streamOpen = false;   // the event stream is up (it stands in for the socket being open)
let question = null;      // the question currently on screen, or null
let queue = { items: [], current: null };  // the server's pending list (strip under the dragon)
let selected = -1;        // index of the d-pad-selected option chip
let zoomed = false;
let state = "black";
let idleTimer = null;
let focusTimer = null;
let driftIndex = 0;

// The Android shell calls onKey("star") as soon as the app launches, often
// before the socket is open. Controls sent before hello are queued (briefly)
// and flushed right after hello; a fresh launch also sends star once per
// page load if none went out, so the first utterance is never refused.
const LAUNCHED_AT = Date.now();
const LAUNCH_STAR_MS = 10_000;
const QUEUE_MAX_AGE_MS = 10_000;
const QUEUE_MAX = 8;
let pending = [];         // [{ at, msg }] controls waiting for hello
let starSent = false;     // a star control has gone out since page load
let sessionLive = false;  // owner session believed open (star sent, no wipe/black/mark since)

// --- connection ----------------------------------------------------------------

// Hello with the URL token, then the token leaves the address bar (client.js keeps it in memory for the
// re-hello after a restart) and the stream opens; client.js reopens it with backoff when it goes down.
function connect() {
  setHello({ token, device: "tv", mode: "tv" });
  hello().catch(() => null).finally(() => {
    history.replaceState(null, "", "/?mode=tv");
    openStream((msg) => { if (msg && typeof msg.type === "string") handle(msg); }, { onState: streamState });
  });
}

function streamState(s) {
  if (s === "open") {
    streamOpen = true;
    document.body.classList.remove("offline");
    const now = Date.now();
    const queued = pending.filter((p) => now - p.at <= QUEUE_MAX_AGE_MS);
    pending = [];
    for (const p of queued) send(p.msg);
    if (!starSent && now - LAUNCHED_AT <= LAUNCH_STAR_MS) send({ type: "control", action: "star" });
  } else if (s === "down") {
    streamOpen = false;
    // UX-9: the server ends the owner session when the socket drops, so the next OK press must reopen it.
    sessionLive = false;
    document.body.classList.add("offline");
  }
}

function send(msg) {
  if (msg.type === "control" && msg.action === "star") sessionLive = true;
  if (streamOpen) {
    transmit(msg);
    if (msg.type === "control" && msg.action === "star") starSent = true;
  } else if (msg.type === "control") {
    pending.push({ at: Date.now(), msg });
    if (pending.length > QUEUE_MAX) pending.shift();
  }
}

// Each frame out is a POST; the frame's other fields are the body. Utterance and audio also carry the
// show_seq of the question frame on screen (the latest frame is the truth, even a lower number).
const POST_OF = { utterance: "/api/utterance", audio: "/api/audio", choose: "/api/choose",
                  control: "/api/control", seen_end: "/api/seen" };
const outbox = [];        // [path, body] in send order
let posting = false;

function transmit(msg) {
  const path = POST_OF[msg.type];
  if (!path) return;
  const { type, ...rest } = msg;
  const body = type === "choose" ? { item_id: msg.question_id, option_id: msg.option_id } : rest;
  if (type === "utterance" || type === "audio") body.show_seq = shownSeq();
  outbox.push([path, body]);
  pump();
}

// One POST at a time, in order, as the socket delivered them; audio waits its turn to start, not for its
// transcription, so a key press is never stuck behind it.
function pump() {
  if (posting || !outbox.length) return;
  const [path, body] = outbox.shift();
  posting = true;
  const done = () => { posting = false; pump(); };
  const req = post(path, body).then(refused, () => {});
  if (path === "/api/audio") done(); else req.finally(done);
}

// A refused POST is the error frame the socket would have carried (429 = busy).
function refused(r) {
  if (!r || (r.status >= 200 && r.status < 300)) return;
  const reason = r.status === 429 ? "busy"
    : (r.data && typeof r.data.error === "string" ? r.data.error : String(r.status));
  handle({ type: "error", reason });
}

// --- artwork ---------------------------------------------------------------------
// assets.json names the head and mark files. null (the default) keeps the drawn dragon: the inline svg that
// uses the #dragon sprite, with the eye and the ember as circles. A raster name (a PNG master, black
// background) swaps in an <img class="raster"> right after the svg, which is hidden; it composites with
// mix-blend-mode screen and is dimmed in CSS. Only the artwork changes, never the states.

function loadAssets() {
  fetch("/static/assets.json", { cache: "no-store" })
    .then((r) => (r.ok ? r.json() : null))
    .then((a) => { if (a) applyAssets(a); })
    .catch(() => { /* keep the defaults */ });
}

const RASTER = /\.(png|jpe?g|webp)$/i;
const rasters = {};       // "art" | "mark" -> the <img> standing in for the drawn dragon, once made

function applyAssets(a) {
  const head = typeof a.head === "string" && RASTER.test(a.head) ? a.head : null;
  const mark = typeof a.mark === "string" && RASTER.test(a.mark) ? a.mark : head;
  setArt("art", head);
  setArt("mark", mark);
}

function setArt(which, name) {
  const svg = el[which];
  let img = rasters[which];
  if (name && !img) {
    img = rasters[which] = document.createElement("img");
    img.id = svg.id + "-img";
    img.className = "raster";
    img.alt = "";
    svg.after(img);
  }
  if (img) {
    img.hidden = !name;
    if (name) img.src = "/static/" + name;
  }
  svg.style.display = name ? "none" : "";
}

// --- server messages ----------------------------------------------------------

function handle(msg) {
  switch (msg.type) {
    case "question": showQuestion(msg.question, msg.show_seq, msg.digest); touch(); break;
    case "scroll": scrollBy(msg.dir === "up" ? -1 : +1); break;
    case "say": say(msg); touch(); break;
    case "screen":
      if (msg.state === "black" || msg.state === "mark") {
        sessionLive = false;
        forgetSeen();                        // the server forgets too (its session ended)
      }
      if (msg.state === "clear") {
        wipe(/*keepCaption*/ true);          // wipe() drops sessionLive, so it goes first
        sessionLive = msg.live === true;     // an answer keeps the session open
      } else if (typeof msg.live === "boolean") {
        sessionLive = msg.live;              // e.g. pending{live:true} after a star with an empty queue
      }
      setState(msg.state); break;
    case "wipe": wipe(); break;
    case "config": break;                    // Plan 5c: the phrase lives in the server's hint (question.hint)
    case "details": showDetails(msg.text); break;
    case "queue":
      renderQueue(msg);
      if (question) renderWhere(question);  // UX-10: "1 of 4" and "2 of 5" follow the strip
      break;
    case "notice": banner(msg.text); break;
    case "help": showHelp(msg.lines); break;
    case "held": showHeld(msg); break;
    case "view": if (question) setZoom(!!msg.zoom, /*quiet*/ true); break;
    case "layout": setLayout(msg.name); break;
    case "change": break;                    // the desk's reload hint; the TV has its own frames
    case "error":
      if (msg.reason === "busy") banner("One moment — say that again");  // refused while busy: never silent
      console.warn("dragon server:", msg.reason); break;
    default: break;
  }
}

// --- layout: quiet (the card view, #stage) or regular (the desk, embedded) -------------------------------
let layout = "quiet";
let regular = null;       // the desk iframe while the layout is regular
function setLayout(name) {
  if (name === "regular") {
    layout = "regular";
    if (!regular) {
      regular = document.createElement("iframe");
      regular.id = "regular";
      regular.src = "/?mode=desk&embed=tv";
      el.fit.append(regular);
    }
    el.stage.hidden = true;
  } else if (name === "quiet") {
    layout = "quiet";
    if (regular) { regular.remove(); regular = null; }
    el.stage.hidden = false;
  }
}

function scrollRegular(dir) {
  try { regular.contentWindow.scrollBy(0, dir * SCROLL_KEY_PX); } catch { /* not loaded yet */ }
}

function setState(next) {
  if (!STATES.includes(next)) return;
  state = next;
  for (const s of STATES) document.body.classList.toggle("state-" + s, s === next);
  if ((next === "black" || next === "mark" || next === "clear") && zoomed) setZoom(false, /*quiet*/ true);
  if (next === "clear") startClear(); else stopClear();
}

// --- all clear: nothing pending. Dim dragon, one small line with the local time (changes once a
// minute, nothing else moves), black after CLEAR_FADE_MS. A new question wakes it (showQuestion).
let clearFadeTimer = null;
let clearTickTimer = null;
function clearLine() {
  const d = new Date();
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  el.allclear.textContent = `Nothing waiting. ${hh}:${mm}`;
}
function startClear() {
  stopClear();
  clearLine();
  const tick = () => {
    clearLine();
    clearTickTimer = setTimeout(tick, 60_000 - (Date.now() % 60_000) + 50);
  };
  clearTickTimer = setTimeout(tick, 60_000 - (Date.now() % 60_000) + 50);
  clearFadeTimer = setTimeout(() => { if (state === "clear") setState("black"); }, CLEAR_FADE_MS);
}
function stopClear() {
  clearTimeout(clearFadeTimer);
  clearTimeout(clearTickTimer);
  clearFadeTimer = clearTickTimer = null;
}

// --- help card (UX-11): what can be said, over the current screen until a key, a new card or a wipe.
let helpTimer = null;
function showHelp(lines) {
  if (!Array.isArray(lines)) return;
  const ul = document.createElement("ul");
  for (const line of lines) {
    if (typeof line !== "string") continue;
    const li = document.createElement("li");
    li.textContent = line;
    ul.append(li);
  }
  el.help.replaceChildren(ul);
  el.help.classList.add("on");
  document.body.classList.add("helping");
  if (state === "black" || state === "mark" || state === "clear") setState("pending");
  clearTimeout(helpTimer);
  helpTimer = setTimeout(hideHelp, HELP_MS);
}
function hideHelp() {
  clearTimeout(helpTimer);
  helpTimer = null;
  el.help.classList.remove("on");
  el.help.replaceChildren();
  document.body.classList.remove("helping");
}

// --- the undo strip (Hearth B3, ledger R4) ------------------------------------------------------------
// held{label, title, ms}: this TV's answer is held for ms; "Done: <label>. Say 'undo' within <n> s" over the next
// card with a burn-down bar. held{label: null}: the hold ended (undone, committed, flushed). While it is up and
// its deadline has not passed the page is undoable, and BACK sends the undo control instead of blanking.
let held = null;          // { label, until, ms } or null
let heldTimer = null;

// The TV app says it handles Back = undo (APK 0.3.0 and later) in its user agent.
function shellBackUndo() {
  const ua = typeof navigator !== "undefined" && navigator && typeof navigator.userAgent === "string"
    ? navigator.userAgent : "";
  const m = /DragonShell\/(\d+)\.(\d+)/.exec(ua);
  return !!m && (Number(m[1]) > 0 || Number(m[2]) >= 3);
}

function undoable() { return !!held && Date.now() < held.until; }

function showHeld(msg) {
  const label = typeof msg.label === "string" ? msg.label.trim() : "";
  const ms = Number(msg.ms);
  if (!label || !Number.isFinite(ms) || ms <= 0) { endHeld(); return; }
  held = { label, until: Date.now() + ms, ms };
  el.held.hidden = false;
  document.body.classList.add("holding");
  clearInterval(heldTimer);
  heldTimer = setInterval(heldTick, HELD_TICK_MS);
  heldTick();
}

function heldTick() {
  if (!held) return;
  const left = held.until - Date.now();
  if (left <= 0) { endHeld(); return; }
  const n = Math.ceil(left / 1000);
  el.heldText.textContent = shellBackUndo()
    ? `Done: ${held.label}. Press Back or say 'undo' within ${n} s`
    : `Done: ${held.label}. Say 'undo' within ${n} s`;
  el.heldBar.style.width = `${(100 * left / held.ms).toFixed(1)}%`;
}

function endHeld() {
  held = null;
  clearInterval(heldTimer);
  heldTimer = null;
  el.held.hidden = true;
  el.heldText.textContent = "";
  el.heldBar.style.width = "0%";
  document.body.classList.remove("holding");
}

function showQuestion(q, seq, digest) {
  if (!q || typeof q !== "object") return;
  hideHelp();
  const key = typeof digest === "string" && digest ? digest : cardKey(q);  // the server's digest when sent
  const same = !!question && question.id === q.id && scroll.key === key;
  const newCard = !question || question.id !== q.id;
  question = q;
  scroll.key = key;
  clearFocus();
  renderWhere(q);
  el.title.textContent = q.title || "";
  el.body.textContent = q.body || "";        // the face: the card's why (Plan 5c P4), muted
  faceBody(true);
  renderArtifact(q.artifact, q);
  prepareScroll(q, seq, same);
  renderOptions(q);
  renderHint(q);
  cardOnlyCaption(newCard);
  if (state === "black" || state === "mark" || state === "clear") setState("pending");
  if (queue.current !== q.id) { queue.current = q.id; renderQueue(queue); }
  scrollTick();
  ensureScrolling();
}

// "details" (spoken, or OK on the details chip): the server sends the raw text behind the card, which takes
// the body's place until the next question frame restores the face. The scroll starts over (the existing
// pause, then auto-scroll) but the read-to-end state is kept (A1: the lock covers the face, details never
// gate an approval). Empty text, or nothing on screen: nothing changes.
function showDetails(text) {
  if (!question || typeof text !== "string" || !text.trim()) return;
  hideHelp();
  el.body.textContent = text;
  faceBody(false);
  scroll.holdUntil = Date.now() + SCROLL_START_MS;
  scroll.pos = 0;
  scroll.last = Date.now();
  el.scroller.scrollTop = 0;
  touch();
  scrollTick();
  ensureScrolling();
}

// #body is the muted why ("why") on the face, the raw details text ("details") after a details frame.
function faceBody(face) {
  el.body.classList.toggle("why", face);
  el.body.classList.toggle("details", !face);
}

// --- long cards: auto-scroll, manual scroll, seen_end ---------------------------------------
// The scroller holds the body and the artifact. No scrollbar: a thin progress bar and a "more below"
// fade. When the bottom has been on screen once (payload visible, every image loaded or failed), seen_end
// {shown_id, show_seq} goes to the server, at once for a card that fits. Seen cards are remembered
// (id -> cardKey) until a wipe, black or the mark, like the server's per-session map, so the chips match
// the lock. Auto-scroll is driven by requestAnimationFrame; with prefers-reduced-motion it is off and only
// the keys / "scroll down" move the text (and still unlock).

const scroll = { qid: null, key: null, seq: null, seen: false, holdUntil: 0, pos: 0, last: 0, alive: 0,
                 imgs: 0, running: false };
const seenCards = new Map();   // question id -> server digest (or cardKey) read to the end (this session)

function cardKey(q) {
  const a = q.artifact || {};
  return JSON.stringify([q.title, q.body, a.kind, a.ref, a.text, (q.options || []).map((o) => [o.id, o.label])]);
}

function forgetSeen() {
  seenCards.clear();
  scroll.qid = null;
  scroll.seen = false;
}

function prepareScroll(q, seq, same) {
  scroll.seq = Number.isInteger(seq) ? seq : null;
  if (same && scroll.qid === q.id) {
    if (scroll.seen) sendSeen();
    return;
  }
  scroll.qid = q.id;
  scroll.seen = seenCards.get(q.id) === scroll.key;
  if (scroll.seen) sendSeen();
  scroll.holdUntil = Date.now() + SCROLL_START_MS;
  scroll.pos = 0;
  scroll.last = Date.now();
  el.scroller.scrollTop = 0;
}

function scrollMax() {
  const m = el.scroller.scrollHeight - el.scroller.clientHeight;
  return Number.isFinite(m) ? Math.max(0, m) : 0;
}

function overflowing() { return !!question && scrollMax() > SEEN_SLACK_PX; }

function atEnd() {
  const s = el.scroller;
  return s.scrollTop + s.clientHeight >= s.scrollHeight - SEEN_SLACK_PX;
}

// The payload is on screen: a visible state, no zoom/fade cross-fade running, the app in the foreground.
function payloadVisible() {
  return !!question && SCROLL_VISIBLE.has(state) && !document.body.classList.contains("fading") && !pageHidden();
}

function sendSeen() {
  if (!question || scroll.seq === null) return;
  send({ type: "seen_end", shown_id: question.id, show_seq: scroll.seq });
}

function markSeen() {
  if (scroll.seen || !question) return;
  scroll.seen = true;
  seenCards.set(question.id, scroll.key);
  sendSeen();
  renderOptions(question);  // the "(read to end)" notes go
}

function showScrollIndicators() {
  const max = scrollMax();
  const over = !!question && max > SEEN_SLACK_PX;
  el.more.classList.toggle("on", over && !atEnd());
  el.progress.classList.toggle("on", over);
  // Hearth G2: the read thread runs down beside the text (it was a bar under it)
  el.progress.style.height = over ? `${Math.round(100 * Math.min(1, el.scroller.scrollTop / max))}%` : "0%";
}

function setPos(px) {
  scroll.pos = Math.max(0, Math.min(scrollMax(), px));
  el.scroller.scrollTop = scroll.pos;
}

// One step: auto-scroll by elapsed time, then decide seen. Never while hidden or while an image is loading.
function scrollTick() {
  const now = Date.now();
  const dt = Math.max(0, Math.min(250, now - scroll.last));
  scroll.last = now;
  showScrollIndicators();
  if (!payloadVisible()) return;
  if (overflowing() && !atEnd() && !reducedMotion && now >= scroll.holdUntil) {
    setPos(scroll.pos + SCROLL_PX_S * dt / 1000);
    touch();                                    // reading counts as activity: no idle wipe mid-card
    if (now - scroll.alive >= SCROLL_ALIVE_MS) {
      scroll.alive = now;
      send({ type: "control", action: "scrolling" });  // the server's idle clock too
    }
    showScrollIndicators();
  }
  if (scroll.imgs === 0 && (!overflowing() || atEnd())) markSeen();
}

const raf = (typeof window.requestAnimationFrame === "function")
  ? (cb) => window.requestAnimationFrame(cb)
  : (cb) => setTimeout(cb, 16);
function frame() {
  scrollTick();
  if (question) raf(frame); else scroll.running = false;
}
function ensureScrolling() {
  if (scroll.running || !question) return;
  scroll.running = true;
  scroll.last = Date.now();
  raf(frame);
}

// LEFT/RIGHT keys and spoken "scroll up/down": a big step, then auto-scroll pauses.
function scrollBy(dir) {
  if (!question) return;
  setPos(scroll.pos + dir * SCROLL_KEY_PX);
  scroll.holdUntil = Date.now() + SCROLL_PAUSE_MS;
  touch();
  scrollTick();
}

// An artifact image changes the height when it loads (or is replaced by a note when it fails): the card
// is unread until then, and is measured again afterwards.
function imageSettled() {
  scroll.imgs = Math.max(0, scroll.imgs - 1);
  scrollTick();
}

// --- queue strip ---------------------------------------------------------------------
// Numbered lines "1 LAPTOP Claude Code wants to run git push…", current one brighter. Each row is the card
// question (the queue item's title, Plan 5c B7) clipped at QUEUE_TITLE_CHARS. Positions are the server's
// 1-based queue order, the same numbers "item 3" / UP / DOWN use. Long queues show a window around the
// current item plus an "and N more" pill.

function renderQueue(msg) {
  const items = Array.isArray(msg.items) ? msg.items.filter((i) => i && typeof i.id === "string") : [];
  queue = { items, current: typeof msg.current === "string" ? msg.current : null };
  el.queue.replaceChildren();
  if (!items.length) return;
  const cur = items.findIndex((i) => i.id === queue.current);
  let start = 0;
  if (items.length > QUEUE_LINES) {
    start = Math.max(0, Math.min(cur - 1, items.length - QUEUE_LINES));
  }
  const end = Math.min(items.length, start + QUEUE_LINES);
  if (start > 0) el.queue.append(queueMore(`${start} before`));
  for (let i = start; i < end; i++) {
    const it = items[i];
    const li = document.createElement("li");
    if (i === cur) li.className = "current";
    const n = document.createElement("span"); n.className = "n"; n.textContent = String(i + 1);
    const src = document.createElement("span"); src.className = "src";
    // The server's label (its adapter's or project's name); older servers: the client's own source map.
    const label = typeof it.label === "string" && it.label ? it.label
      : SOURCE_LABEL[it.source] || String(it.source || "").toUpperCase();
    src.textContent = label;
    let title = String(it.title || it.id).replace(/\s+/g, " ").trim();
    if (title.startsWith(label + " · ")) title = title.slice(label.length + 3);  // no "OPS OPS ·"
    const t = document.createElement("span"); t.className = "t"; t.textContent = clip(title, QUEUE_TITLE_CHARS);
    li.append(n, src, t);
    el.queue.append(li);
  }
  if (end < items.length) el.queue.append(queueMore(`and ${items.length - end} more`));
}

function queueMore(text) {
  const li = document.createElement("li");
  li.className = "more";
  const pill = document.createElement("span"); pill.className = "pill"; pill.textContent = text;
  li.append(pill);
  return li;
}

// At most n characters; a longer text is cut and ends in "…" (which counts toward n).
function clip(text, n) {
  return text.length <= n ? text : text.slice(0, n - 1).trimEnd() + "…";
}

// --- banner: a new item arrived while something else is on screen ---------------------

const BANNER_FADE_MS = 1200;            // matches the CSS opacity transition
let bannerTimer = null;
let bannerSwapTimer = null;
function banner(text) {
  if (typeof text !== "string" || !text.trim()) return;
  clearTimeout(bannerTimer);
  clearTimeout(bannerSwapTimer);
  const show = () => {
    el.banner.textContent = text;
    el.banner.classList.add("on");
    bannerTimer = setTimeout(() => el.banner.classList.remove("on"), BANNER_MS);
  };
  if (el.banner.classList.contains("on") && el.banner.textContent !== text) {
    el.banner.classList.remove("on");            // a second banner: fade out, swap, fade in
    bannerSwapTimer = setTimeout(show, BANNER_FADE_MS);
  } else {
    show();
  }
}

// The quiet header (Plan 5c B7): from question.meta, never an id, nonce, or session note.
//   a series (meta.series, e.g. an adapter's review set) -> "<source_label> · i of n", counted among the queue
//     items that carry this item's queue label;
//   a lane prompt (meta.source_label "lane")             -> "Lane · <project> · <kind>";
//   the laptop                                           -> "Claude Code · <session> · <age>";
//   anything else                                        -> "<project> · <kind> · <age>".
// Empty parts are skipped; a frame without meta shows its source label, or nothing.
const HEADER_SEP = " · ";

// Hearth G2, the where-line: a filled honey dot, "Needs you, <i> of <n>" (the card's place in the strip; just
// "Needs you" when it is not there), the class pill ("Legal", "Money, card only", "Card only"; none for a card
// with no class that the voice can answer), then the quiet header (labelFor) in smoke.
function renderWhere(q) {
  const at = queue.items.findIndex((i) => i.id === q.id);
  const span = (cls, text) => {
    const s = document.createElement("span"); s.className = cls; s.textContent = text; return s;
  };
  const parts = [span("g need", ""),
                 span("where", at >= 0 ? `Needs you, ${at + 1} of ${queue.items.length}` : "Needs you")];
  const pill = pillText(q);
  if (pill) parts.push(span(cardOnlyCard() ? "pill card-only" : "pill", pill));
  const meta = labelFor(q);
  if (meta) parts.push(span("meta", meta));
  el.label.replaceChildren(...parts);
}

function pillText(q) {
  const raw = typeof q.item_class === "string" ? q.item_class.trim().replace(/[-_]+/g, " ") : "";
  const name = raw ? raw[0].toUpperCase() + raw.slice(1) : "";
  if (cardOnlyCard()) return name ? `${name}, card only` : "Card only";
  return name;
}

// v0.12.0 D3: a card with an outcome rubric adds its count ("1 of 2 met", meta.rubric) to the quiet header.
function labelFor(q) {
  const m = q.meta && typeof q.meta === "object" ? q.meta : {};
  const count = typeof m.rubric === "string" && m.rubric.trim() ? `${m.rubric.trim()} met` : "";
  const label = headerFor(q, m);
  return count ? [label, count].filter(Boolean).join(HEADER_SEP) : label;
}

function headerFor(q, m) {
  const s = (v) => (typeof v === "string" ? v.trim() : "");
  const join = (parts) => parts.filter(Boolean).join(HEADER_SEP);
  if (m.series === true) {
    const item = queue.items.find((i) => i.id === q.id);
    const label = item && typeof item.label === "string" ? item.label : "";
    const series = label ? queue.items.filter((i) => i.label === label) : [];
    const at = series.findIndex((i) => i.id === q.id);
    return join([s(m.source_label), at >= 0 ? `${at + 1} of ${series.length}` : ""]);
  }
  if (s(m.source_label) === "lane") return join(["Lane", s(m.project), s(m.kind)]);
  if (q.source === "laptop") return join(["Claude Code", s(m.project), s(m.age)]);
  return join([s(m.project), s(m.kind), s(m.age)]) || s(m.source_label);
}

// Numbered chips "1 · Approve ★" (★ = recommended), numbered by position in question.options, the same numbers
// the gate hears ("ship it 2"); then one unnumbered "details" chip, last. No phrase in the chip: the hint line
// says how to answer. The "(read to end)" note follows options[].locked until the card was read to the end.
// Hearth G2: the chips are drawn as stones (a vertical stack, a number token, dashed while locked); after a
// locked card was read to the end, "Read to the end. Options are open." shows above them.
function renderOptions(q) {
  el.options.replaceChildren();
  let n = 0;
  let gated = false;
  for (const opt of q.options || []) {
    n += 1;
    const chip = document.createElement("span");
    const locked = opt.locked !== false && !scroll.seen && q.voice_approvable;
    gated = gated || (opt.locked !== false && q.voice_approvable === true);
    chip.className = "chip" + (opt.recommended === true ? " recommended" : "") + (locked ? " locked" : "");
    chip.dataset.id = opt.id;
    const num = document.createElement("span"); num.className = "n"; num.textContent = String(n);
    const sep = document.createElement("span"); sep.className = "sep"; sep.textContent = " · ";
    chip.append(num, sep, document.createTextNode(String(opt.label || opt.id || "").trim()));
    if (opt.recommended === true) {
      const star = document.createElement("span"); star.className = "star"; star.textContent = "★";
      chip.append(document.createTextNode(" "), star);
    }
    if (locked) {
      const lock = document.createElement("span"); lock.className = "lock"; lock.textContent = " (read to end)";
      chip.append(lock);
    }
    el.options.append(chip);
  }
  el.readnote.classList.toggle("on", gated && scroll.seen);
  const details = document.createElement("span");
  details.className = "chip details";
  details.dataset.action = "details";
  details.textContent = "details";
  el.options.append(details);
}

// The hint line is the server's (question.hint, set at frame time with the confirm phrase).
function renderHint(q) {
  el.hint.replaceChildren();
  el.hint.textContent = typeof q.hint === "string" ? q.hint : "";
}

// v0.16.0: a card's images (question.meta.images, from the store item's extra.images) take the dragon's place in the
// left column, large: up to four paper tiles side by side (a draft beside its source crop), each with its label
// ("Draft", "Source", "A") and caption under it; the dragon comes back with the next card that has none. They stand
// beside the text, not in it, so the read-to-end scroll is the card's text alone. Same-origin /api/images/ only.
function renderImages(list) {
  const box = el.tvImages;
  box.replaceChildren();
  const wrap = document.createElement("div");
  for (const im of list.slice(0, 4)) {
    if (!im || typeof im.url !== "string") continue;
    let url;
    try { url = new URL(im.url, location.href); } catch { continue; }
    if (url.origin !== location.origin || !url.pathname.startsWith("/api/images/")) continue;
    const fig = document.createElement("figure");
    fig.className = "card-image";
    const tile = document.createElement("div");
    tile.className = "tile";
    const img = new Image();
    img.alt = typeof im.alt === "string" ? im.alt : "";
    img.decoding = "async";
    if (im.width > 0 && im.height > 0) { img.width = im.width; img.height = im.height; }
    img.onerror = () => { img.replaceWith(dimNote("image failed to load")); };
    img.src = url.href;
    tile.append(img);
    fig.append(tile);
    const words = [im.label, im.caption].filter((s) => typeof s === "string" && s.trim()).join(" · ");
    if (words) {
      const cap = document.createElement("figcaption");
      cap.textContent = words;
      fig.append(cap);
    }
    wrap.append(fig);
  }
  const any = wrap.children.length > 0;
  if (any) {
    wrap.className = `card-images n${wrap.children.length}`;
    box.append(wrap);
  }
  box.hidden = !any;
  document.body.classList.toggle("with-images", any);
}

function renderArtifact(a, q) {
  scroll.imgs = 0;
  el.artifact.replaceChildren();
  el.artifact.className = "";
  renderImages(q && q.meta && Array.isArray(q.meta.images) ? q.meta.images : []);
  if (!a || !a.kind || a.kind === "none") return;
  if (a.kind === "image") {
    let url;
    try { url = new URL(a.ref, location.href); } catch { return; }
    if (url.origin !== location.origin) {
      el.artifact.append(dimNote("image is not on this origin; not loaded"));
      return;
    }
    const img = new Image();
    img.alt = "";
    scroll.imgs += 1;
    let settled = false;
    const settle = () => { if (!settled) { settled = true; imageSettled(); } };
    img.onload = settle;
    img.onerror = () => {
      console.warn("artifact image failed to load:", url.href);
      img.replaceWith(dimNote("image failed to load"));
      settle();
    };
    img.src = url.href;
    el.artifact.append(img);
    if (img.complete && img.naturalHeight > 0) settle();  // already cached
    return;
  }
  const pre = document.createElement("pre");
  if (a.kind === "diff") {
    el.artifact.className = "diff";
    for (const line of String(a.text || "").split("\n")) {
      const span = document.createElement("span");
      span.className = diffClass(line);
      span.textContent = line + "\n";
      pre.append(span);
    }
  } else {
    pre.textContent = String(a.text || "");
  }
  el.artifact.append(pre);
}

function diffClass(line) {
  if (line.startsWith("+++") || line.startsWith("---")) return "meta";
  if (line.startsWith("@@")) return "hunk";
  if (line.startsWith("diff ") || line.startsWith("index ")) return "meta";
  if (line.startsWith("+")) return "add";
  if (line.startsWith("-")) return "del";
  return "ctx";
}

function dimNote(text) {
  const p = document.createElement("p");
  p.className = "hint";
  p.textContent = text;
  return p;
}

// Clears the payload from the DOM and from memory. The dragon column is
// untouched; the screen state decides what is visible.
function wipe(keepCaption = false) {
  hideHelp();
  forgetSeen();
  scroll.imgs = 0;
  sessionLive = false;
  question = null;
  clearFocus();
  el.label.replaceChildren();
  for (const k of ["title", "body"]) el[k].textContent = "";
  faceBody(true);
  if (!keepCaption || captionKind === "cardonly") setCaption("", "");  // the card-only line goes with its card
  el.artifact.replaceChildren();
  el.artifact.className = "";
  renderImages([]);   // v0.16.0: the dragon back in its place
  el.options.replaceChildren();
  el.readnote.classList.remove("on");
  el.hint.replaceChildren();
  if (queue.current !== null) { queue.current = null; renderQueue(queue); }
  if (zoomed) setZoom(false, /*quiet*/ true);
}

// --- caption: spoken line, or the mic cue -------------------------------------------
// One line under the dragon. Swapping between kinds fades out, then in (1 s each);
// updating a live partial transcript changes the text in place.

let captionKind = "";       // "" | "say" | "mic" | "cardonly"
let captionTimer = null;
let micErrorTimer = null;

// Hearth G2: a card the TV cannot answer by voice (and not a laptop card) puts CARD_ONLY_LINE in the dragon's
// line while no spoken caption is up. A new card replaces an older spoken line (the answer it followed is on
// the undo strip); a say that comes after the card wins, and the line comes back when the caption clears.
function cardOnlyCard() {
  return !!question && question.voice_approvable === false && question.source !== "laptop";
}
function cardOnlyCaption(newCard) {
  if (captionKind === "mic") return;
  if (cardOnlyCard()) {
    if (captionKind === "" || captionKind === "cardonly" || (newCard && captionKind === "say")) {
      setCaption(CARD_ONLY_LINE, "cardonly");
    }
  } else if (captionKind === "cardonly") {
    setCaption("", "");
  }
}

function setCaption(text, kind) {
  if (!text && cardOnlyCard() && kind !== "mic") { text = CARD_ONLY_LINE; kind = "cardonly"; }
  clearTimeout(captionTimer);
  const same = kind === captionKind;
  if (same || !el.caption.textContent) {
    captionKind = kind;
    el.caption.textContent = text;
    el.caption.classList.toggle("mic", kind === "mic");
    el.caption.classList.remove("swap");
    return;
  }
  el.caption.classList.add("swap");
  captionTimer = setTimeout(() => {
    captionKind = kind;
    el.caption.textContent = text;
    el.caption.classList.toggle("mic", kind === "mic");
    el.caption.classList.remove("swap");
  }, CAPTION_FADE_MS);
}

// From the Android shell: "listening", "heard:<partial>", "idle", "error:<NAME>".
function onMicState(s) {
  if (typeof s !== "string") return;
  clearTimeout(micErrorTimer);
  touch();
  if (s === "listening") {
    // Barge-in: the owner pressed OK to talk, so the dragon stops talking at once.
    micActive = true;
    stopSpeech();
    // OK-to-talk is a deliberate remote action, equivalent to star: reopen.
    if (!sessionLive) send({ type: "control", action: "star" });
    clearTimeout(captionTimer);         // drop the spoken caption (and any pending swap) at once
    el.caption.textContent = "";
    setCaption("listening…", "mic");
  } else if (s.startsWith("heard:")) {
    micActive = true;
    const partial = s.slice(6).trim();
    setCaption(partial || "listening…", "mic");
  } else if (s === "idle") {
    micActive = false;
    if (captionKind === "mic") setCaption("", "");
  } else if (s.startsWith("error:")) {
    micActive = false;
    const name = s.slice(6);
    const line = name === "NO_MATCH" || name === "SPEECH_TIMEOUT" ? "didn’t catch that" : "mic trouble";
    setCaption(line, "mic");
    micErrorTimer = setTimeout(() => { if (captionKind === "mic") setCaption("", ""); }, MIC_ERROR_MS);
  }
}

// --- audio -----------------------------------------------------------------------

let actx = null;
let speaking = null;
let speechGen = 0;        // bumped by stopSpeech: a wav still decoding when it is bumped never plays
let micActive = false;    // the mic is listening ("listening"/"heard:"): a say shows its caption only

function audio() {
  if (!actx) {
    const Ctx = window.AudioContext || window.webkitAudioContext;
    if (!Ctx) return null;
    actx = new Ctx();
  }
  if (actx.state === "suspended") actx.resume().catch(() => {});
  return actx;
}

// The app is in the background (WebView paused, another app on the TV): captions only, never sound.
function pageHidden() { return document.visibilityState === "hidden"; }

function say(msg) {
  setCaption(msg.text || "", "say");
  if (msg.wav_b64 && !micActive && !pageHidden()) {
    playWav(msg.wav_b64).catch((e) => console.warn("say: audio failed", e));
  }
}

async function playWav(b64) {
  const ctx = audio();
  if (!ctx) return;
  const gen = ++speechGen;
  const bin = atob(b64);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  const buf = await ctx.decodeAudioData(bytes.buffer);
  if (gen !== speechGen || micActive || pageHidden()) return;   // barged in, a newer say, or hidden
  stopSpeech();
  speechGen = gen;
  const src = ctx.createBufferSource();
  const gain = ctx.createGain();
  gain.gain.value = SAY_GAIN;
  src.buffer = buf;
  src.connect(gain).connect(ctx.destination);
  src.onended = () => { if (speaking === src) speaking = null; };
  src.start();
  speaking = src;
}

function stopSpeech() {
  speechGen++;
  if (speaking) {
    try { speaking.stop(); } catch { /* already ended */ }
    try { speaking.disconnect(); } catch { /* already disconnected */ }
    speaking = null;
  }
}

// The client synthesizes no sound of its own (no chimes).
// Everything audible is the server's say.wav_b64.

// --- input ----------------------------------------------------------------------
// Remote: UP = previous queued item, DOWN = next, LEFT/RIGHT =
// move between option chips, OK = talk (or select the focused chip), long-press
// OK = zoom, BACK = blank the screen now, app launch/star = open Dragon.
// Hearth B3: BACK is undo while this TV's last answer is held (undoable), blank otherwise; the blank key
// always blanks. B1: the first RIGHT into the stones lands on the recommended one.

const KEYS = new Set(["star", "blank", "later", "up", "down", "zoom", "back", "left", "right", "ok"]);

function key(name) {
  if (!KEYS.has(name)) return;
  audio();            // a key press is a user gesture: unlock the audio context
  touch();
  // Regular layout: UP/DOWN scroll the desk; zoom, blank and BACK go back to the quiet view.
  if (layout === "regular") {
    if (name === "up" || name === "down") { scrollRegular(name === "up" ? -1 : +1); return; }
    if (name === "back" && undoable()) {   // inside the undo window BACK undoes; after it, as today, quiet
      stopSpeech();
      send({ type: "control", action: "undo" });
      return;
    }
    if (name === "zoom" || name === "blank" || name === "back") {
      send({ type: "control", action: "quiet" });
      return;
    }
  }
  // The help card closes on any key; that press does nothing else (BACK/blank still blank).
  if (el.help.classList.contains("on") && name !== "star") {
    hideHelp();
    if (name !== "back" && name !== "blank") return;
  }
  switch (name) {
    case "star":  send({ type: "control", action: "star" }); break;
    case "back":
      if (undoable()) {          // the page decides again, so a window that ran out meanwhile blanks
        stopSpeech();
        send({ type: "control", action: "undo" });
        break;
      }
      // falls through: outside the window BACK blanks, as before
    case "blank":
      stopSpeech();
      setState("black");
      wipe();
      send({ type: "control", action: "blank" });
      break;
    case "later":
    case "down":  send({ type: "control", action: "next" }); break;
    case "up":    send({ type: "control", action: "previous" }); break;
    case "zoom":  if (question) setZoom(!zoomed); else send({ type: "control", action: "regular" }); break;
    // on a long card LEFT/RIGHT scroll (RIGHT down, LEFT up); otherwise they focus chips.
    // At the bottom, RIGHT goes on to the chips.
    case "left":  if (overflowing() && selected < 0) scrollBy(-1); else moveSelection(-1); break;
    case "right": if (overflowing() && !atEnd()) scrollBy(+1); else moveSelection(+1); break;
    case "ok":    chooseSelected(); break;
  }
}

// D-pad focus on a chip. While a chip has focus the shell forwards OK as a
// key (window.dragon.wantsOk); otherwise OK means "talk". Focus expires.
// B1: from nothing, RIGHT lands on the first recommended option stone (else stone 1); LEFT on the last (details).
function moveSelection(delta) {
  const chips = el.options.children;
  if (!chips.length) return;
  if (selected < 0) {
    const rec = Array.prototype.findIndex.call(chips,
      (c) => String(c.className).split(/\s+/).includes("recommended"));
    selected = delta > 0 ? Math.max(0, rec) : chips.length - 1;
  } else {
    selected = Math.max(0, Math.min(chips.length - 1, selected + delta));
  }
  for (let i = 0; i < chips.length; i++) chips[i].classList.toggle("selected", i === selected);
  window.dragon.wantsOk = true;
  clearTimeout(focusTimer);
  focusTimer = setTimeout(clearFocus, DPAD_FOCUS_MS);
}

function clearFocus() {
  clearTimeout(focusTimer);
  selected = -1;
  for (const chip of el.options.children) chip.classList.remove("selected");
  window.dragon.wantsOk = false;
}

function chooseSelected() {
  const chip = el.options.children[selected];
  if (!question || !chip) { clearFocus(); return; }
  if (chip.dataset.action === "details") send({ type: "control", action: "details" });  // shows, never answers
  else send({ type: "choose", question_id: question.id, option_id: chip.dataset.id });
  clearFocus();
}

// Zoom is a two-step cross-fade so the layout change is never seen moving.
let zoomTimer = null;
function setZoom(on, quiet = false) {
  if (on === zoomed) return;
  zoomed = on;
  if (!quiet) send({ type: "control", action: "zoom" });
  clearTimeout(zoomTimer);
  document.body.classList.add("fading");
  zoomTimer = setTimeout(() => {
    document.body.classList.toggle("zoom", on);
    document.body.classList.remove("fading");
  }, ZOOM_FADE_MS);
}

// The id of the question on screen when the owner spoke; the server answers only that one.
function shownId() { return question && typeof question.id === "string" ? question.id : null; }
// The show_seq of the question frame on screen, or null.
function shownSeq() { return question ? scroll.seq : null; }

// Public API for the Android shell.
window.dragon = {
  wantsOk: false,
  onMicText(text) {
    if (typeof text !== "string" || !text.trim()) return;
    micActive = false;   // the owner finished speaking: the reply may be heard
    if (captionKind === "mic") setCaption("", "");
    if (!sessionLive) send({ type: "control", action: "star" });
    send({ type: "utterance", text: text.trim(), shown_id: shownId() });
    touch();
  },
  onMicAudio(pcm16_b64, rate) {
    if (typeof pcm16_b64 !== "string" || !pcm16_b64) return;
    micActive = false;   // the owner finished speaking, whether or not the frame is sent
    if (helloInfo()?.audio === false) return;   // the server has no speech-to-text (voice.whisper_model: none)
    send({ type: "audio", pcm16_b64, rate: Number(rate) || 16000, shown_id: shownId() });
    touch();
  },
  onMicState(s) { onMicState(s); },
  onKey(name) { key(String(name)); },
  get state() {
    return { screen: state, zoomed, question: question && question.id,
             selected, wantsOk: this.wantsOk, connected: streamOpen,
             speaking: !!speaking, micActive, caption: el.caption.textContent,
             queue: queue.items.map((i) => i.id), current: queue.current,
             banner: el.banner.classList.contains("on") ? el.banner.textContent : "",
             undoable: undoable() };   // Hearth B3: the APK asks this before acting on Back
  },
};

// Laptop testing: keyboard stands in for the remote.
const KEYMAP = {
  s: "star", b: "blank", l: "later", z: "zoom",
  ArrowLeft: "left", ArrowRight: "right", ArrowUp: "up", ArrowDown: "down",
  Enter: "ok", Escape: "back", Backspace: "back", GoBack: "back",
};

document.addEventListener("visibilitychange", () => {
  if (pageHidden()) { stopSpeech(); return; }
  scrollTick();          // back in front: measure again (a card that fits is seen now)
  ensureScrolling();
});

document.addEventListener("keydown", (ev) => {
  if (ev.target === el.typebox) {
    if (ev.key === "Enter") {
      window.dragon.onMicText(el.typebox.value);
      el.typebox.value = "";
    } else if (ev.key === "Escape" || ev.key === "/") {
      hideTypebox();
      ev.preventDefault();
    }
    return;
  }
  if (ev.key === "/") {
    el.typebox.hidden = false;
    el.typebox.focus();
    ev.preventDefault();
    return;
  }
  const name = KEYMAP[ev.key];
  if (name) { key(name); ev.preventDefault(); }
});

function hideTypebox() {
  el.typebox.hidden = true;
  el.typebox.blur();
}

// --- fit, idle wipe, drift ---------------------------------------------------------

// The page is designed at 1920x1080. Scale that canvas to the viewport (the
// Streamer's WebView may report 960x540 at DPR 2) and letterbox in black.
function fit() {
  const s = Math.min(window.innerWidth / 1920, window.innerHeight / 1080) || 1;
  const ox = Math.round((window.innerWidth - 1920 * s) / 2);
  const oy = Math.round((window.innerHeight - 1080 * s) / 2);
  el.fit.style.transform = `translate(${ox}px, ${oy}px) scale(${s})`;
}
window.addEventListener("resize", fit);
fit();

// After 60 s of quiet the client wipes itself and tells the server (I4), so the
// server ends the session too and drops any reply still in flight. While the
// dragon is thinking or talking the wipe waits another period instead.
// UX-10: 180 s while a question is on screen in an owner session; after the wipe the dim mark stays up if
// anything is still waiting (the room can see Dragon is holding something), else black.
let lastTouch = 0;
function idleLimit() { return question && sessionLive ? IDLE_READING_MS : IDLE_WIPE_MS; }
function touch() {
  clearTimeout(idleTimer);
  lastTouch = Date.now();
  const arm = (ms) => {
    idleTimer = setTimeout(() => {
      if (state === "thinking" || state === "talking") { touch(); return; }
      const left = idleLimit() - (Date.now() - lastTouch);
      if (left > 0) { arm(left); return; }       // a question came up meanwhile: the longer limit applies
      const waiting = queue.items.length > 0;
      wipe();
      setState(waiting ? "mark" : "black");
      send({ type: "control", action: "wiped" });
    }, ms);
  };
  arm(IDLE_WIPE_MS);
}

function drift() {
  driftIndex = (driftIndex + 1) % DRIFT_STEPS.length;
  const [x, y] = DRIFT_STEPS[driftIndex];
  el.stage.style.transform = `translate(${x}px, ${y}px)`;
}

setInterval(drift, DRIFT_EVERY_MS);
loadAssets();
connect();
