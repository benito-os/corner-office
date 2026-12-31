// v0.14.0: the live-session strip (read-only). GET /api/live-sessions lists the Claude Code sessions the hook
// reported (host, project, status, age, an Open link when the session has a claude.ai/code URL). The strip is hidden
// unless the desk has it enabled AND at least one session is listed. It polls every 30 s, only while it is enabled
// and the page is visible; a disabled answer stops the polling until the page is shown again. No buttons: the one
// link opens the session's own page in a new tab.
import { fmtAge } from "./card.js";

export const LIVE_POLL_MS = 30000;
const HOSTS = { box: "box", laptop: "laptop" };   // anything else shows as its own short word

function node(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = text;
  return e;
}

// Only a claude.ai/code link is ever drawn (the server keeps nothing else; this checks again).
export function safeUrl(url) {
  return typeof url === "string" && url.startsWith("https://claude.ai/code/") ? url : null;
}

// The rows to draw, or [] when the strip should stay hidden.
export function liveRows(view) {
  if (!view || view.enabled !== true || !Array.isArray(view.sessions)) return [];
  return view.sessions.filter((s) => s && typeof s === "object");
}

function statusClass(status) {
  if (status === "needs you") return "needs";
  if (status === "running") return "running";
  return "idle";
}

export function renderLive(root, view, extra = 0) {
  const rows = liveRows(view);
  root.replaceChildren();
  root.hidden = rows.length === 0;
  if (!rows.length) return;
  const head = node("h2", "live-h", "Live sessions ");
  head.append(node("span", "n", String(rows.length)));
  const list = node("ol", "live-rows");
  for (const s of rows) {
    const url = safeUrl(s.url);
    const li = node("li", `live-row ${statusClass(s.status)}${url ? " link" : " nolink"}`);
    const host = typeof s.host === "string" ? s.host : "";
    li.append(node("span", "chip live-host", HOSTS[host] || host));
    const main = node("span", "live-main");
    main.append(node("span", "live-project", s.project || s.title || s.session_id || "session"));
    if (s.project && s.title) main.append(node("span", "live-title", s.title));
    li.append(main);
    li.append(node("span", "live-status", typeof s.status === "string" ? s.status : ""));
    li.append(node("span", "live-age", fmtAge(typeof s.age_s === "number" ? s.age_s + extra : s.age_s)));
    if (url) {
      const a = node("a", "live-open", "\u203a");   // 0.14.5: the link covers the whole row (desk.css)
      a.href = url;
      a.target = "_blank";
      a.rel = "noopener noreferrer";
      a.setAttribute("aria-label", `Open ${s.project || "session"} on claude.ai`);
      li.append(a);
    }
    list.append(li);
  }
  root.append(head, list);
}

// Start the strip on `root` (the #live-strip section). `getJSON` is the page's GET (re-hello on 401).
export function startLiveStrip(root, getJSON, { pollMs = LIVE_POLL_MS, onView = null } = {}) {
  if (!root) return null;
  let timer = null;
  let enabled = true;   // until the first answer says otherwise

  const visible = () => !globalThis.document || document.visibilityState !== "hidden";
  const stop = () => { if (timer !== null) { clearTimeout(timer); timer = null; } };
  const schedule = () => {
    stop();
    if (enabled && visible()) timer = setTimeout(tick, pollMs);
  };
  async function tick() {
    timer = null;
    try {
      const view = await getJSON("/api/live-sessions");
      enabled = !!(view && view.enabled === true);
      renderLive(root, view);
      if (onView) onView(view, Date.now());
    } catch (_) {
      if (onView) onView(null, 0);   // 0.14.5: a failed read is said, not hidden
      /* a failed read keeps the last rows; the next poll tries again */
    }
    schedule();
  }
  try {
    document.addEventListener("visibilitychange", () => {
      if (visible()) { enabled = true; tick(); } else stop();
    });
  } catch (_) { /* no page events here: one read only */ }
  tick();
  // v0.14.5: the live pill's refresh reads now (the pending poll goes; the read schedules the next)
  return { refresh: () => { stop(); enabled = true; return tick(); } };
}
