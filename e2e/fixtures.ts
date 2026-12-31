import { test as base, expect, type Page, type TestInfo } from "@playwright/test";
import * as fs from "node:fs";
import { SERVER_FILE, statePath, type ServerInfo } from "./paths";

type Mode = "desk" | "phone";

function server(): ServerInfo {
  return JSON.parse(fs.readFileSync(SERVER_FILE, "utf-8")) as ServerInfo;
}

export interface Fixtures {
  mode: Mode;
  /** Console errors and uncaught page errors seen so far on `page`. */
  consoleErrors: string[];
  /** Open the page in this project's mode and wait for its first real load (items in, rows drawn). */
  openDesk: () => Promise<void>;
  /** A named test step that ends with a full-page screenshot attached to the report. */
  step: (name: string, body: () => Promise<void>) => Promise<void>;
}

export const test = base.extend<Fixtures>({
  mode: async ({}, use, testInfo) => {
    await use(testInfo.project.name === "phone" ? "phone" : "desk");
  },
  baseURL: async ({}, use) => {
    await use(server().baseURL);
  },
  // The logged-in state the global setup made: the session cookie from its one hello per device, and the
  // token in the page's localStorage slot so the page's own hello on load succeeds too.
  storageState: async ({ mode }, use) => {
    await use(statePath(mode));
  },
  consoleErrors: async ({ page }, use) => {
    const errors: string[] = [];
    page.on("console", (msg) => {
      if (msg.type() !== "error") return;
      errors.push(`console: ${msg.text()} @ ${msg.location().url}`);
    });
    page.on("pageerror", (err) => errors.push(`pageerror: ${err.message}`));
    await use(errors);
  },
  openDesk: async ({ page, mode, consoleErrors }, use) => {
    void consoleErrors;   // listen from the very first request
    await use(async () => {
      const items = page.waitForResponse((r) => new URL(r.url()).pathname === "/api/items" && r.status() === 200);
      await page.goto(`/?mode=${mode}`);
      await items;
      await expect(page.locator(".row.needs").first()).toBeVisible();
    });
  },
  step: async ({ page }, use, testInfo: TestInfo) => {
    let n = 0;
    await use(async (name, body) => {
      await base.step(name, async () => {
        await body();
        n += 1;
        await testInfo.attach(`${String(n).padStart(2, "0")} ${name}`, {
          body: await page.screenshot({ fullPage: true }),
          contentType: "image/png",
        });
      });
    });
  },
});

export { expect };

/** True when the document is no wider than the viewport (no sideways scroll). */
export async function noSidewaysScroll(page: Page): Promise<{ scrollWidth: number; bodyScrollWidth: number; innerWidth: number }> {
  return page.evaluate(() => ({
    scrollWidth: document.documentElement.scrollWidth,
    bodyScrollWidth: document.body.scrollWidth,
    innerWidth: window.innerWidth,
  }));
}
