import { defineConfig } from "@playwright/test";

// One real `dragonos serve` on a scratch store (global-setup.ts) serves every test; the specs read and probe (no
// answer is committed; one phone spec sends one message into the scratch Dragon session). Base URL and the logged-in browser
// state come from the fixtures (fixtures.ts), which read what the global setup wrote.
const PHONE_UA =
  "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) " +
  "Version/17.5 Mobile/15E148 Safari/604.1";

export default defineConfig({
  testDir: "./tests",
  outputDir: "./results/artifacts",
  globalSetup: "./global-setup.ts",
  fullyParallel: true,
  // Two workers everywhere; E2E_WORKERS overrides (E2E_WORKERS=1 on a box short of memory). serve's listen backlog
  // is 64 (DeskServer.request_queue_size; the stdlib's 5 made Windows refuse page assets with two browsers). Each
  // page holds one /api/events stream and serve caps desk + phone streams at 7, reaping a closed page's stream only
  // at its next 15 s keepalive, so the suite's own closed pages can fill the cap: that 503 is not counted as a
  // console error (fixtures.ts). Two workers passed twice in a row on Windows with that rule (2026-11-11).
  workers: Number(process.env.E2E_WORKERS) || 2,
  forbidOnly: !!process.env.CI,
  retries: process.env.CI ? 1 : 0,   // CI shows a one-off as "flaky", not a red run
  timeout: 30_000,
  expect: { timeout: 10_000 },
  reporter: [
    ["list"],
    ["html", { outputFolder: "./results/report", open: "never" }],
  ],
  use: {
    headless: true,
    screenshot: "on",
    trace: "retain-on-failure",
    // The page registers a service worker on a secure origin (127.0.0.1 counts); keep every run cold.
    serviceWorkers: "block",
    colorScheme: "light",
  },
  projects: [
    {
      name: "phone",
      testMatch: /phone\.spec\.ts/,
      use: {
        browserName: "chromium",
        viewport: { width: 390, height: 844 },
        deviceScaleFactor: 3,
        isMobile: true,
        hasTouch: true,
        userAgent: PHONE_UA,
      },
    },
    {
      name: "desk",
      testMatch: /desk\.spec\.ts/,
      use: {
        browserName: "chromium",
        viewport: { width: 1280, height: 800 },
      },
    },
    {
      // v0.16.0: the TV page (the TV app is a WebView of it) at the TV's 1920 x 1080
      name: "tv",
      testMatch: /tv\.spec\.ts/,
      use: {
        browserName: "chromium",
        viewport: { width: 1920, height: 1080 },
      },
    },
  ],
});
