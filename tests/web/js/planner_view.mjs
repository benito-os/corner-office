// v0.18.0: planner.js on the tree-shaped fake DOM: hidden when off, one row per project (status label, reason, "as of",
// Pause/Resume), the status filter's pills and its rule. Usage: node planner_view.mjs <path to planner.js>.
// Prints one JSON line.
import { pathToFileURL } from "node:url";
import { installRichDom, byClass, byTag, hasClass } from "./richdom.mjs";

installRichDom();
const P = await import(pathToFileURL(process.argv[2]).href);
const root = document.createElement("details");
const out = {};
const NOW = Date.parse("2026-11-27T12:00:00Z");

P.renderPlanner(root, { enabled: false, projects: [{ slug: "a", status: "active" }] }, { now: NOW });
out.offHidden = root.hidden === true;
P.renderPlanner(root, null, { now: NOW });
out.nullHidden = root.hidden === true;
P.renderPlanner(root, { enabled: true, projects: [] }, { now: NOW });
out.emptyShown = root.hidden === false && root.children.length === 1;

const calls = [];
const view = { enabled: true, active_days: 7, projects: [
  { slug: "gamma", name: "Gamma", status: "waiting on you", reason: "1 open card", as_of: "2026-11-27T11:59:30Z",
    paused: false },
  { slug: "delta", name: "", status: "stalled", reason: "<b>no merge</b>", as_of: null, paused: false },
  { slug: "alpha", name: "Alpha", status: "active", reason: "card answered", as_of: "2026-11-24T10:00:00Z",
    paused: false },
  { slug: "beta", name: "Beta", status: "paused", reason: "paused by you", as_of: "2026-11-27T09:00:00Z",
    paused: true },
] };
P.renderPlanner(root, view, { now: NOW, onPause: async (slug, paused) => { calls.push([slug, paused]); } });
out.summary = byTag(root, "summary")[0].textContent;
out.rows = byClass(root, "planner-row").map((r) => ({
  slug: r.dataset.slug,
  cls: ["waiting", "stalled", "active", "paused"].find((c) => hasClass(r, c)),
  name: byClass(r, "planner-name")[0].textContent,
  status: byClass(r, "planner-status")[0].textContent,
  reason: (byClass(r, "planner-reason")[0] || { textContent: null }).textContent,
  asOf: byClass(r, "planner-asof")[0].textContent,
  button: byTag(r, "button")[0].textContent,
  label: byTag(r, "button")[0].getAttribute("aria-label"),
  links: byTag(r, "a").length,
}));
for (const r of byClass(root, "planner-row")) byTag(r, "button")[0].click();
await new Promise((r) => setTimeout(r, 0));
out.calls = calls;
P.renderPlanner(root, view, { now: NOW, error: "Pause failed: no" });
out.error = byClass(root, "planner-error").map((n) => [n.textContent, n.getAttribute("role")]);
P.renderPlanner(root, { enabled: true, projects: [] }, { now: NOW, error: "Resume failed: x" });
out.errorEmpty = byClass(root, "planner-error").map((n) => n.textContent);
out.asOf = [P.asOfText("2026-11-27T11:00:00Z", NOW), P.asOfText(null, NOW), P.asOfText("junk", NOW)];

const nav = document.createElement("nav");
const picked = [];
P.renderStatusFilter(nav, "actionable", (m) => picked.push(m));
out.pills = byTag(nav, "button").map((b) => [b.textContent, b.getAttribute("aria-pressed")]);
for (const b of byTag(nav, "button")) b.click();
out.picked = picked;

const items = [
  { id: "D", needs: true, notice: false }, { id: "N", needs: true, notice: true }, { id: "Q", needs: false, notice: false },
];
const rules = { needsYou: (i) => i.needs, isNotice: (i) => i.notice };
out.actionable = items.filter(P.statusFilterFn("actionable", rules)).map((i) => i.id);
out.notActionable = items.filter(P.statusFilterFn("not", rules)).map((i) => i.id);
out.allIsNull = P.statusFilterFn("all", rules) === null;
console.log(JSON.stringify(out));
