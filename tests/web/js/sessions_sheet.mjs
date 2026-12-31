// v0.13.0 Task 19: the new-session sheet (sessions.js newSessionSheet) and the task mode chip (taskModeChips).
// Box + auto by default; bypass only on the box; the laptop's state line; folders (New folder…, projects, recent);
// the live-folder warning; the sync line; Start posts /api/sessions and opens the thread, never /send. The task
// chip offers ask and auto only and posts /api/items/<id>/mode.
// Usage: node sessions_sheet.mjs <path to sessions.js>. Prints one JSON line.
import { pathToFileURL } from "node:url";
import { deepText, fakeDocument, fire, settle, walk } from "./fakeweb.mjs";

fakeDocument();
const S = await import(pathToFileURL(process.argv[2]).href);

const hasClass = (n, c) => String(n.className || "").split(/\s+/).includes(c);
const find = (root, c) => walk(root).filter((n) => hasClass(n, c));
const byText = (root, tag, text) => walk(root).find((n) => n.tagName === tag && deepText(n) === text);
const flush = async () => { for (let i = 0; i < 8; i++) await settle(); };
const pressed = (n) => n && n.attrs["aria-pressed"] === "true";

const posts = [];
let answer = { status: 201, data: { sid: "S-9", state: "starting" } };
const post = async (path, body) => { posts.push([path, body]); return answer; };
const started = [];
let cancelled = 0;
const lastPull = new Date(2026, 10, 7, 6, 40).toISOString();
const laptopPull = new Date(2026, 10, 7, 21, 5).toISOString();
// harden Task 12 (K-1) conversion: the last pull is the host's (status.hosts.<role>.last_pull), never the session
// list's: the old sessions.last_pull read went (the decoy below must not show).
const ctx = {
  status: { hosts: { box: { connected: true, free: "1.1 GB", last_pull: lastPull },
                     laptop: { connected: false, last_pull: laptopPull } } },
  projects: [{ slug: "dragonos", name: "DragonOS", paths: {} },
             { slug: "garden-ops", name: "garden-ops", paths: { laptop: "C:/work/garden-ops" } }],
  sessions: { pinned: null, last_pull: new Date(2026, 10, 7, 8, 0).toISOString(), recent: [
    { sid: "S-3", name: "Old fix", host: "box", folder: "nova", state: "closed" }],
    live: [{ sid: "S-2", name: "Pebble game", host: "box", folder: "_new/pebble-run", state: "working" },
           { sid: null, name: "Lane", host: "box", folder: "/srv/lanes/OPS-1", item_id: "OPS-1", state: "working" }] },
};
const sheet = S.newSessionSheet(ctx, { post, onStarted: (sid, opts) => started.push([sid, opts]),
  onCancel: () => { cancelled += 1; } });
const where = () => find(sheet, "where-opt").map((n) => ({ text: deepText(n), label: n.attrs["aria-label"], on: pressed(n) }));
const modes = () => find(sheet, "mode-chip").map((n) => ({ text: deepText(n), on: pressed(n) }));
const folders = () => find(sheet, "folder-chip").map((n) => ({ text: deepText(n), on: pressed(n) }));
const out = {};
out.first = { where: where(), modes: modes(), folders: folders(), sync: deepText(find(sheet, "sync-line")[0]),
  start: byText(sheet, "BUTTON", "Start").disabled };

out.firstName = walk(sheet).find((n) => n.tagName === "INPUT" && hasClass(n, "session-name")).value;
out.firstWarn = deepText(find(sheet, "live-warn")[0]);

// a new folder: choose New folder…, type its name; the name follows; the live session there is named
fire(find(sheet, "folder-chip").find((n) => deepText(n) === "New folder…"), "click");
out.newFirst = { start: byText(sheet, "BUTTON", "Start").disabled, why: deepText(find(sheet, "result")[0]) };
const newName = walk(sheet).find((n) => n.tagName === "INPUT" && hasClass(n, "new-folder"));
newName.value = "pebble-run";
fire(newName, "input");
const nameField = walk(sheet).find((n) => n.tagName === "INPUT" && hasClass(n, "session-name"));
out.newFolder = { name: nameField.value, warn: deepText(find(sheet, "live-warn")[0]),
  start: byText(sheet, "BUTTON", "Start").disabled };

// the laptop: no bypass; projects with a laptop path and the laptop's recent folders only
fire(find(sheet, "mode-chip").find((n) => deepText(n) === "bypass"), "click");
const bypassOnBox = modes().find((m) => m.text === "bypass").on;
fire(find(sheet, "where-opt")[1], "click");
out.laptop = { where: where(), modes: modes(), folders: folders(), bypassOnBox,
  sync: deepText(find(sheet, "sync-line")[0]) };

// back to the box, a project folder, Start
fire(find(sheet, "where-opt")[0], "click");
out.boxAgain = { sync: deepText(find(sheet, "sync-line")[0]) };
fire(find(sheet, "folder-chip").find((n) => deepText(n) === "DragonOS"), "click");
out.project = { name: nameField.value, warn: deepText(find(sheet, "live-warn")[0]) };
nameField.value = "Icon pass";
fire(nameField, "input");
fire(find(sheet, "folder-chip").find((n) => deepText(n) === "nova"), "click");
out.project.kept = nameField.value;
fire(byText(sheet, "BUTTON", "Start"), "click");
await flush();
out.start = { posts: posts.slice(), started };

// a refused start says why and stays open
answer = { status: 400, data: { error: "folder not found" } };
posts.length = 0;
fire(byText(sheet, "BUTTON", "Start"), "click");
await flush();
out.refused = { result: deepText(find(sheet, "result")[0]), started: started.length };
fire(byText(sheet, "BUTTON", "Cancel"), "click");
out.cancelled = cancelled;

// H7: the host that is up is the default (box down + laptop awake -> laptop); a down host's meta is flagged
const down = S.newSessionSheet({ status: { hosts: { box: { connected: false }, laptop: { connected: true } } },
  projects: ctx.projects, sessions: ctx.sessions }, { post });
out.down = { where: find(down, "where-opt").map((n) => ({ text: deepText(n), on: pressed(n), down: hasClass(n, "down") })),
  folders: find(down, "folder-chip").map((n) => ({ text: deepText(n), on: pressed(n) })) };
// both down: back to the box
const both = S.newSessionSheet({ status: { hosts: { box: { connected: false }, laptop: { connected: false } } },
  projects: [], sessions: null }, { post });
out.both = find(both, "where-opt").map((n) => pressed(n));
// no recent folder on the host: the first project; none at all: New folder… and Start says why
out.firstProject = find(S.newSessionSheet({ status: { hosts: { box: { connected: true } } },
  projects: ctx.projects, sessions: null }, { post }), "folder-chip").map((n) => [deepText(n), pressed(n)]);
const empty = S.newSessionSheet({ status: { hosts: {} }, projects: [], sessions: null }, { post });
out.empty = { start: byText(empty, "BUTTON", "Start").disabled, why: deepText(find(empty, "result")[0]),
  folders: find(empty, "folder-chip").map(deepText) };
// a focused field scrolls into view
let scrolled = 0;
for (const fn of (sheet.listeners && sheet.listeners.focusin) || []) fn({ target: { scrollIntoView: () => { scrolled += 1; } } });
out.scrolled = scrolled;

// no laptop host and no figures: the plain lines
const bare = S.newSessionSheet({ status: { hosts: {} }, projects: [], sessions: null }, { post });
out.bare = { where: find(bare, "where-opt").map((n) => n.attrs["aria-label"]), sync: deepText(find(bare, "sync-line")[0]) };
// a bad time is no time
const badPull = S.newSessionSheet({ status: { hosts: { box: { connected: true, last_pull: "soon" } } }, projects: [],
  sessions: null }, { post });
out.badPull = deepText(find(badPull, "sync-line")[0]);

// -- the task mode chip ---------------------------------------------------------------------------------------
posts.length = 0;
answer = { status: 200, data: { lane_mode: "auto" } };
const set = [];
const chips = S.taskModeChips({ id: "OPS-1", extra: {} }, { post, onSet: (m) => set.push(m) });
const tchips = () => find(chips, "chip").map((n) => ({ text: deepText(n), on: pressed(n) }));
out.task = { first: tchips() };
fire(byText(chips, "BUTTON", "auto"), "click");
await flush();
out.task.posts = posts.slice();
out.task.after = tchips();
out.task.set = set;
out.task.preset = find(S.taskModeChips({ id: "OPS-2", extra: { lane_mode: "auto" } }, { post }), "chip")
  .map((n) => ({ text: deepText(n), on: pressed(n) }));

console.log(JSON.stringify(out));
process.exit(0);
