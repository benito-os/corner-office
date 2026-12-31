// The "Run a command" sheet flow, shared by the phone and desk specs (hook v3 H-R1, Task 18). Markup in the typed
// text proves the confirm view draws it as text. Returns the sid serve made. Writes one owner-command record into
// the scratch store (queued for a laptop that never polls here).
import { expect, type Page } from "@playwright/test";

type Step = (name: string, body: () => Promise<void>) => Promise<void>;

export const TYPED = `Write-Output '<b>exact</b> & "text"'\nGet-Date`;
const isPost = (r: { url(): string; method(): string }) =>
  new URL(r.url()).pathname === "/api/sessions/owner-command" && r.method() === "POST";

export async function runCommandFlow(page: Page, step: Step, open: () => Promise<void>): Promise<string> {
  const sheet = page.locator("#session-sheet .run-sheet");
  const posts: Array<Record<string, unknown>> = [];
  page.on("request", (r) => { if (isPost(r)) posts.push(JSON.parse(r.postData() || "{}")); });
  let folder = "";
  let sid = "";

  await step("the sheet opens with a command field and a folder under the laptop root", async () => {
    await open();
    await expect(sheet).toBeVisible();
    await expect(sheet.getByRole("textbox", { name: "Command" })).toBeVisible();
    folder = await sheet.getByRole("textbox", { name: "Folder" }).inputValue();
    expect(folder).toMatch(/\/laptop$/);
    await expect(sheet.locator(".chip.folder-chip").first()).toBeVisible();
    await expect(sheet.locator("button.review")).toBeDisabled();   // nothing typed yet
  });

  await step("Review sends no confirm and the confirm view shows the exact text", async () => {
    await sheet.getByRole("textbox", { name: "Command" }).fill(TYPED);
    const probe = page.waitForResponse((r) => isPost(r.request()));
    await sheet.locator("button.review").click();
    expect((await probe).status()).toBe(409);   // card-only: refused before any write
    expect(posts).toHaveLength(1);
    expect(posts[0]).toEqual({ command: TYPED, folder });   // no confirm on the first POST
    const exact = sheet.locator("pre.exact");
    await expect(exact).toBeVisible();
    expect(await exact.evaluate((n) => n.textContent)).toBe(`Run a command on the laptop (PowerShell 7, as you)\nin: ${folder}\n${TYPED}`);
    await expect(sheet.locator(".run-confirm .shell")).toHaveText("PowerShell 7, as you");
    expect(await exact.evaluate((n) => n.children.length)).toBe(0);   // the markup stayed text
    await expect(sheet.locator("button.run-it")).toBeEnabled();
  });

  await step("Back returns to the form with the typed text kept", async () => {
    await sheet.getByRole("button", { name: "Back" }).click();
    await expect(sheet.getByRole("textbox", { name: "Command" })).toHaveValue(TYPED);
    await sheet.locator("button.review").click();
    await expect(sheet.locator("pre.exact")).toBeVisible();
    posts.length = 0;
  });

  await step("Run it sends the digest once and the button is off", async () => {
    const done = page.waitForResponse((r) => isPost(r.request()) && r.request().postDataJSON()?.confirm);
    await sheet.locator("button.run-it").dblclick();   // a double tap is still one POST
    const resp = await done;
    expect(resp.status()).toBe(201);
    sid = (await resp.json()).sid;
    expect(sid).toBeTruthy();
    const withConfirm = posts.filter((p) => p.confirm);
    expect(withConfirm).toHaveLength(1);
    expect(withConfirm[0]).toMatchObject({ command: TYPED, folder });
    expect(String(withConfirm[0].confirm)).toMatch(/^[0-9a-f]{64}$/);
  });

  return sid;
}
