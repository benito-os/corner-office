// v0.18.0: the planner (hubs spec §11). GET /api/planner lists one row per project: its status (waiting on you,
// stalled, active, paused), the server's short reason, "as of" when the deciding source last changed, and a
// Pause/Resume button (POST /api/projects/<slug>/pause; only paused is set by hand). Hidden while the planner is
// off. Every node is built with createElement and textContent: store text is never parsed as HTML.
import { ageText } from "./card.js";

export const STATUS_LABEL = {
  "waiting on you": "Waiting on you", stalled: "Stalled", active: "Active", paused: "Paused",
};
const STATUS_CLASS = { "waiting on you": "waiting", stalled: "stalled", active: "active", paused: "paused" };

function node(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = text;
  return e;
}

export const plannerOn = (view) => !!(view && view.enabled === true);

// The rows to draw ([] while the planner is off or the answer is not one).
export function plannerRows(view) {
  if (!plannerOn(view) || !Array.isArray(view.projects)) return [];
  return view.projects.filter((r) => r && typeof r === "object" && typeof r.slug === "string" && r.slug);
}

// "as of 3 d ago" ("as of now" under a minute); "" when the row has no time.
export function asOfText(iso, now = Date.now()) {
  const age = ageText(iso, now);
  if (!age) return "";
  return age === "now" ? "as of now" : `as of ${age} ago`;
}

// Fill `root` (the #planner fold): its summary, `error` (the last Pause/Resume failure) when set, then one row per
// project. `onPause(slug, paused)` runs on a Pause/Resume press; the button is disabled until it settles.
export function renderPlanner(root, view, { onPause = null, now = Date.now(), error = "" } = {}) {
  if (!root) return;
  const rows = plannerRows(view);
  root.hidden = !plannerOn(view);
  const summary = node("summary", "planner-h", "Planner");
  const note = error ? [node("p", "planner-error", String(error))] : [];
  if (note.length) note[0].setAttribute("role", "status");
  if (!rows.length) {
    root.replaceChildren(summary, ...note);
    return;
  }
  const list = node("ol", "planner-rows");
  for (const r of rows) {
    const status = typeof r.status === "string" ? r.status : "";
    const name = typeof r.name === "string" && r.name ? r.name : r.slug;
    const li = node("li", `planner-row ${STATUS_CLASS[status] || "stalled"}`);
    li.dataset.slug = r.slug;
    const main = node("span", "planner-main");
    main.append(node("span", "planner-name", name));
    if (typeof r.reason === "string" && r.reason) main.append(node("span", "planner-reason", r.reason));
    li.append(main);
    li.append(node("span", "chip planner-status", STATUS_LABEL[status] || status));
    li.append(node("span", "planner-asof", asOfText(r.as_of, now)));
    const paused = r.paused === true;
    const btn = node("button", "secondary small planner-pause", paused ? "Resume" : "Pause");
    btn.type = "button";
    btn.setAttribute("aria-label", `${paused ? "Resume" : "Pause"} ${name}`);
    btn.addEventListener("click", async () => {
      if (!onPause || btn.disabled) return;
      btn.disabled = true;
      try { await onPause(r.slug, !paused); } finally { btn.disabled = false; }
    });
    li.append(btn);
    list.append(li);
  }
  root.replaceChildren(summary, ...note, list);
}

// The Items status filter (§7: "filter by project and by actionable or not"). Actionable = a decision that needs the
// owner (needs you, not a notice); `isNotice` and `needsYou` are the page's own rules.
export const STATUS_FILTERS = [["all", "All"], ["actionable", "Actionable"], ["not", "Not actionable"]];

export function statusFilterFn(mode, { needsYou, isNotice }) {
  const actionable = (i) => needsYou(i) && !isNotice(i);
  if (mode === "actionable") return actionable;
  if (mode === "not") return (i) => !actionable(i);
  return null;
}

// Fill `root` (the #status-filter nav) with the three pills; `onPick(mode)` on a press.
export function renderStatusFilter(root, mode, onPick) {
  if (!root) return;
  root.replaceChildren(...STATUS_FILTERS.map(([value, label]) => {
    const btn = node("button", null, label);
    btn.type = "button";
    btn.setAttribute("aria-pressed", String(value === mode));
    btn.addEventListener("click", () => onPick(value));
    return btn;
  }));
}
