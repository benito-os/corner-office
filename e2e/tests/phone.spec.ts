// The phone page at 390 x 844 (touch, mobile UA). Structural checks: layout invariants and stable hooks
// (classes, attributes, API fields), not copy; the sessions UI (glance bar Dragon button, pending row) included.
import { expect, noSidewaysScroll, test } from "../fixtures";
import { expectTitleColumn } from "./layout";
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
    await expect(page.locator("html")).toHaveAttribute("data-mode", "phone");
    await expect(page.locator("#phone-list .row.needs").first()).toBeVisible();
  });
  await step("no errors", async () => {
    expect(consoleErrors).toEqual([]);
  });
});

test("no sideways scroll at 390", async ({ page, step }) => {
  await step("document fits the viewport", async () => {
    const m = await noSidewaysScroll(page);
    expect(m.scrollWidth).toBeLessThanOrEqual(m.innerWidth);
    expect(m.bodyScrollWidth).toBeLessThanOrEqual(m.innerWidth);
  });
});

test("project filter buttons stay inside 390", async ({ page, step }) => {
  await step("the filter has a button per project", async () => {
    await expect(page.locator("#filter button").nth(4)).toBeAttached();   // all + 4 sample projects
  });
  await step("the filter box ends at the viewport, body width unchanged", async () => {
    const m = await page.evaluate(() => ({
      right: document.getElementById("filter")!.getBoundingClientRect().right,
      bodyScrollWidth: document.body.scrollWidth,
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(m.right).toBeLessThanOrEqual(m.innerWidth + 0.5);
    expect(m.bodyScrollWidth).toBeLessThanOrEqual(m.innerWidth);
    expect(m.scrollWidth).toBeLessThanOrEqual(m.innerWidth);
  });
});

test("needs-you tiles keep a minmax(0, 1fr) title column", async ({ page, step }) => {
  await step("title column is wide, the long title stays in its lines", async () => {
    await expectTitleColumn(page, 0.45);
  });
});

test("the New session sheet opens and closes", async ({ page, step }) => {
  const add = page.locator(".sessions-group .new-session");
  const sheet = page.locator("#session-sheet");
  await step("Sessions group is there", async () => {
    await expect(add).toBeVisible();
    await expect(sheet).toBeHidden();
  });
  await step("the sheet opens", async () => {
    await add.click();
    await expect(sheet).toBeVisible();
    await expect(sheet.getByRole("dialog")).toBeVisible();
    const m = await noSidewaysScroll(page);
    expect(m.scrollWidth).toBeLessThanOrEqual(m.innerWidth);
  });
  await step("Cancel closes it, nothing started", async () => {
    await sheet.locator(".acts button.secondary").click();
    await expect(sheet).toBeHidden();
  });
});

test("a card-only needs-you row opens the confirm sheet", async ({ page, step }) => {
  await step("tap the card-only tile", async () => {
    await page.locator("#phone-list .row.needs.card-only").first().click();
    await expect(page.locator("#card-screen")).toBeVisible();
    await expect(page.locator("#panel")).toBeVisible();
  });
  await step("an option raises the confirm sheet", async () => {
    const probe = page.waitForResponse((r) => /\/api\/items\/.+\/answer$/.test(new URL(r.url()).pathname));
    await page.locator("#options .opt:not(.reply)").first().click();
    expect((await probe).status()).toBe(409);   // the probe: refused before any write
    await expect(page.locator("#confirm-panel")).toBeVisible();
    const m = await noSidewaysScroll(page);
    expect(m.scrollWidth).toBeLessThanOrEqual(m.innerWidth);
  });
  await step("Back closes it, nothing sent", async () => {
    await page.locator("#confirm-back").click();
    await expect(page.locator("#confirm-panel")).toBeHidden();
  });
});

// a tap on the confirm sheet's scrim is Back, and the scrim covers the card and its dock
test("the confirm scrim covers the card and a tap on it closes the sheet", async ({ page, step }) => {
  await step("raise the confirm sheet", async () => {
    await page.locator("#phone-list .row.needs.card-only").first().click();
    await page.locator("#options .opt:not(.reply)").first().click();
    await expect(page.locator("#confirm-panel")).toBeVisible();
    await expect(page.locator("#confirm-scrim")).toBeVisible();
  });
  await step("the scrim is on top of the dock, the sheet on top of the scrim", async () => {
    const top = await page.evaluate(() => {
      const at = (el: Element) => {
        const r = el.getBoundingClientRect();
        const t = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
        return t ? t.id || String(t.className) : "";
      };
      return { answer: at(document.getElementById("answer-btn")!), title: at(document.querySelector(".card-q")!),
        ok: at(document.getElementById("confirm-ok")!) };
    });
    expect(top.title).toBe("confirm-scrim");
    expect(top.answer).not.toBe("answer-btn");   // the scrim or the sheet itself covers the dock
    expect(top.ok).toBe("confirm-ok");
  });
  await step("a tap on the scrim closes the sheet", async () => {
    await page.mouse.click(195, 120);
    await expect(page.locator("#confirm-panel")).toBeHidden();
    await expect(page.locator("#confirm-scrim")).toBeHidden();
  });
});

// the day palette's 2 px hematite edge on the honey actions is drawn (computed style), and night has none
test("the honey actions carry the day edge, none at night", async ({ page, step }) => {
  const shadow = () => page.locator("#list-talk").evaluate((n) => getComputedStyle(n).boxShadow);
  await step("day: an inset 2 px hematite edge on Talk", async () => {
    const s = await shadow();
    expect(s).toContain("rgb(142, 42, 46)");
    expect(s).toContain("2px inset");
  });
  await step("night: no hematite", async () => {
    await page.emulateMedia({ colorScheme: "dark" });
    expect(await shadow()).not.toContain("rgb(142, 42, 46)");
  });
});

// v0.13.1 (H7): serve makes the pinned Dragon session on start (ensure_dragon, host box), so a fresh scratch store
// has it; no Dragon host polls this scratch serve. v0.14.5: the Dragon is a button on the glance bar (#glance, above
// the list), drawn only when /api/sessions has a pinned row.
const strip = (page: import("@playwright/test").Page) => page.locator("#glance button.gl-dragon");

test("the glance bar: the Dragon button and the Sessions panel sit above the needs-you band", async ({ page, step, request }) => {
  await step("the API has the pinned Dragon and its liveness", async () => {
    const sessions = await (await request.get("/api/sessions")).json();
    expect(sessions.pinned).toBeTruthy();
    expect(sessions.pinned.name).toBe("Dragon");
    const status = await (await request.get("/api/status")).json();
    expect(typeof status.dragon.offline).toBe("boolean");
    expect(status.dragon.polled_s).toBeNull();   // no Dragon host has polled this scratch serve
  });
  await step("the Dragon button names the state, sits above the band and fits 390", async () => {
    await expect(strip(page)).toBeVisible();
    await expect(strip(page).locator(".gl-name")).toHaveText("Dragon");
    const s = await strip(page).evaluate((n) => ({
      offline: n.classList.contains("offline"), state: n.querySelector(".gl-state")!.textContent || "" }));
    expect(s.state.split(" ")[0]).toBe(s.offline ? "offline" : "idle");
    await expect(page.locator("#phone-list > .needs-band")).toBeVisible();
    const a = await strip(page).boundingBox();
    const b = await page.locator("#phone-list > .needs-band").boundingBox();
    expect(a!.y + a!.height).toBeLessThanOrEqual(b!.y + 0.5);
    expect(a!.height).toBeGreaterThanOrEqual(44);
    expect(a!.x + a!.width).toBeLessThanOrEqual(390 + 0.5);
    // the old top blocks are gone from the phone
    await expect(page.locator("#brief-strip")).toBeHidden();
    await expect(page.locator("#phone-status")).toBeHidden();
  });
  await step("Sessions opens the panel: hosts and today, wrapped; a second tap closes it", async () => {
    const sess = page.locator("#glance button.gl-sessions");
    await expect(sess).toHaveAttribute("aria-expanded", "false");
    await sess.click();
    await expect(page.locator("#glance-panel")).toBeVisible();
    await expect(page.locator("#glance-hosts")).toContainText("orchestrator");
    await expect(page.locator("#glance-today")).toContainText("Today:");
    await expect(page.locator("#glance button.gl-sessions")).toHaveAttribute("aria-expanded", "true");
    const m = await noSidewaysScroll(page);
    expect(m.scrollWidth).toBeLessThanOrEqual(m.innerWidth);
    await page.locator("#glance button.gl-sessions").click();
    await expect(page.locator("#glance-panel")).toBeHidden();
  });
  await step("the foot line names the build", async () => {
    const status = await (await request.get("/api/status")).json();
    await expect(page.locator("#foot-status")).toContainText(`DragonOS ${status.version}`);
  });
});

test("a sent message shows the pending row before any host reply", async ({ page, step }) => {
  // The one spec that writes: one owner message into the scratch Dragon session. It is queued for a box host that
  // never polls, so the client-side pending row (sessions.js showPending) is all the thread can show.
  const thread = page.locator("#thread-screen");
  const pendingRow = thread.locator(".thread-log li.note.pending");
  await step("tap the strip: Dragon's thread opens, nothing pending", async () => {
    await strip(page).click();
    await expect(thread).toBeVisible();
    await expect(thread.locator("textarea.field")).toBeVisible();
    await expect(pendingRow).toHaveCount(0);
  });
  await step("Send: the pending row is drawn, and stays with no host", async () => {
    await thread.locator("textarea.field").fill("e2e: pending row check");
    const sent = page.waitForResponse((r) => /\/api\/sessions\/[^/]+\/send$/.test(new URL(r.url()).pathname));
    await thread.locator("form.thread-compose button.send").click();
    await expect(pendingRow).toBeVisible();
    await expect(pendingRow).toHaveAttribute("role", "status");
    const r = await sent;
    expect(r.status()).toBe(200);
    expect((await r.json()).queued).toBe(true);   // queued for the box host: no reply frame will come
    await expect(pendingRow).toHaveText("starting…");
    await expect(thread.locator("textarea.field")).toHaveValue("");
  });
});

test("the session compose box carries enterkeyhint=send", async ({ page, step }) => {
  await step("open Dragon's thread", async () => {
    await strip(page).click();
    await expect(page.locator("#thread-screen")).toBeVisible();
  });
  await step("the field asks the phone keyboard for a Send key", async () => {
    const field = page.locator("#thread-screen form.thread-compose textarea.field");
    await expect(field).toBeVisible();
    await expect(field).toHaveAttribute("enterkeyhint", "send");
    await expect(page.locator("#thread-screen form.thread-compose button.send")).toHaveAttribute("type", "submit");
  });
});

// v0.13.2 hook v3 (Task 11): a gate card (tool `gate:git`, input {effect, command, cwd}) titles itself with the
// effect and keeps the command in a closed Details; the seed is global-setup's SEED_GATE session.
test("a gate card shows the effect, the command under Details", async ({ page, step, request }) => {
  let sid = "";
  await step("the API lists the seeded gate session as waiting", async () => {
    const needs = await (await request.get("/api/sessions?needs=owner")).json();
    const rows = needs as Array<{ sid: string; card?: { tool?: string } }>;
    const hit = rows.find((r) => r.card && r.card.tool === "gate:git");
    expect(hit).toBeTruthy();
    sid = hit!.sid;
  });
  const card = page.locator("#thread-screen .thread-card");
  await step("open its thread: the effect is in the card title", async () => {
    await page.evaluate((s) => { location.hash = `#session=${s}`; }, sid);
    await expect(card).toBeVisible();
    await expect(card).toContainText("would force-update origin/main");
    await expect(card.locator("button", { hasText: "Allow" })).toBeVisible();
  });
  await step("the command is hidden until Details is clicked", async () => {
    const cmd = card.locator("details code").first();
    await expect(card.locator("details")).not.toHaveAttribute("open", "");
    await expect(cmd).toBeHidden();
    await card.locator("details > summary").filter({ hasText: "Details" }).click();
    await expect(cmd).toBeVisible();
    await expect(cmd).toContainText("git push --force origin main");
  });
});

// v0.13.2 hook v3 (Task 18, H-R1): "Run a command" sits beside "New session" (global-setup configures a laptop lane
// host and sessions.laptop_root); the confirm sheet shows serve's exact text. This spec writes one owner-command
// record into the scratch store (queued for a laptop that never polls here).
test("the Run a command sheet confirms the exact text", async ({ page, step, request }) => {
  const sid = await runCommandFlow(page, step, async () => {
    await expect(page.locator(".sessions-group .new-session")).toBeVisible();
    await page.locator(".sessions-group .run-command").click();
  });
  await step("the sheet closes and the record's thread opens", async () => {
    await expect(page.locator("#session-sheet")).toBeHidden();
    await expect(page.locator("#thread-screen")).toBeVisible();
    const rec = await (await request.get(`/api/sessions/${sid}`)).json();
    expect(rec.session.kind).toBe("owner-command");
    expect(rec.session.end_cards).toHaveLength(1);
    const m = await noSidewaysScroll(page);
    expect(m.scrollWidth).toBeLessThanOrEqual(m.innerWidth);
  });
  // v0.14.4: the system Back leaves the thread for the list, and the new session row (its meta carries the long
  // laptop folder path) never pushes the list sideways (a .row:not(.needs) nowrap rule did before)
  await step("Back to the list: no sideways scroll with the session row", async () => {
    await page.goBack();
    await expect(page.locator("#list-screen")).toBeVisible();
    await expect(page.locator(`#phone-list .session-row[data-sid="${sid}"]`)).toBeVisible();
    const m = await noSidewaysScroll(page);
    expect(m.scrollWidth).toBeLessThanOrEqual(m.innerWidth);
    expect(m.bodyScrollWidth).toBeLessThanOrEqual(m.innerWidth);
  });
});

// v0.13.2 hook v3 (Task 19): a host's error ack names its send (`send_id`); the page takes that bubble back, not the
// last one. Two real sends to Dragon's thread (queued for a box host that never polls here); the ack is a stored
// entry the page reads on a change frame, so the spec stands in for the host: a controllable EventSource and one
// altered thread read.
test("an unsent message removes its own bubble, not the last one", async ({ page, step, openDesk }) => {
  await page.addInitScript(() => {
    class FakeEventSource {
      onopen: (() => void) | null = null;
      onmessage: ((e: { data: string }) => void) | null = null;
      onerror: (() => void) | null = null;
      readyState = 1;
      constructor() {
        (window as unknown as { __sse: (f: unknown) => void }).__sse = (f) => {
          if (this.onmessage) this.onmessage({ data: JSON.stringify(f) });
        };
        setTimeout(() => { if (this.onopen) this.onopen(); }, 0);
      }
      close() { this.readyState = 2; }
    }
    (window as unknown as { EventSource: unknown }).EventSource = FakeEventSource;
  });
  await openDesk();   // the beforeEach page loaded before the init script: load again with the fake stream
  const thread = page.locator("#thread-screen");
  const mine = thread.locator(".thread-log li.msg.me");
  const field = thread.locator("textarea.field");
  const sendIds: string[] = [];
  let sid = "";
  let failFirst = false;
  await page.route(/\/api\/sessions\/[^/?]+\?after=/, async (route) => {
    const real = await route.fetch();
    const body = await real.json();
    if (failFirst) {
      const top = Math.max(0, ...(body.entries as Array<{ n?: number }>).map((e) => Number(e.n) || 0));
      body.entries = [...body.entries, { n: top + 1, kind: "delivered", error: "host failed", send_id: sendIds[0] }];
    }
    await route.fulfill({ response: real, json: body });
  });
  await step("open Dragon's thread", async () => {
    await strip(page).click();
    await expect(thread).toBeVisible();
    await expect(field).toBeVisible();
  });
  for (const text of ["e2e: first send", "e2e: second send"]) {
    await step(`send "${text}": its bubble is drawn and the POST names its send_id`, async () => {
      await field.fill(text);
      const sent = page.waitForResponse((r) => /\/api\/sessions\/[^/]+\/send$/.test(new URL(r.url()).pathname));
      await thread.locator("form.thread-compose button.send").click();
      const r = await sent;
      expect(r.status()).toBe(200);
      const data = await r.json();
      expect(typeof data.send_id).toBe("string");
      sendIds.push(data.send_id);
      sid = new URL(r.url()).pathname.split("/")[3];
      await expect(field).toHaveValue("");
    });
  }
  await step("the host acks the first send with an error: that bubble goes, the second stays", async () => {
    await expect(mine.filter({ hasText: "e2e: first send" })).toHaveCount(1);
    await expect(mine.filter({ hasText: "e2e: second send" })).toHaveCount(1);
    failFirst = true;
    await page.evaluate((s) => (window as unknown as { __sse: (f: unknown) => void }).__sse(
      { type: "change", kind: "session", key: s, sid: s }), sid);
    await expect(mine.filter({ hasText: "e2e: first send" })).toHaveCount(0);
    await expect(mine.filter({ hasText: "e2e: second send" })).toHaveCount(1);
    await expect(field).toHaveValue("e2e: first send");
  });
});

// -- v0.14.4: the phone behaves like an app around the page (history, slow or missing network, offline) ----------
// WS-1 (weather-station) is a plain needs-you row: no card-only word, so an option and Answer send one POST.
const row = (page: import("@playwright/test").Page, id: string) =>
  page.locator(`#phone-list .row.needs[data-id^="${id}"]`).first();

test("the system Back from a card or the brief returns to the list, not out of the app", async ({ page, step }) => {
  const start = page.url();
  let y = 0;
  await step("scroll the list a little, open a card", async () => {
    await page.evaluate(() => window.scrollTo(0, 120));
    // v0.16.0: the seeded NOVA card lengthens the list; the click's own scroll-into-view must not move the page
    // after y is read, so the row is brought into view first
    await row(page, "WS-1").evaluate((n) => n.scrollIntoView({ block: "center" }));   // clear of the sticky dock
    y = await page.evaluate(() => window.scrollY);
    expect(y).toBeGreaterThan(0);
    await row(page, "WS-1").click();
    await expect(page.locator("#card-screen")).toBeVisible();
    await expect(page.locator("#list-screen")).toBeHidden();
  });
  await step("Back shows the list where it was", async () => {
    await page.goBack();
    await expect(page.locator("#list-screen")).toBeVisible();
    await expect(page.locator("#card-screen")).toBeHidden();
    expect(page.url()).toBe(start);
    await expect.poll(() => page.evaluate(() => window.scrollY)).toBe(y);
  });
  await step("the in-app Back pops the same entry: a second card, then the system Back, still lands on the list", async () => {
    await row(page, "WS-1").click();
    await page.locator("#card-back").click();
    await expect(page.locator("#list-screen")).toBeVisible();
    await row(page, "WS-1").click();
    await expect(page.locator("#card-screen")).toBeVisible();
    await page.goBack();
    await expect(page.locator("#list-screen")).toBeVisible();
    expect(page.url()).toBe(start);
  });
  await step("the brief too", async () => {
    await page.locator("#brief-link").click();
    await expect(page.locator("#brief-screen")).toBeVisible();
    await page.goBack();
    await expect(page.locator("#list-screen")).toBeVisible();
    expect(page.url()).toBe(start);
  });
});

test("a push link #item=<id> opens the card and Back lands on the list", async ({ page, step, request }) => {
  const items = await (await request.get("/api/items")).json();
  const ws = items.find((i: { id: string }) => i.id.startsWith("WS-1"));
  await step("open the push link (push.py sends the full id, nonce included)", async () => {
    expect(ws.id).toContain("@");
    await page.goto(`/?mode=phone#item=${ws.id}`);
    await expect(page.locator("#card-screen")).toBeVisible();
    await expect(page.locator("#panel-title")).not.toBeEmpty();
  });
  await step("Back: the list, still in the app", async () => {
    await page.goBack();
    await expect(page.locator("#list-screen")).toBeVisible();
    expect(new URL(page.url()).search).toBe("?mode=phone");
  });
});

test("an answer that cannot reach the box says Sending… then a retryable failure", async ({ page, step }) => {
  await page.route(/\/api\/items\/[^/]+\/answer$/, async (route) => {
    await new Promise((r) => setTimeout(r, 1500));
    await route.abort("failed");
  });
  await step("tap an option and Answer", async () => {
    await row(page, "WS-1").click();
    await page.locator("#options .opt:not(.reply)").first().click();
    await page.locator("#answer-btn").click();
    await expect(page.locator("#answer-btn")).toHaveText("Sending…");
  });
  await step("the failure names the link and the button is back", async () => {
    await expect(page.locator("#panel-result")).toContainText("Not saved: can't reach the box");
    await expect(page.locator("#answer-btn")).toBeEnabled();
    await expect(page.locator("#answer-btn")).not.toHaveText("Sending…");
  });
});

test("a failed first load shows Retry, never 'Nothing needs you', and Retry recovers", async ({ page, step }) => {
  let down = true;
  await page.route("**/api/items", (route) => (down ? route.abort("failed") : route.continue()));
  await step("reload with the list unreachable", async () => {
    await page.reload();
    await expect(page.locator("#conn-line")).toBeVisible();
    await expect(page.locator("#conn-text")).toContainText("Can't reach the box");
    await expect(page.locator("#conn-retry")).toBeVisible();
    await expect(page.locator("#phone-list")).not.toContainText("Nothing needs you");
    await expect(page.locator("#list-talk-note")).not.toHaveText("Nothing needs you");
  });
  await step("Retry once the box answers: the list, and the line goes", async () => {
    down = false;
    await page.locator("#conn-retry").click();
    await expect(page.locator(".row.needs").first()).toBeVisible();
    await expect(page.locator("#conn-line")).toBeHidden();
  });
});

test("the live pill: Live counts seconds, a tap refreshes", async ({ page, step }) => {
  const pill = page.locator("#live-pill");
  await step("Live · checked N s ago", async () => {
    await expect(pill).toBeVisible();
    await expect(pill).toHaveAttribute("data-state", "live");
    await expect(page.locator("#live-pill-text")).toHaveText(/^Live · checked \d+ s ago$/);
    await expect(page.locator("html")).toHaveAttribute("data-link", "live");
  });
  await step("a tap reloads the lists and says so", async () => {
    const items = page.waitForResponse((r) => new URL(r.url()).pathname === "/api/items");
    await pill.click();
    expect((await items).status()).toBe(200);
    await expect(page.locator("#live-pill-text")).toHaveText(/^(Updated just now|Live · checked \d+ s ago)$/);
  });
});

test("a dropped event stream turns the pill to Reconnecting… and washes the list; back to Live", async ({ page, step }) => {
  let down = true;
  await page.route("**/api/events", (route) => (down ? route.abort("failed") : route.continue()));
  await step("reload with the stream refused", async () => {
    await page.reload();
    await expect(page.locator(".row.needs").first()).toBeVisible();
    await expect(page.locator("#live-pill")).toHaveAttribute("data-state", /reconnecting|offline/);
    await expect(page.locator("#live-pill-text")).toHaveText(/^(Reconnecting…|Offline) · last sync \d\d:\d\d$/);
    expect(await page.locator("#phone-list").evaluate((n) => Number(getComputedStyle(n).opacity))).toBeLessThan(1);
    await expect(page.locator("#conn-line")).toBeHidden();   // on the phone the pill says it, not the toast
  });
  await step("the stream comes back", async () => {
    down = false;
    await expect(page.locator("#live-pill")).toHaveAttribute("data-state", "live", { timeout: 25_000 });
  });
});

// -- v0.14.5: one-tap buttons, notices, edge guard -------------------------------------------------------------------
test("a row's one-tap button holds the recommended answer, Undo brings it back; card-only rows have none", async ({ page, step }) => {
  const li = page.locator('#phone-list .needs-band li.has-act:has(.row.needs[data-id^="TN-1"])');
  await step("the plain row has a real button with the recommended label; the card-only row has none", async () => {
    await expect(li.locator("button.row-act")).toBeVisible();
    await expect(li.locator("button.row-act")).not.toBeEmpty();
    const co = page.locator("#phone-list .row.needs.card-only").first();
    await expect(co).toContainText("confirm on the card");
    await expect(page.locator("#phone-list li:has(.row.needs.card-only) button.row-act")).toHaveCount(0);
  });
  await step("one tap: held (202), the row leaves, the strip offers Undo, no card opens", async () => {
    const sent = page.waitForResponse((r) => /\/api\/items\/[^/]+\/answer$/.test(new URL(r.url()).pathname));
    await li.locator("button.row-act").click();
    const r = await sent;
    expect(r.status()).toBe(202);
    expect(JSON.parse(r.request().postData() || "{}").hold).toBe(true);
    await expect(page.locator('#phone-list .row.needs[data-id^="TN-1"]')).toHaveCount(0);
    await expect(page.locator("#hold-strip")).toBeVisible();
    await expect(page.locator("#card-screen")).toBeHidden();
  });
  await step("Undo: the row is back", async () => {
    await page.locator("#hold-undo").click();
    await expect(page.locator('#phone-list .row.needs[data-id^="TN-1"]')).toBeVisible();
  });
});

test("notices fold under the decisions, out of the count, and Seen all holds them with Undo", async ({ page, step }) => {
  const fold = page.locator("#phone-list .needs-band section.notices");
  await step("the fold says Notices 3; the heading counts the decisions only", async () => {
    await expect(fold).toBeVisible();
    await expect(fold.locator(".nt-n")).toHaveText("3");
    await expect(page.locator("#phone-list .needs-band > ol.rows .row.needs[data-id^='NTC-']")).toHaveCount(0);
    // Poll: the heading and the rows settle on separate renders.
    await expect.poll(async () => {
      const heading = Number(await page.locator("#phone-list .needs-band > h2 .n").textContent());
      const rows = await page.locator("#phone-list .needs-band > ol.rows > li").count();
      return heading - rows;
    }).toBe(0);
  });
  await step("open: each notice is a row with its own Seen", async () => {
    await fold.locator("button.notices-toggle").click();
    await expect(fold.locator(".notices-rows .row.needs")).toHaveCount(3);
    await expect(fold.locator(".notices-rows button.row-act").first()).toHaveText("Seen");
  });
  await step("Seen all 3: one bulk hold, the fold goes, Undo brings it back", async () => {
    const bulk = page.waitForResponse((r) => new URL(r.url()).pathname === "/api/bulk");
    await fold.locator("button.notices-all").click();
    const r = await bulk;
    expect(r.status()).toBe(200);
    expect(JSON.parse(r.request().postData() || "{}").items).toHaveLength(3);
    await expect(fold).toHaveCount(0);
    await expect(page.locator("#hold-line")).toContainText("Seen 3");
    await page.locator("#hold-undo").click();
    await expect(page.locator("#phone-list section.notices")).toBeVisible();
  });
});

test("a row swipe that starts at the screen edge is ignored", async ({ page, step }) => {
  const target = page.locator('#phone-list .row.needs[data-id^="TN-1"]');
  const swipe = (x0: number) => target.evaluate((n, x) => {
    const y = n.getBoundingClientRect().top + 20;
    const ev = (type: string, cx: number) => new PointerEvent(type, { bubbles: true, cancelable: true, pointerId: 9,
      pointerType: "touch", isPrimary: true, button: 0, clientX: cx, clientY: y });
    n.dispatchEvent(ev("pointerdown", x));
    for (let k = 1; k <= 4; k++) n.dispatchEvent(ev("pointermove", x + (180 * k) / 4));
    n.dispatchEvent(ev("pointerup", x + 180));
  }, x0);
  let posts = 0;
  page.on("request", (r) => { if (/\/api\/items\/[^/]+\/answer$/.test(new URL(r.url()).pathname)) posts += 1; });
  await step("from 8 px: nothing sent, the row stays, no card", async () => {
    await swipe(8);
    await page.waitForTimeout(500);
    expect(posts).toBe(0);
    await expect(target).toBeVisible();
    await expect(page.locator("#card-screen")).toBeHidden();
  });
  await step("from 100 px: the same swipe holds it (then Undo)", async () => {
    await swipe(100);
    await expect.poll(() => posts).toBe(1);
    await page.locator("#hold-undo").click();
    await expect(target).toBeVisible();
  });
});

test.describe("with the service worker", () => {
  test.use({ serviceWorkers: "allow" });

  test("opening the app with no path to the box shows the offline page with Retry", async ({ page, context, step }) => {
    await step("the worker is installed and has the offline page", async () => {
      await expect.poll(() => page.evaluate(async () => {
        await navigator.serviceWorker.ready;
        return Boolean(await caches.match("/static/offline.html")) && Boolean(navigator.serviceWorker.controller);
      }), { timeout: 15_000 }).toBe(true);
    });
    await step("offline: a page open gets the offline page", async () => {
      await context.setOffline(true);
      await page.reload();
      await expect(page.locator("h1")).toHaveText("Can't reach the box");
      await expect(page.locator("#offline-retry")).toBeVisible();
    });
    await step("back online, Retry opens the app", async () => {
      await context.setOffline(false);
      await page.locator("#offline-retry").click();
      await expect(page.locator(".row.needs").first()).toBeVisible();
    });
  });
});

// -- v0.14.6: new-version bar, quiet recovery from a box restart, signed out --------------------------------------------
test("a newer build on the box shows New version · Reload, and Reload loads it", async ({ page, step }) => {
  let bump = true;
  await page.route("**/api/status", async (route) => {
    const resp = await route.fetch();
    const body = await resp.json();
    await route.fulfill({ response: resp, json: bump ? { ...body, version: "99.0.0" } : body });
  });
  await step("the page's own build: no bar", async () => {
    await expect(page.locator("#update-bar")).toBeHidden();
  });
  await step("a refresh reads a newer version: the bar", async () => {
    await page.locator("#live-pill").click();
    await expect(page.locator("#update-bar")).toBeVisible();
    await expect(page.locator("#update-text")).toHaveText("New version 99.0.0");
    await expect(page.locator("#update-reload")).toHaveText("Reload");
    const box = await page.locator("#update-bar").boundingBox();
    const pill = await page.locator("#live-pill").boundingBox();
    expect(box && pill && box.y >= pill.y + pill.height).toBeTruthy();   // the pill stays tappable
  });
  await step("Reload reloads the page; the new page has no bar", async () => {
    bump = false;
    const nav = page.waitForEvent("framenavigated");
    await page.locator("#update-reload").click();
    await nav;
    await expect(page.locator(".row.needs").first()).toBeVisible();
    await expect(page.locator("#update-bar")).toBeHidden();
  });
});

test("a box restart (proxy 502s, sessions wiped) recovers quietly with the stored token", async ({ page, context, step }) => {
  let down = true;
  let refused = 0;
  await step("the box goes down: every call answers 502, and the session cookie is gone", async () => {
    await context.clearCookies();
    await page.route("**/api/**", (route) => {
      if (!down) return route.continue();
      refused += 1;
      return route.fulfill({ status: 502, contentType: "text/plain", body: "Bad Gateway" });
    });
    await page.locator("#live-pill").click();
    await page.waitForTimeout(3000);
    expect(refused).toBeGreaterThan(0);
    await expect(page.locator("#conn-line")).toBeHidden();   // no "Can't reach the box" while it restarts
    await expect(page.locator("#live-pill")).toHaveAttribute("data-state", "refreshing");
  });
  await step("the box is back: the page says hello with its stored token and is Live, no tap", async () => {
    const helloOk = page.waitForResponse((r) => new URL(r.url()).pathname === "/api/hello" && r.status() === 200);
    down = false;
    await helloOk;
    await expect(page.locator("#live-pill")).toHaveAttribute("data-state", /live/, { timeout: 15_000 });
    await expect(page.locator("#conn-line")).toBeHidden();
    await expect(page.locator(".row.needs").first()).toBeVisible();
    const cookies = await context.cookies();
    expect(cookies.some((c) => c.name.startsWith("dragonos_session_"))).toBe(true);
  });
});

test("a device the box no longer knows says signed out, not can't reach", async ({ page, context, step }) => {
  await step("a wrong token and no cookie", async () => {
    await context.clearCookies();
    await page.evaluate(() => localStorage.setItem("dragonos_token", "not-a-token"));
    await page.reload();
    await expect(page.locator("#conn-text")).toContainText("This device is signed out");
    await expect(page.locator("#conn-text")).not.toContainText("Can't reach");
  });
});

// v0.16.0: the NOVA kite card carries its draft SVG and its source picture: side by side above the question, each
// opens full screen, and the system Back closes the zoom first (the card stays), then leaves the card.
const NOVA = "NOVA-r8new.kite.std";
const SHOTS = process.env.E2E_SHOTS || "";   // a folder: also save phone-size (448 x 998) screenshots there

test("a card shows its draft and source images; a tap zooms and Back closes the zoom first", async ({ page, step }) => {
  if (SHOTS) {
    await page.setViewportSize({ width: 448, height: 998 });
    await page.screenshot({ path: `${SHOTS}/phone-list.png` });
  }
  const start = page.url();
  await step("open the NOVA card: two images above the question, Draft then Source", async () => {
    await row(page, NOVA).click();
    await expect(page.locator("#card-screen")).toBeVisible();
    const figs = page.locator("#panel-images .card-image");
    await expect(figs).toHaveCount(2);
    await expect(page.locator("#panel-images .img-label")).toHaveText(["Draft", "Source"]);
    const imgs = page.locator("#panel-images img");
    await expect(imgs.nth(0)).toHaveAttribute("alt", /Draft kite icon/);
    await expect(imgs.nth(1)).toHaveAttribute("alt", /Sample picture/);
    for (const i of [0, 1]) {
      await expect.poll(() => imgs.nth(i).evaluate((n: HTMLImageElement) => n.complete && n.naturalWidth > 0)).toBe(true);
    }
    // side by side, both above the question
    const [a, b, q] = [await figs.nth(0).boundingBox(), await figs.nth(1).boundingBox(),
                       await page.locator("#panel-title").boundingBox()];
    expect(a && b && q).toBeTruthy();
    expect(Math.abs(a!.y - b!.y)).toBeLessThan(2);
    expect(b!.x).toBeGreaterThan(a!.x + a!.width - 1);
    expect(a!.y + a!.height).toBeLessThanOrEqual(q!.y + 1);
    const m = await noSidewaysScroll(page);
    expect(m.scrollWidth).toBeLessThanOrEqual(m.innerWidth);
    if (SHOTS) await page.screenshot({ path: `${SHOTS}/phone-nova-card.png` });
  });
  await step("tap the source: full screen; the system Back closes the zoom and keeps the card", async () => {
    await page.locator("#panel-images .img-btn").nth(1).click();
    await expect(page.locator("#image-zoom")).toBeVisible();
    await expect(page.locator("#zoom-img")).toHaveAttribute("src", /\/api\/images\/[0-9a-f]{64}\.png$/);
    await expect(page.locator("#zoom-cap")).toContainText("Source");
    if (SHOTS) await page.screenshot({ path: `${SHOTS}/phone-zoom-source.png` });
    await page.goBack();
    await expect(page.locator("#image-zoom")).toBeHidden();
    await expect(page.locator("#card-screen")).toBeVisible();
  });
  await step("the draft zooms too; × closes it, then Back leaves the card for the list", async () => {
    await page.locator("#panel-images .img-btn").nth(0).click();
    await expect(page.locator("#image-zoom")).toBeVisible();
    await expect(page.locator("#zoom-img")).toHaveAttribute("src", /\.svg$/);
    if (SHOTS) await page.screenshot({ path: `${SHOTS}/phone-zoom-draft.png` });
    await page.locator("#zoom-close").click();
    await expect(page.locator("#image-zoom")).toBeHidden();
    await expect(page.locator("#card-screen")).toBeVisible();
    await page.goBack();
    await expect(page.locator("#list-screen")).toBeVisible();
    expect(page.url()).toBe(start);
  });
  await step("the image is auth-gated and served with the sandbox CSP", async () => {
    const url = await page.evaluate(() => {
      const n = document.querySelector("#panel-images img") as HTMLImageElement | null;
      return n ? n.getAttribute("src") : "";
    });
    const r = await page.request.get(url || "/api/images/x");
    expect(r.status()).toBe(200);
    expect(r.headers()["content-security-policy"]).toContain("sandbox");
    expect(r.headers()["x-content-type-options"]).toBe("nosniff");
  });
});
