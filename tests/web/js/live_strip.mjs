// v0.14.0: live.js on the tree-shaped fake DOM: hidden when off or empty, the row facts, the Open link only for a
// claude.ai/code URL. Usage: node live_strip.mjs <path to live.js>. Prints one JSON line.
import { pathToFileURL } from "node:url";
import { installRichDom, byClass, byTag, hasClass } from "./richdom.mjs";

installRichDom();
const L = await import(pathToFileURL(process.argv[2]).href);
const root = document.createElement("section");
const out = {};

L.renderLive(root, { enabled: false, sessions: [{ host: "box", session_id: "a", status: "running" }] });
out.offHidden = root.hidden === true && root.children.length === 0;
L.renderLive(root, { enabled: true, sessions: [] });
out.emptyHidden = root.hidden === true;
L.renderLive(root, null);
out.nullHidden = root.hidden === true;

L.renderLive(root, { enabled: true, sessions: [
  { host: "laptop", session_id: "S1", project: "DragonOS", title: "live strip", status: "needs you", age_s: 30,
    url: "https://claude.ai/code/session_1" },
  { host: "box", session_id: "S2", project: "garden-ops", title: "", status: "idle", age_s: 7200,
    url: "javascript:alert(1)" },
] });
out.shown = root.hidden === false;
out.heading = byTag(root, "h2")[0].textContent;
out.rows = byClass(root, "live-row").map((r) => ({
  needs: hasClass(r, "needs"), idle: hasClass(r, "idle"),
  host: byClass(r, "live-host")[0].textContent, project: byClass(r, "live-project")[0].textContent,
  status: byClass(r, "live-status")[0].textContent, age: byClass(r, "live-age")[0].textContent,
  links: byTag(r, "a").map((a) => ({ href: a.href, target: a.target, rel: a.rel, text: a.textContent })),
  buttons: byTag(r, "button").length,
}));
console.log(JSON.stringify(out));
