// v0.13.0 Task 19: the phone's session thread (sessions.js createThread) under a fake DOM. Deltas stream into one
// bubble that a text frame replaces; a reconnect replays ?after=<last n> and the partial without duplicates; a card
// renders inline and answers through /reply; a card-only card opens the confirm sheet and sends the digest; the
// Done row; Ring anyway; Stop; the mode menu; compose (never auto-sent by talk); end cards; leave unwatches.
// Usage: node sessions_thread.mjs <path to sessions.js>. Prints one JSON line.
import { createHash } from "node:crypto";
import { pathToFileURL } from "node:url";
import { deepText, fakeDocument, fakeEl, fire, settle, walk } from "./fakeweb.mjs";

fakeDocument();
const S = await import(pathToFileURL(process.argv[2]).href);

const hasClass = (n, c) => String(n.className || "").split(/\s+/).includes(c);
const find = (root, c) => walk(root).filter((n) => hasClass(n, c));
const byText = (root, tag, text) => walk(root).find((n) => n.tagName === tag && deepText(n) === text);
const flush = async () => { for (let i = 0; i < 8; i++) await settle(); };
const sha = (t) => createHash("sha256").update(t, "utf8").digest("hex");

const gets = [];
const posts = [];
const reads = {};          // url -> body for GET
const replies = [];        // queued POST answers: [path suffix, status, data]
const getJSON = async (url) => {
  gets.push(url);
  if (!(url in reads)) throw new Error(`${url}: 404`);
  if (typeof reads[url] === "function") return reads[url]();   // a deferred answer (fix round 1: the read race)
  return JSON.parse(JSON.stringify(reads[url]));
};
let hold = null;           // a promise a /send waits on (the send-once test)
const post = async (path, body) => {
  posts.push([path, body]);
  if (hold && path.endsWith("/send")) await hold;
  const i = replies.findIndex(([suffix]) => path.endsWith(suffix));
  if (i >= 0) {
    const [, status, data] = replies.splice(i, 1)[0];
    return { status, data };
  }
  return { status: 200, data: {} };
};
let backs = 0;
let changed = 0;
let Recog = null;
const root = fakeEl("section");
const thread = S.createThread(root, {
  getJSON, post, sha256: async (t) => sha(t), recognition: () => Recog,
  onBack: () => { backs += 1; }, changed: () => { changed += 1; },
});
const P = thread.parts;
let focused = 0;
P.field.focus = () => { focused += 1; };

const out = {};
const log = () => walk(P.log).filter((n) => n.tagName === "LI").map((n) => ({
  cls: n.className, text: deepText(n), cursor: find(n, "cursor").length }));

// -- open: watch, read, render ---------------------------------------------------------------------------------
const rec = (over) => ({ sid: "S-1", name: "Pebble game", host: "box", folder: "pebble-run", mode: "auto",
  state: "working", item_id: "", pinned: false, ring_anyway: false, pending: null, end_cards: [], ...over });
reads["/api/sessions/S-1"] = { session: rec(), partial: null, entries: [
  { n: 1, kind: "owner", text: "Make me a small phone game." },
  { n: 2, kind: "text", role: "assistant", text: "Plan: a canvas game." },
  { n: 3, kind: "tool_use", id: "t1", name: "Write", input: { file_path: "index.html" } },
  { n: 4, kind: "tool_result", tool_use_id: "t1", is_error: false, text: "" },
] };
await thread.open("S-1", { focus: true });
await flush();
out.open = { log: log(), name: deepText(P.name), where: deepText(P.where), stop: !P.stop.hidden,
  focused, watch: posts.filter(([p]) => p.endsWith("/watch")).map(([p]) => p), gets: gets.slice() };

// -- streaming: deltas into one bubble, a text frame replaces it -----------------------------------------------
const frame = (kind, extra) => thread.onFrame({ type: "thread", kind, sid: "S-1", run: "r1", ...extra });
frame("delta", { n: 5, seq: 3, text: "Hel" });
frame("delta", { n: 5, seq: 3, text: "lo" });
frame("delta", { n: 9, seq: 3, text: "x", sid: "S-OTHER" });   // another session's frame: ignored
const streaming = log();
frame("text", { n: 5, seq: 3, text: "Hello world." });
out.stream = { streaming, after: log() };

// -- reconnect: ?after=<last n>, the partial shown in the same bubble, no duplicates ---------------------------
frame("delta", { n: 6, seq: 4, text: "Par" });
reads["/api/sessions/S-1?after=5"] = { session: rec(), entries: [{ n: 5, kind: "text", text: "Hello world." }],
  partial: { run: "r1", seq: 4, n: 6, text: "Partial so far" } };
posts.length = 0;
await thread.resync();
await flush();
const replay = log();
frame("delta", { n: 6, seq: 4, text: "!" });
frame("text", { n: 6, seq: 4, text: "Partial so far!" });
frame("text", { n: 6, seq: 4, text: "Partial so far!" });   // a duplicate frame
out.reconnect = { gets: gets.filter((g) => g.includes("after")), rewatch: posts.map(([p]) => p), replay, after: log() };

// -- a tool frame is one muted line ----------------------------------------------------------------------------
frame("tool", { n: 8, name: "Bash", input: "{'command': 'git push'}", ok: true, result: "ok" });
out.tool = log().filter((l) => hasClass({ className: l.cls }, "tool")).map((l) => l.text);

// -- an inline card: a permission (Allow posts /reply), a question as chips -------------------------------------
posts.length = 0;
frame("card", { n: 8, prompt: { id: "c1", kind: "permission", tool: "Bash", input: { command: "gh repo create x" },
  questions: [], card_only: false, card_class: null } });
const card1 = find(P.cardSlot, "thread-card")[0];
out.card = { shown: Boolean(card1), text: deepText(card1) };
fire(byText(P.cardSlot, "BUTTON", "Allow"), "click");
await flush();
frame("answer", { by: "serve", n: 9, prompt_id: "c1", decision: "allow", text: "" });
out.card.posts = posts.slice();
out.card.cleared = find(P.cardSlot, "thread-card").length === 0;
posts.length = 0;
frame("card", { n: 9, prompt: { id: "q1", kind: "question", tool: "", input: {}, card_only: false,
  questions: [{ question: "Name the game?", multiSelect: false, options: [{ label: "Pebble Run" }, { label: "Log Hop" }] }] } });
out.question = { chips: find(P.cardSlot, "chip").map(deepText) };
fire(byText(P.cardSlot, "BUTTON", "Log Hop"), "click");
await flush();
out.question.posts = posts.slice();
frame("answer", { by: "serve", n: 10, prompt_id: "q1", answers: { "Name the game?": "Log Hop" }, text: "" });

// -- card-only: the first tap is refused with the confirm text; the sheet sends its digest -------------------
posts.length = 0;
const confirmText = "session permission card c2\nclass: push\nallow: Bash {\"command\": \"git push\"}";
frame("card", { n: 10, prompt: { id: "c2", kind: "permission", tool: "Bash", input: { command: "git push" },
  questions: [], card_only: true, card_class: "push" } });
// Task 8 (H4): the payload differs from the confirm text; the sheet shows exactly the text it hashes
replies.push(["/reply", 409, { error: "confirm", payload: "PAYLOAD-ONLY allow git push", confirm_text: confirmText }]);
const sheetBefore = P.confirm.hidden;
fire(byText(P.cardSlot, "BUTTON", "Allow"), "click");
await flush();
out.confirm = { before: sheetBefore, shown: !P.confirm.hidden, text: deepText(P.confirm) };
fire(byText(P.confirm, "BUTTON", "Confirm"), "click");
await flush();
out.confirm.posts = posts.slice();
out.confirm.digest = sha(confirmText);
out.confirm.hiddenAfter = P.confirm.hidden;
frame("answer", { by: "serve", n: 11, prompt_id: "c2", decision: "allow", text: "" });

// -- the Done row (a free session), Keep talking focuses, Close posts --------------------------------------------
frame("done", { n: 12, subtype: "success", turn: "owner" });
frame("state", { n: 12, state: "idle" });
out.done = { free: find(P.doneSlot, "chip").map(deepText), stop: !P.stop.hidden };
focused = 0;
fire(byText(P.doneSlot, "BUTTON", "Keep talking"), "click");
out.done.focused = focused;

// -- Ring anyway, the mode menu, Stop ---------------------------------------------------------------------------
posts.length = 0;
replies.push(["/ring", 200, { sid: "S-1", ring_anyway: true }]);
fire(P.ring, "click");
await flush();
out.ring = { posts: posts.slice(), pressed: P.ring.attrs["aria-pressed"] };
posts.length = 0;
fire(P.mode, "click");
out.mode = { chips: find(P.modeMenu, "chip").map(deepText), open: !P.modeMenu.hidden };
replies.push(["/mode", 200, { mode: "ask", applied: true, state: "idle" }]);
fire(byText(P.modeMenu, "BUTTON", "ask"), "click");
await flush();
out.mode.posts = posts.slice();
out.mode.where = deepText(P.where);

// -- compose: send posts /send and shows the bubble once; talk fills the field and sends nothing ---------------
posts.length = 0;
P.field.value = "Make the logs faster.\n";
fire(P.compose, "submit");
await flush();
out.send = { posts: posts.slice(), field: P.field.value };
frame("state", { n: 13, state: "working" });   // past the last n: the page reads the owner entry it missed
reads["/api/sessions/S-1?after=12"] = { session: rec({ mode: "ask" }), partial: null,
  entries: [{ n: 13, kind: "owner", text: "Make the logs faster." }] };
await flush();
out.send.owner = log().filter((l) => l.cls.includes("me")).map((l) => l.text);
out.send.doneGone = find(P.doneSlot, "chip").length === 0;
out.send.stop = !P.stop.hidden;
posts.length = 0;
fire(P.stop, "click");
await flush();
out.stopPosts = posts.slice();

class FakeRecognition {
  constructor() { FakeRecognition.last = this; }
  start() { this.started = true; }
  stop() { if (this.onend) this.onend(); }
}
Recog = FakeRecognition;
posts.length = 0;
P.field.value = "";
thread.renderCompose();
out.talk = { mic: !P.mic.hidden };
fire(P.mic, "click");
FakeRecognition.last.onresult({ results: [[{ transcript: "call it pebble run" }]] });
FakeRecognition.last.onend();
await flush();
out.talk.field = P.field.value;
out.talk.posts = posts.slice();

// -- leave: unwatch, back --------------------------------------------------------------------------------------
posts.length = 0;
thread.leave();
await flush();
out.leave = { posts: posts.slice(), backs };

// -- Dragon (pinned) and an attached session: no Close --------------------------------------------------------
reads["/api/sessions/S-0"] = { session: rec({ sid: "S-0", name: "Dragon", pinned: true, state: "idle" }),
  partial: null, entries: [{ n: 1, kind: "text", text: "Morning." }, { n: 2, kind: "result", subtype: "success" }] };
await thread.open("S-0");
await flush();
out.pinned = find(P.doneSlot, "chip").map(deepText);
out.pinnedClose = Boolean(byText(root, "BUTTON", "Close"));
reads["/api/sessions/S-4"] = { session: rec({ sid: "S-4", item_id: "OPS-90", state: "idle" }), partial: null,
  entries: [{ n: 1, kind: "text", text: "Done." }, { n: 2, kind: "result", subtype: "success" }] };
await thread.open("S-4");
await flush();
out.attached = { chips: find(P.doneSlot, "chip").map(deepText), badge: deepText(P.badge) };

// -- end cards on a closed session: record toggles per line and memory file; home-change per file -----------
reads["/api/sessions/S-7"] = { session: rec({ sid: "S-7", state: "closed", end_cards: [
  { id: "record-abc", kind: "record", title: "Session Pebble game wants to record: 2 items, 1 memory file",
    lines: [{ id: "items-0", kind: "items", text: "Pebble Run repo" }, { id: "items-1", kind: "items", text: "Logo" }],
    memory: ["memory/games.md"], options: ["record_all", "record_none"] },
  { id: "home-change-S-7", kind: "home-change", title: "Skill change from session Pebble game: accept?",
    files: [{ path: "skills/a.md", diff: "+one", sha256: "b".repeat(64) },
      { path: "skills/b.md", diff: "-two", sha256: "a".repeat(64) }] }] }),
  partial: null, entries: [{ n: 1, kind: "note", text: "session closed" }] };
posts.length = 0;
await thread.open("S-7");
await flush();
const endCards = find(P.endSlot, "end-card");
out.end = { cards: endCards.length, reopen: !P.reopen.hidden, composeHidden: P.compose.hidden,
  diff: walk(P.endSlot).filter((n) => n.tagName === "PRE").map(deepText) };
const recCard = endCards[0];
const skipBtn = walk(recCard).filter((n) => n.tagName === "BUTTON" && n.dataset.line === "items-0")[0];
fire(skipBtn, "click");
const revertBtn = walk(recCard).filter((n) => n.tagName === "BUTTON" && n.dataset.memory === "memory/games.md")[0];
fire(revertBtn, "click");
out.end.toggled = [skipBtn.attrs["aria-pressed"], revertBtn.attrs["aria-pressed"]];
posts.length = 0;
fire(byText(recCard, "BUTTON", "Record all"), "click");
await flush();
const homeCard = endCards[1];
fire(walk(homeCard).find((n) => n.tagName === "BUTTON" && n.dataset.path === "skills/a.md" && deepText(n) === "Accept"), "click");
fire(walk(homeCard).find((n) => n.tagName === "BUTTON" && n.dataset.path === "skills/b.md" && deepText(n) === "Decline"), "click");
fire(byText(homeCard, "BUTTON", "Answer"), "click");
await flush();
out.end.posts = posts.filter(([p]) => p.endsWith("/reply"));

// a change frame for the open session re-reads it (an end card raised with no thread frame)
const before = gets.length;
thread.onFrame({ type: "change", kind: "session", key: "S-7", sid: "S-7", state: "closed" });
thread.onFrame({ type: "change", kind: "session", key: "S-8", sid: "S-8" });
await flush();
out.change = gets.slice(before);
out.changed = changed;

// -- harden H5 (S-8): a home-change card with a cut diff offers Decline only, with the line saying why --------
reads["/api/sessions/S-11"] = { session: rec({ sid: "S-11", state: "closed", end_cards: [
  { id: "home-change-S-11-1", kind: "home-change", title: "Skill change from session Big: accept?",
    files: [{ path: "skills/big.md", diff: "+lots", cut: true }, { path: "skills/c.md", diff: "+c", cut: false }] }] }),
  partial: null, entries: [{ n: 1, kind: "note", text: "session closed" }] };
posts.length = 0;
await thread.open("S-11");
await flush();
const cutCard = find(P.endSlot, "end-card")[0];
out.cut = { buttons: walk(cutCard).filter((n) => n.tagName === "BUTTON").map(deepText), text: deepText(cutCard) };
fire(byText(cutCard, "BUTTON", "Decline"), "click");
await flush();
out.cut.posts = posts.filter(([p]) => p.endsWith("/reply"));
// fix r1: no cut flag, but the cut line's suffix or a binary diff: Decline only too (serve's rule)
out.cutBy = [];
for (const [sid, diff] of [["S-12", "+x\n... (diff cut: the full file is in the session host's home-pending copy)\n"],
  ["S-13", "(binary file changed)\n"], ["S-14", "+plain\n"]]) {
  reads[`/api/sessions/${sid}`] = { session: rec({ sid, state: "closed", end_cards: [
    { id: `home-change-${sid}-1`, kind: "home-change", title: "t", files: [{ path: "skills/x.md", diff }] }] }),
    partial: null, entries: [] };
  await thread.open(sid);
  await flush();
  const card = find(P.endSlot, "end-card")[0];
  out.cutBy.push(walk(card).filter((n) => n.tagName === "BUTTON").map(deepText));
}

// -- Hubs build Phase 8: an agents-only home-change card offers Decline only; a mixed card has no Accept on agents/
reads["/api/sessions/S-15"] = { session: rec({ sid: "S-15", state: "closed", end_cards: [
  { id: "home-change-S-15-1", kind: "home-change", title: "Agent definition change from session G",
    guarded: true, note: "a guarded path; it changes only in the Claude home repo",
    files: [{ path: "agents/cto.md", diff: "+w", guarded: true }] }] }), partial: null, entries: [] };
await thread.open("S-15");
await flush();
const gCard = find(P.endSlot, "end-card")[0];
out.guarded = { buttons: walk(gCard).filter((n) => n.tagName === "BUTTON").map(deepText), text: deepText(gCard) };
reads["/api/sessions/S-16"] = { session: rec({ sid: "S-16", state: "closed", end_cards: [
  { id: "home-change-S-16-1", kind: "home-change", title: "t", files: [
    { path: "agents/cto.md", diff: "+w", guarded: true }, { path: "skills/x.md", diff: "+x" }] }] }),
  partial: null, entries: [] };
await thread.open("S-16");
await flush();
out.mixed = walk(find(P.endSlot, "end-card")[0]).filter((n) => n.tagName === "BUTTON").map(deepText);

// -- fix round 1 (I-1): entries with no frame of their own, and a read answering after later frames ----------
const gapRec = rec({ sid: "S-5", state: "working" });
reads["/api/sessions/S-5"] = { session: gapRec, partial: null, entries: [
  { n: 1, kind: "owner", text: "Go." }, { n: 2, kind: "text", text: "On it." }] };
await thread.open("S-5");
await flush();
gets.length = 0;
// (a) n=3 is a confirm note written by serve (no frame); the text frame n=4 shows the hole and the page reads it
reads["/api/sessions/S-5?after=2"] = { session: gapRec, partial: null, entries: [
  { n: 3, kind: "note", text: "phone: allow · confirm: abcdef012345" }, { n: 4, kind: "text", text: "Pushed." }] };
thread.onFrame({ type: "thread", kind: "text", sid: "S-5", n: 4, text: "Pushed." });
await flush();
out.gap = { gets: gets.slice(), log: log().map((l) => l.text) };
// (b) the owner sends "Again." (n=5, no frame); a state frame past our n starts a read that answers late, after the
// text frame n=7 (n=6 a desk message, no frame) already came: everything is drawn once, in order
P.field.value = "Again.";
fire(P.compose, "submit");
await flush();
gets.length = 0;
let release;
reads["/api/sessions/S-5?after=4"] = () => new Promise((resolve) => { release = resolve; });
thread.onFrame({ type: "thread", kind: "state", sid: "S-5", n: 5, state: "working" });
await flush();
thread.onFrame({ type: "thread", kind: "text", sid: "S-5", n: 7, text: "Both done." });
reads["/api/sessions/S-5?after=7"] = { session: gapRec, partial: null, entries: [] };
release({ session: gapRec, partial: null, entries: [
  { n: 5, kind: "owner", text: "Again." }, { n: 6, kind: "owner", text: "From the desk." },
  { n: 7, kind: "text", text: "Both done." }] });
await flush();
out.race = { gets: gets.slice(), log: log().map((l) => l.text) };
// (c) a replay of everything drawn adds nothing; a new identical message is a new bubble (nothing left to adopt)
reads["/api/sessions/S-5?after=7"] = { session: gapRec, partial: null, entries: [
  { n: 8, kind: "owner", text: "Again." }] };
await thread.resync();
await flush();
out.replay = log().map((l) => l.text);

// -- F-6: Dragon's card-only confirm frame (an item card, then another session's card) -------------------------
const dragonRec = rec({ sid: "S-9", name: "Dragon", pinned: true, state: "working" });
reads["/api/sessions/S-9"] = { session: dragonRec, partial: null, entries: [
  { n: 1, kind: "owner", text: "yes to OPS-7" }, { n: 2, kind: "text", text: "Checking." }] };
reads["/api/sessions/S-9?after=2"] = { session: dragonRec, partial: null, entries: [
  { n: 3, kind: "note", text: "needs your confirm: OPS-7 · yes" }] };
reads["/api/sessions/S-9?after=3"] = { session: dragonRec, partial: null, entries: [
  { n: 4, kind: "note", text: "needs your confirm: S-2 · allow" }] };
await thread.open("S-9");
await flush();
posts.length = 0;
const itemText = "Merge OPS-7?\nwhy\nyes: merge the branch";
// Task 8 conversion (H4): serve's confirm frames carry confirm: true (was: ref + digest opened the sheet); the
// payload differs from the confirm text, and the sheet shows the confirm text (the text it hashes)
thread.onFrame({ type: "thread", kind: "card", sid: "S-9", n: 3, ref: "OPS-7", item_id: "OPS-7", option: "yes",
  updated: "2026-11-08T01:00:00Z", payload: "PAYLOAD-ONLY yes", confirm_text: itemText, digest: sha(itemText),
  confirm: true });
await flush();
out.dragon = { cards: find(P.cardSlot, "thread-card").length, shown: !P.confirm.hidden,
  text: deepText(P.confirm), line: deepText(P.result) };
fire(byText(P.confirm, "BUTTON", "Confirm"), "click");
await flush();
out.dragon.itemPosts = posts.filter(([p]) => !p.endsWith("/watch"));
out.dragon.digest = sha(itemText);
out.dragon.hiddenAfter = P.confirm.hidden;
posts.length = 0;
const sessText = "session permission card p9\nclass: push\nallow: Bash {\"command\": \"git push\"}";
thread.onFrame({ type: "thread", kind: "card", sid: "S-9", n: 4, ref: "S-2", option: "allow",
  prompt: { id: "p9", kind: "permission", tool: "Bash", input: { command: "git push" }, card_only: true },
  payload: "PAYLOAD-ONLY allow", confirm_text: sessText, digest: sha(sessText), confirm: true });
await flush();
out.dragon.sessionCards = find(P.cardSlot, "thread-card").length;
out.dragon.sessionShown = !P.confirm.hidden;
out.dragon.sessionText = deepText(P.confirm);
fire(byText(P.confirm, "BUTTON", "Confirm"), "click");
await flush();
out.dragon.sessionPosts = posts.filter(([p]) => !p.endsWith("/watch"));
out.dragon.sessionDigest = sha(sessText);

// -- Task 8 (H4): a card frame with ref + digest but no confirm: true never opens the sheet ---------------------
posts.length = 0;
const forgedText = "Merge OPS-8?\nwhy\nyes: merge";
thread.onFrame({ type: "thread", kind: "card", sid: "S-9", n: 4, ref: "OPS-8", item_id: "OPS-8", option: "yes",
  payload: "yes: merge", confirm_text: forgedText, digest: sha(forgedText) });
await flush();
out.forged = { shown: !P.confirm.hidden, posts: posts.filter(([p]) => !p.endsWith("/watch")) };

const frame6 = (kind, extra) => thread.onFrame({ type: "thread", kind, sid: "S-6", run: "r1", ...extra });
// -- v0.13.1 Task 14 (H7): the empty thread's hint, in both variants -------------------------------------------
reads["/api/sessions/S-6"] = { session: rec({ sid: "S-6", state: "idle", folder: "_new/pebble-run" }), partial: null, entries: [] };
reads["/api/sessions/S-10"] = { session: rec({ sid: "S-10", name: "Dragon", pinned: true, state: "idle" }), partial: null,
  entries: [] };
await thread.open("S-10");
await flush();
out.hintDragon = { text: deepText(P.hint), hidden: P.hint.hidden };
await thread.open("S-6");
await flush();
out.hintFolder = { text: deepText(P.hint), hidden: P.hint.hidden };

// -- send twice fast sends once; the field is read-only and Send disabled while it is in flight; pending row ------
const sendBtn = find(P.compose, "send")[0];
let releaseSend;
hold = new Promise((resolve) => { releaseSend = resolve; });
posts.length = 0;
P.field.value = "hello there";
fire(P.compose, "submit");
fire(P.compose, "submit");
await flush();
out.once = { sends: posts.filter(([p]) => p.endsWith("/send")).length, readOnly: P.field.readOnly,
  disabled: sendBtn.disabled, log: log().map((l) => [l.cls, l.text]), hintHidden: P.hint.hidden };
// serve queued it for the host: the same row says "starting…"; "delivered" alone changes nothing
frame6("pending", { stage: "queued" });
const queued = log().map((l) => l.text);
frame6("pending", { stage: "delivered" });
out.once.queued = queued;
out.once.delivered = log().map((l) => l.text);
releaseSend();
hold = null;
await flush();
out.once.afterOk = { readOnly: P.field.readOnly, disabled: sendBtn.disabled, field: P.field.value,
  log: log().map((l) => [l.cls, l.text]) };
// the first text frame removes the row
frame6("text", { n: 2, text: "On it." });
out.once.cleared = log().map((l) => [l.cls, l.text]);

// -- an error ack takes the bubble and the row back, restores both controls and keeps the text; a late "delivered"
// frame after it is ignored ---------------------------------------------------------------------------------------
await thread.open("S-6");
await flush();
replies.push(["/send", 502, { error: "host did not answer" }]);
P.field.value = "will fail";
fire(P.compose, "submit");
await flush();
frame6("pending", { stage: "delivered" });
out.errAck = { readOnly: P.field.readOnly, disabled: sendBtn.disabled, field: P.field.value,
  log: log().map((l) => [l.cls, l.text]), result: deepText(P.result), hint: !P.hint.hidden };

// -- a local send never gets a queued frame: its row shows "starting…" after the POST, until the first delta -------
P.field.value = "local";
fire(P.compose, "submit");
await flush();
const localRow = log().filter((l) => l.cls.includes("pending")).map((l) => l.text);
frame6("delta", { n: 2, text: "Hi" });
out.local = { row: localRow, after: log().filter((l) => l.cls.includes("pending")).length };

// -- keyboard: Ctrl/Cmd+Enter sends; Enter sends only with a fine pointer ---------------------------------------
await thread.open("S-6");
await flush();
const key = (ev) => fire(P.field, "keydown", ev);
posts.length = 0;
globalThis.matchMedia = () => ({ matches: false });   // a phone: coarse pointer
P.field.value = "line one";
let prevented = 0;
key({ key: "Enter", preventDefault: () => { prevented += 1; } });
await flush();
const coarseEnter = posts.filter(([p]) => p.endsWith("/send")).length;
key({ key: "Enter", ctrlKey: true, preventDefault: () => { prevented += 1; } });
await flush();
const ctrlEnter = posts.filter(([p]) => p.endsWith("/send")).length;
await thread.open("S-6");
await flush();
globalThis.matchMedia = () => ({ matches: true });    // a desk: fine pointer
posts.length = 0;
P.field.value = "from the desk";
key({ key: "Enter", preventDefault() {} });
await flush();
const fineEnter = posts.filter(([p]) => p.endsWith("/send")).length;
P.field.value = "shift";
await thread.open("S-6");
await flush();
P.field.value = "shifted";
posts.length = 0;
key({ key: "Enter", shiftKey: true, preventDefault() {} });
await flush();
out.keys = { coarseEnter, ctrlEnter, prevented, fineEnter, shiftEnter: posts.filter(([p]) => p.endsWith("/send")).length };
delete globalThis.matchMedia;

// -- the textarea: enterkeyhint send, no grip (CSS), auto-grows ------------------------------------------------
P.field.style = {};
P.field.scrollHeight = 96;
fire(P.field, "input");
out.field = { hint: P.field.attrs.enterkeyhint, height: P.field.style.height };

// -- the head: one row (back, title, stop, bell), the bell is a toggle named "Ring anyway", the mode chip has ▾ ---
out.head = { kids: P.head.children.map((c) => c.className || c.tagName), bell: P.ring.attrs["aria-label"],
  mode: deepText(P.mode), where: deepText(P.where) };

// -- fix round 1: 200-queued, then the host acks with an error (a stored `delivered` entry): row and bubble go,
// the text comes back; a done frame or a closed/idle state frame clears a stuck row too --------------------------
await thread.open("S-6");
await flush();
P.field.value = "queued then failed";
fire(P.compose, "submit");
await flush();
frame6("pending", { stage: "queued" });
const stuck = log().map((l) => [l.cls, l.text]);
reads["/api/sessions/S-6?after=0"] = { session: rec({ sid: "S-6", state: "idle" }), partial: null,
  entries: [{ n: 1, kind: "delivered", error: "host failed" }] };
frame6("pending", { stage: "delivered" });
await flush();
out.queuedErr = { stuck, log: log().map((l) => [l.cls, l.text]), field: P.field.value, result: deepText(P.result),
  readOnly: P.field.readOnly };
// real order for a host-queued send to an idle session: state idle, queued, the 200, then the error ack
await thread.open("S-6");
await flush();
let releaseQ;
hold = new Promise((resolve) => { releaseQ = resolve; });
P.field.value = "real order";
fire(P.compose, "submit");
await flush();
frame6("state", { n: 0, state: "idle" });
frame6("pending", { stage: "queued" });
releaseQ();
hold = null;
await flush();
const startingRow = log().filter((l) => l.cls.includes("pending")).map((l) => l.text);
reads["/api/sessions/S-6?after=0"] = { session: rec({ sid: "S-6", state: "idle" }), partial: null,
  entries: [{ n: 1, kind: "delivered", error: "host failed" }] };
frame6("pending", { stage: "delivered" });
await flush();
out.realOrder = { startingRow, after: log().map((l) => [l.cls, l.text]), field: P.field.value };
for (const [name, fr] of [["done", () => frame6("done", { n: 3, turn: "owner" })],
  ["closed", () => frame6("state", { n: 0, state: "closed" })]]) {
  await thread.open("S-6");
  await flush();
  P.field.value = "x";
  fire(P.compose, "submit");
  await flush();
  const before = log().filter((l) => l.cls.includes("pending")).length;
  fr();
  out.queuedErr[name] = [before, log().filter((l) => l.cls.includes("pending")).length];
}

// -- final review T14: a reconnect catch-up that reads a stored `result` (the turn ended with no text and no done
// frame reached this page) clears the pending row, like the done frame does --------------------------------------
await thread.open("S-6");
await flush();
P.field.value = "ended while away";
fire(P.compose, "submit");
await flush();
const storedBefore = log().filter((l) => l.cls.includes("pending")).length;
const away = { session: rec({ sid: "S-6", state: "idle" }), partial: null,
  entries: [{ n: 8, kind: "owner", text: "ended while away" }, { n: 9, kind: "result" }] };
for (let after = 0; after < 8; after++) reads[`/api/sessions/S-6?after=${after}`] = away;   // wherever the floor is
thread.onFrame({ type: "change", kind: "session", sid: "S-6" });
await flush();
out.storedResult = [storedBefore, log().filter((l) => l.cls.includes("pending")).length];

// -- hook v3 Task 19: a host's `answer` frame (no `by`) leaves the card; only serve's own (`by: "serve"`) hides it -----
await thread.open("S-6");
await flush();
const f6 = (kind, extra) => thread.onFrame({ type: "thread", kind, sid: "S-6", run: "r1", ...extra });
f6("card", { n: 30, prompt: { id: "h1", kind: "permission", tool: "Bash", input: { command: "ls" },
  questions: [], card_only: false, card_class: null } });
f6("answer", { n: 31, prompt_id: "h1", decision: "allow", text: "" });
const hostAnswer = find(P.cardSlot, "thread-card").length;
f6("answer", { by: "serve", n: 32, prompt_id: "h1", decision: "allow", text: "" });
out.hostAnswer = [hostAnswer, find(P.cardSlot, "thread-card").length];

// -- hook v3 Task 19: a host's error ack names its send: that bubble goes, a later send keeps its own ----------------
await thread.open("S-6");
await flush();
replies.push(["/send", 200, { queued: true, send_id: "d-first" }]);
P.field.value = "first send";
fire(P.compose, "submit");
await flush();
replies.push(["/send", 200, { queued: true, send_id: "d-second" }]);
P.field.value = "second send";
fire(P.compose, "submit");
await flush();
const twoSends = log().filter((l) => l.cls.includes("msg me")).map((l) => l.text);
const failed = { session: rec({ sid: "S-6", state: "idle" }), partial: null,
  entries: [{ n: 40, kind: "delivered", error: "host failed", send_id: "d-first" }] };
for (let after = 0; after < 45; after++) reads[`/api/sessions/S-6?after=${after}`] = failed;
thread.onFrame({ type: "change", kind: "session", sid: "S-6" });
await flush();
out.namedUnsend = { twoSends, after: log().filter((l) => l.cls.includes("msg me")).map((l) => l.text),
  field: P.field.value };

// -- final wave (Task 19 minor): the error ack beats the POST reply that names its bubble: the bubble still
// waiting on its reply goes, the text comes back, and the late 200 does not clear it -------------------------------
reads["/api/sessions/S-8"] = { session: rec({ sid: "S-8", state: "idle" }), partial: null, entries: [] };
await thread.open("S-8");
await flush();
let releaseEarly;
hold = new Promise((resolve) => { releaseEarly = resolve; });
replies.push(["/send", 200, { queued: true, send_id: "d-early" }]);
P.field.value = "early ack";
fire(P.compose, "submit");
await flush();
const early = { session: rec({ sid: "S-8", state: "idle" }), partial: null,
  entries: [{ n: 50, kind: "delivered", error: "host refused", send_id: "d-early" }] };
for (let after = 0; after < 55; after++) reads[`/api/sessions/S-8?after=${after}`] = early;
thread.onFrame({ type: "change", kind: "session", sid: "S-8" });
await flush();
const beforeReply = log().filter((l) => l.cls.includes("msg me")).map((l) => l.text);
releaseEarly();
hold = null;
await flush();
out.earlyAck = { beforeReply, after: log().filter((l) => l.cls.includes("msg me")).map((l) => l.text),
  field: P.field.value, readOnly: P.field.readOnly };

console.log(JSON.stringify(out));
process.exit(0);
