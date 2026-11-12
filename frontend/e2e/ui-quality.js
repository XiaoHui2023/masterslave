import { expect } from "@playwright/test";

async function surfaceReport(surface, inset) {
  return surface.evaluate((node, safeInset) => {
    const rect = node.getBoundingClientRect();
    const points = [
      [rect.left + Math.min(safeInset, rect.width / 2), rect.top + Math.min(safeInset, rect.height / 2)],
      [rect.right - Math.min(safeInset, rect.width / 2), rect.top + Math.min(safeInset, rect.height / 2)],
      [rect.left + rect.width / 2, rect.top + rect.height / 2],
      [rect.left + Math.min(safeInset, rect.width / 2), rect.bottom - Math.min(safeInset, rect.height / 2)],
      [rect.right - Math.min(safeInset, rect.width / 2), rect.bottom - Math.min(safeInset, rect.height / 2)],
    ];
    const paintedOnTop = points.every(([x, y]) => {
      const top = document.elementsFromPoint(x, y)[0];
      return top === node || node.contains(top);
    });
    const clippingAncestors = [];
    for (let current = node.parentElement; current && current !== document.body; current = current.parentElement) {
      const style = getComputedStyle(current);
      if ([style.overflow, style.overflowX, style.overflowY].some((value) => ["hidden", "clip", "scroll", "auto"].includes(value))) clippingAncestors.push(current.tagName.toLowerCase());
    }
    return {
      rect: { left: rect.left, top: rect.top, right: rect.right, bottom: rect.bottom, width: rect.width, height: rect.height },
      viewport: { width: innerWidth, height: innerHeight },
      paintedOnTop,
      clippingAncestors,
      focusableChildren: node.querySelectorAll("a[href],button,input,select,textarea,[tabindex]:not([tabindex='-1'])").length,
      role: node.getAttribute("role"),
      zIndex: getComputedStyle(node).zIndex,
    };
  }, inset);
}

export async function assertFloatingSurface(surface, { inset = 3, viewportPadding = 4 } = {}) {
  let report;
  await expect(async () => {
    await expect(surface).toBeVisible();
    report = await surfaceReport(surface, inset);
    expect(report.rect.width).toBeGreaterThan(0);
    expect(report.rect.height).toBeGreaterThan(0);
  }).toPass({ timeout: 5_000 });
  expect(report.role).toBe("tooltip");
  expect(report.rect.left).toBeGreaterThanOrEqual(viewportPadding);
  expect(report.rect.top).toBeGreaterThanOrEqual(viewportPadding);
  expect(report.rect.right).toBeLessThanOrEqual(report.viewport.width - viewportPadding);
  expect(report.rect.bottom).toBeLessThanOrEqual(report.viewport.height - viewportPadding);
  expect(report.clippingAncestors).toEqual([]);
  expect(report.focusableChildren).toBe(0);
  expect(Number(report.zIndex)).toBeGreaterThan(0);
  expect(report.paintedOnTop).toBeTruthy();
  return report;
}

export async function assertTooltipInteraction(page, trigger, expectedText) {
  // Establish a fresh pointer entry even after Escape dismissed this trigger.
  await page.mouse.move(0, 0);
  await trigger.hover();
  const before = await trigger.boundingBox();
  const pageWidthBefore = await page.evaluate(() => document.documentElement.scrollWidth);
  let surface = page.getByRole("tooltip").filter({ hasText: expectedText });
  const report = await assertFloatingSurface(surface);

  await page.evaluate((rect) => {
    const obstacle = document.createElement("div");
    obstacle.dataset.tooltipObstacle = "true";
    obstacle.style.cssText = `position:fixed;left:${rect.left}px;top:${rect.top}px;width:${rect.width}px;height:${rect.height}px;z-index:40;background:#f00;pointer-events:auto`;
    document.body.appendChild(obstacle);
  }, report.rect);
  expect((await surfaceReport(surface, 3)).paintedOnTop).toBeTruthy();
  await page.locator("[data-tooltip-obstacle]").evaluate((node) => node.remove());

  await page.keyboard.press("Escape");
  await expect(surface).toHaveCount(0);
  // Move the virtual pointer off the trigger before checking keyboard focus.
  // Keeping Playwright's pointer parked on a Radix trigger after Escape leaves
  // the hover and focus state coupled, which makes this accessibility oracle
  // nondeterministic under a busy renderer.
  await page.mouse.move(0, 0);
  await page.waitForTimeout(350);
  surface = page.getByRole("tooltip").filter({ hasText: expectedText });
  let describedBy;
  await expect(async () => {
    await page.keyboard.press("Escape");
    await expect(surface).toHaveCount(0);
    await expect(trigger).toBeVisible();
    // Repeated checks may start with this trigger already focused.
    await trigger.evaluate((node) => node.blur());
    await trigger.focus();
    await expect(surface).toBeVisible();
    describedBy = await trigger.getAttribute("aria-describedby");
    expect(describedBy).toBeTruthy();
    expect(await surface.getAttribute("id")).toBe(describedBy);
  }).toPass({ timeout: 10_000 });
  await assertFloatingSurface(surface);
  await expect.poll(() => trigger.boundingBox()).toEqual(before);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(pageWidthBefore);
  await page.keyboard.press("Escape");
  await expect(surface).toHaveCount(0);
}
