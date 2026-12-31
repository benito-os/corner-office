// v0.13.0 Task 18: sessions.js on the tree-shaped fake DOM: the Sessions group (pinned first, live, recent, More,
// New session, the memory line), the row facts, the Needs-you rows and their inline answers.
// Usage: node sessions_list.mjs <path to sessions.js>. Prints one JSON line.
import { pathToFileURL } from "node:url";
import { installRichDom, byClass, byTag, hasClass } from "./richdom.mjs";

installRichDom();
const S = await import(pathToFileURL(process.argv[2]).href);
const { fmtAge } = await import(new URL("./card.js", pathToFileURL(process.argv[2])).href);

const row = (o) => ({ sid: "S-1", name: "Pebble game", host: "box", folder: "pebble", mode: "auto", state: "working",
  item_id: null, last_line: "editing board.py", age: 180, waits_on_owner: false, ...o });
const view = {
  pinned: row({ sid: "S-0", name: "Dragon", last_line: "Morning brief is up.", state: "idle", folder: "" }),
  live: [row({ sid: "S-2", name: "Ops sweep", waits_on_owner: true, state: "asks", item_id: "OPS-90" }),
         row({ sid: "S-3", name: "Nova photos", host: "laptop", state: "waiting-host",
               last_line: "waiting for the laptop" }),
         row({ sid: null, item_id: "OPS-12", name: "Fix triage", state: "working" })],
  recent: [row({ sid: "S-9", name: "Old thing", state: "closed", age: 172800 })],
  more: 4, memory_line: "memory: 1 conflict kept",
};
const opened = [];
let newed = 0;
const group = S.renderSessions(view, { onOpen: (r) => opened.push(r.sid || r.item_id), onNew: () => { newed += 1; } });
const rows = byClass(group, "session-row");
const text = (n) => n.textContent;
const facts = rows.map((r) => ({
  sid: r.dataset.sid, waits: hasClass(r, "waits"), pinned: hasClass(r, "pinned"),
  name: text(byClass(r, "name")[0]), meta: text(byClass(r, "meta")[0]), last: text(byClass(r, "last")[0]),
  badge: byClass(r, "badge").map(text), age: text(byClass(r, "age")[0]), aria: r.getAttribute("aria-label"),
  dot: byClass(r, "dot")[0].className,
}));
const subs = byClass(group, "sub").map(text);
const h2 = byTag(group, "h2")[0];
rows[1].click();
rows[3].click();
byClass(group, "new-session")[0].click();
const moreBtn = byClass(group, "more-btn").map(text);

// Needs you: newest first, cards with no stamp after them in the server's order
const entries = [
  { ref: "S-4", sid: "S-4", name: "A", card: { id: "c4", kind: "record", options: ["record_all", "record_none"], title: "Record A?" } },
  { ref: "S-5", sid: "S-5", name: "B", card: { id: "c5", kind: "permission", tool: "Bash", created: "2026-11-07T08:00:00Z" } },
  { ref: "S-6", sid: "S-6", name: "C", card: { id: "c6", kind: "question", created: "2026-11-07T09:00:00Z",
    questions: [{ question: "Which port?", options: [{ label: "8080" }, { label: "9090" }] }] } },
  { ref: "S-7", sid: "S-7", name: "D", card: { id: "c7", kind: "permission", tool: "Bash", card_only: true, created: "2026-11-07T07:00:00Z" } },
  { ref: "OPS-12", item_id: "OPS-12", name: "Fix triage", card: { id: "c8", kind: "permission", tool: "Edit", created: "2026-11-07T06:00:00Z" } },
  { ref: "S-8", sid: "S-8", name: "E", card: { id: "c9", kind: "home-change", title: "Claude home changed" } },
];
const merged = S.mergeSessionNeeds(entries).map((e) => e.ref);
const answers = [];
const need = S.sessionNeedsRows(entries, { onOpen: (e) => opened.push("need:" + (e.sid || e.item_id)),
                                            onAnswer: (e, body) => answers.push([e.sid, body]) });
const needFacts = need.map((li) => ({ chips: byClass(li, "answer").map(text), q: text(byClass(li, "q")[0]),
  sid: byTag(li, "button")[0].dataset.sid }));
byClass(need[0], "answer")[0].click();   // S-6: 8080
byClass(need[4], "answer")[0].click();   // S-4: record all
byTag(need[0], "button")[0].click();
const emptyGroup = S.renderSessions({ pinned: null, live: [], recent: [], more: 0, memory_line: "" });
const stripOpened = [];
const strip = S.dragonStrip(view.pinned, { onOpen: (r) => stripOpened.push(r.sid) });
strip.click();
const stripFacts = { cls: strip.className, text: text(strip), opened: stripOpened };
// final review I-3: the Dragon host silent past the lease window: "offline" in place of the state word
const off = S.dragonStrip(view.pinned, { offline: true });
stripFacts.offline = { cls: off.className, text: text(off), aria: off.getAttribute("aria-label") };
console.log(JSON.stringify({
  stripFacts, fmt: [fmtAge(24113), fmtAge(5), fmtAge(180), fmtAge(172800), fmtAge(null)],
  facts, subs, heading: text(h2), opened, newed, moreBtn, memory: byClass(group, "memory-line").map(text),
  merged, needFacts, answers, emptyRows: byClass(emptyGroup, "session-row").length,
  emptyMemory: byClass(emptyGroup, "memory-line").length,
  hash: [S.sessionFromHash("#session=S-3"), S.sessionFromHash("#item=OPS-1"), S.sessionFromHash("#session=a b")],
}));
