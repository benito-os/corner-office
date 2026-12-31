// v0.16.0: the TV page at 1920 x 1080 (the TV app is a WebView of this page): the NOVA card's images fill the
// dragon's place as large paper tiles, Draft beside Source, with their captions.
import * as fs from "node:fs";
import { expect, test } from "../fixtures";
import { SERVER_FILE, type ServerInfo } from "../paths";

test("the TV shows a card's images large, side by side", async ({ page, step }) => {
  const info = JSON.parse(fs.readFileSync(SERVER_FILE, "utf-8")) as ServerInfo;
  await step("open the TV page", async () => {
    await page.goto(`/?mode=tv&token=${encodeURIComponent(info.tvToken || "")}`);
    await expect(page.locator("#fit")).toBeVisible();
  });
  await step("step the remote to the NOVA card", async () => {
    await expect.poll(async () => (await page.locator("#title").textContent()) || "", { timeout: 15_000 })
      .not.toBe("");
    for (let n = 0; n < 30; n += 1) {
      if (((await page.locator("#title").textContent()) || "").includes("kite")) break;
      await page.evaluate(() => fetch("/api/control", { method: "POST", headers: { "Content-Type": "application/json" },
                                                        body: JSON.stringify({ action: "next" }) }));
      await page.waitForTimeout(150);   // the next question frame arrives on the stream
    }
    await expect(page.locator("#title")).toContainText("kite");
  });
  await step("two large tiles, Draft then Source, loaded", async () => {
    const figs = page.locator("#tv-images .card-image");
    await expect(figs).toHaveCount(2);
    await expect(page.locator("#tv-images figcaption").first()).toContainText("Draft");
    await expect(page.locator("#tv-images figcaption").nth(1)).toContainText("Source");
    const imgs = page.locator("#tv-images img");
    for (const i of [0, 1]) {
      await expect.poll(() => imgs.nth(i).evaluate((n: HTMLImageElement) => n.complete && n.naturalWidth > 0)).toBe(true);
    }
    const [a, b] = [await figs.nth(0).boundingBox(), await figs.nth(1).boundingBox()];
    expect(Math.abs(a!.y - b!.y)).toBeLessThan(2);
    expect(b!.x).toBeGreaterThan(a!.x);
    if (process.env.E2E_SHOTS) await page.screenshot({ path: `${process.env.E2E_SHOTS}/tv-nova-card.png` });
  });
});
