import * as path from "node:path";

// Git-ignored: the per-run server address and the logged-in browser state (cookie + token) per project.
export const AUTH_DIR = path.join(__dirname, ".auth");
export const SERVER_FILE = path.join(AUTH_DIR, "server.json");
export const statePath = (mode: "desk" | "phone") => path.join(AUTH_DIR, `${mode}.json`);

export interface ServerInfo {
  baseURL: string;
  tmp: string;
  tvToken?: string;   // v0.16.0: the TV spec opens /?mode=tv&token=<this> (the TV page hellos with its URL token)
}
