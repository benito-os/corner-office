// The one page: pick the view by ?mode= (tv | phone | desk; a small touch screen means phone), mark it on
// <html data-mode>, put that view's template into <body>, load its stylesheet, then its module.
const MODES = new Set(["tv", "phone", "desk"]);
const params = new URLSearchParams(location.search);
const asked = params.get("mode");
const mode = MODES.has(asked) ? asked
  : window.matchMedia("(pointer: coarse) and (max-width: 700px)").matches ? "phone" : "desk";
const root = document.documentElement;
root.dataset.mode = mode;
if (params.get("embed") === "tv") root.dataset.embed = "tv";
// The desk inside the TV page is always dark (C6), whatever the TV's system scheme says.
if (root.dataset.embed === "tv") root.dataset.theme = "dark";

const view = mode === "tv" ? "tv" : "desk";   // phone is the desk view with its own layout
// Plan 5b: the service worker (push, the installable shell) for the desk and phone on a secure page only; never
// the TV or the desk embedded in it. Every load registers (the page is no-store); a failure changes nothing.
if (view === "desk" && !root.dataset.embed && window.isSecureContext && "serviceWorker" in navigator) {
  try {
    navigator.serviceWorker.register("/static/sw.js", { scope: "/" }).catch(() => {});
  } catch (_) { /* no service worker: the page works as before */ }
}
// The owner's theme choice (desk.js's toggle) before any sheet loads; storage may be off (then the system
// scheme decides). Never for the TV, and the embedded desk stays dark.
if (view !== "tv" && !root.dataset.embed) {
  try {
    const theme = localStorage.getItem("dragonos_theme");
    if (theme === "dark" || theme === "light") root.dataset.theme = theme;
  } catch (_) { /* no storage: prefers-color-scheme */ }
}
if (view === "tv") {
  document.getElementById("viewport").setAttribute("content", "width=1920, initial-scale=1");
  document.title = "Dragon";
  document.body.className = "state-black";
}
// The desk and phone take the shared design tokens and card styles before their own sheet (in this order, so
// desk.css wins ties); the TV keeps tv.css alone. v0.14.4: the view's template goes into <body> only once every
// sheet has settled (no unstyled flash; index.html's inline "Loading…" shows until then), then the module loads.
const SHEETS = view === "tv" ? ["tv.css"] : ["tokens.css", "card.css", "desk.css"];
Promise.all(SHEETS.map((name) => new Promise((resolve) => {
  const sheet = document.createElement("link");
  sheet.rel = "stylesheet";
  sheet.href = `/static/${name}`;
  sheet.onload = sheet.onerror = resolve;
  document.head.append(sheet);
}))).then(() => {
  const loading = document.getElementById("boot-loading");
  if (loading && typeof loading.remove === "function") loading.remove();
  document.body.append(document.getElementById(`${view}-view`).content.cloneNode(true));
  return view === "tv" ? import("/static/tv.js") : import("/static/desk.js");
});
