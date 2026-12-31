// The desk page at 1280 x 800. Structural checks only: layout invariants, never copy.
import { expect, noSidewaysScroll, test } from "../fixtures";
import { expectApart, expectTitleColumn } from "./layout";
import { runCommandFlow } from "./runcommand";

// Routes that call route.fetch() can still be mid-flight when a test ends; drop them quietly.
test.afterEach(async ({ page }) => {
  await page.unrouteAll({ behavior: "ignoreErrors" });
});

test.beforeEach(async ({ openDesk }) => {
  await openDesk();
});

test("loads without console errors", async ({ page, step, consoleErrors }) => {
  await step("first load", async () => {
    await expect(page.locator("#needs .row.needs").first()).toBeVisible();
    await expect(page.locator("html")).toHaveAttribute("data-mode", "desk");
  });
  await step("live stream open, no errors", async () => {
    await expect(page.locator(".top .status")).toBeVisible();
    expect(consoleErrors).toEqual([]);
  });
});

test("no sideways scroll at 1280", async ({ page, step }) => {
  await step("document fits the viewport", async () => {
    const m = await noSidewaysScroll(page);
    expect(m.scrollWidth).toBeLessThanOrEqual(m.innerWidth);
  });
});

test("the card-only lock renders 16 x 16", async ({ page, step }) => {
  await step("lock on a card-only needs-you row", async () => {
    const lock = page.locator("#needs .row.card-only .lock").first();
    await expect(lock).toBeVisible();
    const box = await lock.boundingBox();
    expect(box).not.toBeNull();
    expect(Math.round(box!.width)).toBe(16);
    expect(Math.round(box!.height)).toBe(16);
  });
});

test("needs-you rows keep a minmax(0, 1fr) title column", async ({ page, step }) => {
  await step("title column is wide, the long title wraps in lines", async () => {
    await expectTitleColumn(page, 0.5);
  });
});

test("header status does not run under Tick now", async ({ page, step }) => {
  await step("status and Tick now are apart", async () => {
    const tick = page.locator("#tick-now");
    await expect(tick).toBeVisible();
    await expectApart(page.locator(".top .status"), tick);
  });
});

test("a card-only needs-you row opens the confirm sheet", async ({ page, step }) => {
  await step("open the card-only row", async () => {
    await page.locator("#needs .row.card-only").first().click();
    await expect(page.locator("#panel")).toBeVisible();
  });
  await step("an option raises the confirm sheet", async () => {
    const probe = page.waitForResponse((r) => /\/api\/items\/.+\/answer$/.test(new URL(r.url()).pathname));
    await page.locator("#options .opt:not(.reply)").first().click();
    expect((await probe).status()).toBe(409);   // the probe: refused before any write
    await expect(page.locator("#confirm-panel")).toBeVisible();
    await expect(page.locator("#confirm-ok")).toBeVisible();
  });
  await step("Back closes it, nothing sent", async () => {
    await page.locator("#confirm-back").click();
    await expect(page.locator("#confirm-panel")).toBeHidden();
  });
});

// v0.13.2 hook v3 (Task 11): an item lane's gate card (tool `gate:git`, input {effect, command, cwd}) in the card
// panel's lane box; the seed is global-setup's SEED_GATE lane on the sensor-poll task.
test("a gate card shows the effect, the command under Details", async ({ page, step }) => {
  const box = page.locator("#lane-pending");
  await step("open the task whose lane waits on a gate card", async () => {
    await page.locator(".row.needs", { hasText: "sensor poll" }).first().click();
    await expect(box).toBeVisible();
    await expect(box).toContainText("would force-update origin/main");
    await expect(box.locator("button[data-decision=allow]")).toBeVisible();
  });
  await step("the command is hidden until Details is clicked", async () => {
    const cmd = box.locator("details code").first();
    await expect(box.locator("details")).not.toHaveAttribute("open", "");
    await expect(cmd).toBeHidden();
    await box.locator("details > summary").filter({ hasText: "Details" }).click();
    await expect(cmd).toBeVisible();
    await expect(cmd).toContainText("git push --force origin main");
  });
});

// v0.13.2 hook v3 (Task 18, H-R1): the desk's "Run a command" button opens the same sheet as a centred panel.
test("the Run a command sheet confirms the exact text", async ({ page, step, request }) => {
  const sid = await runCommandFlow(page, step, async () => {
    await page.locator("#run-cmd").click();
  });
  await step("the sheet closes and the record is an owner command", async () => {
    await expect(page.locator("#session-sheet")).toBeHidden();
    const rec = await (await request.get(`/api/sessions/${sid}`)).json();
    expect(rec.session.kind).toBe("owner-command");
    const m = await noSidewaysScroll(page);
    expect(m.scrollWidth).toBeLessThanOrEqual(m.innerWidth);
  });
});

test("v0.14.6: the desk shows New version · Reload for a newer build", async ({ page, step }) => {
  await page.route("**/api/status", async (route) => {
    const resp = await route.fetch();
    await route.fulfill({ response: resp, json: { ...(await resp.json()), version: "99.0.0" } });
  });
  await step("a reload of the lists reads the newer version", async () => {
    await page.evaluate(() => window.dispatchEvent(new Event("online")));
    await expect(page.locator("#update-bar")).toBeVisible();
    await expect(page.locator("#update-text")).toHaveText("New version 99.0.0");
  });
});

// v0.16.0: the desk card shows the NOVA draft beside its source picture above the question; a click zooms, Esc closes.
test("the desk card shows its images; a click zooms and Esc closes", async ({ page, step }) => {
  await step("open the NOVA card", async () => {
    await page.locator('#needs .row.needs[data-id="NOVA-r8new.kite.std"]').click();
    await expect(page.locator("#panel")).toBeVisible();
    const figs = page.locator("#panel-images .card-image");
    await expect(figs).toHaveCount(2);
    const [a, b] = [await figs.nth(0).boundingBox(), await figs.nth(1).boundingBox()];
    expect(Math.abs(a!.y - b!.y)).toBeLessThan(2);
    await expect.poll(() => page.locator("#panel-images img").nth(1)
      .evaluate((n: HTMLImageElement) => n.complete && n.naturalWidth > 0)).toBe(true);
    if (process.env.E2E_SHOTS) await page.screenshot({ path: `${process.env.E2E_SHOTS}/desk-nova-card.png` });
  });
  await step("click the draft: full screen; Esc closes it and the card stays", async () => {
    await page.locator("#panel-images .img-btn").first().click();
    await expect(page.locator("#image-zoom")).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(page.locator("#image-zoom")).toBeHidden();
    await expect(page.locator("#panel")).toBeVisible();
  });
});
