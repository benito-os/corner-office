// v0.13.2 final wave (Task 11 minors): gateCard / gateDetails behaviour, not only their source text.
// Usage: node gate_card.mjs <path to sessions.js>. Prints one JSON line.
import { pathToFileURL } from "node:url";
import { deepText, fakeDocument } from "./fakeweb.mjs";

fakeDocument();
const S = await import(pathToFileURL(process.argv[2]).href);

const card = (input) => S.gateCard("gate:git", input);
const out = {
  served: card({ effect: "would force-update origin/main", command: "git -c x=y push -f origin main", cwd: "/w",
    verb: "push" }).title,
  // the command text never names the verb: an odd command word or no verb leaves it out
  noVerb: card({ effect: "would delete origin/feat", command: "git zz origin :feat", cwd: "/w" }).title,
  oddVerb: card({ effect: "would delete origin/feat", command: "git push", cwd: "/w", verb: "push now" }).title,
  notGate: S.gateCard("Bash", { effect: "x" }),
  noEffect: card({ command: "git push" }),
  emptyDetails: S.gateDetails({ command: "", cwd: "" }),
  details: deepText(S.gateDetails({ command: "git push", cwd: "/w" })),
  detailsOpen: Boolean(S.gateDetails({ command: "git push", cwd: "/w" }).open),
};
console.log(JSON.stringify(out));
process.exit(0);
