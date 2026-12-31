import { expect, type Locator, type Page } from "@playwright/test";

// Layout invariants shared by the phone and desk specs. They read geometry and the cascade, never copy.

/** The grid of the first needs-you row: its tracks in px, the title cell's box and line height, and whether a
 *  rule that matches the row declares a `minmax(0, 1fr)` column. */
export async function needsRowGrid(page: Page) {
  return page.locator(".row.needs").first().evaluate((row) => {
    const declared: string[] = [];
    for (const sheet of Array.from(document.styleSheets)) {
      let rules: CSSRuleList;
      try { rules = sheet.cssRules; } catch { continue; }
      const walk = (list: CSSRuleList) => {
        for (const rule of Array.from(list)) {
          if (rule instanceof CSSMediaRule) {
            if (window.matchMedia(rule.conditionText).matches) walk(rule.cssRules);
          } else if (rule instanceof CSSStyleRule && rule.style.gridTemplateColumns) {
            try { if (row.matches(rule.selectorText)) declared.push(rule.style.gridTemplateColumns); } catch { /* bad selector */ }
          }
        }
      };
      walk(rules);
    }
    const q = row.querySelector(".q") as HTMLElement;
    const qBox = q.getBoundingClientRect();
    const lh = parseFloat(getComputedStyle(q).lineHeight) || parseFloat(getComputedStyle(q).fontSize) * 1.3;
    return {
      tracks: getComputedStyle(row).gridTemplateColumns.split(" ").map(parseFloat),
      rowWidth: row.getBoundingClientRect().width,
      qWidth: qBox.width,
      qHeight: qBox.height,
      lineHeight: lh,
      declared,
    };
  });
}

/** The title column is a real column: declared minmax(0, 1fr), wide, and the long title wraps in a few lines. */
export async function expectTitleColumn(page: Page, minShare: number) {
  const g = await needsRowGrid(page);
  expect(g.declared.some((d) => /minmax\(0(px)?, 1fr\)/.test(d)), `declared: ${g.declared.join(" | ")}`).toBe(true);
  expect(g.qWidth, `title ${g.qWidth}px of row ${g.rowWidth}px`).toBeGreaterThan(g.rowWidth * minShare);
  // two clamped lines on the phone; at most three on the desk; never a letter per line
  expect(g.qHeight).toBeLessThanOrEqual(g.lineHeight * 3 + 2);
}

/** Two boxes share no area. */
export async function expectApart(a: Locator, b: Locator) {
  const [ra, rb] = [await a.boundingBox(), await b.boundingBox()];
  expect(ra && rb, "both boxes are laid out").toBeTruthy();
  const overlapX = Math.min(ra!.x + ra!.width, rb!.x + rb!.width) - Math.max(ra!.x, rb!.x);
  const overlapY = Math.min(ra!.y + ra!.height, rb!.y + rb!.height) - Math.max(ra!.y, rb!.y);
  expect(overlapX <= 0.5 || overlapY <= 0.5, `overlap ${overlapX.toFixed(1)} x ${overlapY.toFixed(1)} px`).toBe(true);
}
