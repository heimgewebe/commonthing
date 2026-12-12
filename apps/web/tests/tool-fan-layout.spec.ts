import { test, expect } from "@playwright/test";
import { mockApiResponses } from "./fixtures/mockApi";

const ROOT_ACTIONS = [
  "tool-fan-find",
  "tool-fan-map-content",
  "tool-fan-weave",
] as const;

test.describe("Direct map action dock", () => {
  test.beforeEach(async ({ page }) => {
    await mockApiResponses(page, {
      auth: { authenticated: true, account_id: "e2e-weber", role: "weber" },
    });
    await page.goto("/map");
    await expect(page.getByTestId("tool-fan-dock")).toBeVisible();
    await expect(page.getByTestId("tool-fan-weave")).toHaveJSProperty(
      "tagName",
      "BUTTON",
    );
    await expect(page.getByTestId("tool-fan-weave")).toBeEnabled();
  });

  test("all three actions are immediately visible in stable order", async ({
    page,
  }) => {
    const dock = page.getByTestId("tool-fan-dock");
    const actions = dock.locator(".fan-action");
    await expect(actions).toHaveCount(3);
    for (const [index, label] of ["Suchen", "Filter", "Beitragen"].entries()) {
      await expect(actions.nth(index)).toBeVisible();
      await expect(actions.nth(index)).toHaveAttribute(
        "data-testid",
        ROOT_ACTIONS[index],
      );
      await expect(actions.nth(index)).toContainText(label);
      await expect(actions.nth(index)).toHaveAttribute("tabindex", "0");
    }
    await expect(page.getByTestId("tool-fan-map-content")).toHaveAccessibleName(
      "Filter",
    );
    await expect(page.getByTestId("tool-fan-weave")).toHaveAttribute(
      "aria-pressed",
      "false",
    );
    await expect(page.locator("#tool-fan-actions")).toHaveCount(0);
    const box = await dock.boundingBox();
    expect(
      Math.abs(box!.x + box!.width / 2 - page.viewportSize()!.width / 2),
    ).toBeLessThan(2);
  });

  test("direct search and filter restore focus to their own buttons", async ({
    page,
  }) => {
    for (const [id, lens] of [
      ["tool-fan-find", "search-overlay"],
      ["tool-fan-map-content", "filter-overlay"],
    ]) {
      const button = page.getByTestId(id);
      await button.click();
      await expect(page.getByTestId(lens)).toBeVisible();
      await page.keyboard.press("Escape");
      await expect(page.getByTestId(lens)).toHaveCount(0);
      await expect(button).toBeFocused();
    }
  });

  test("keyboard reaches each action and opens the composer immediately", async ({
    page,
  }) => {
    await page.getByTestId(ROOT_ACTIONS[0]).focus();
    for (const id of ROOT_ACTIONS.slice(1)) {
      await page.keyboard.press("Tab");
      await expect(page.getByTestId(id)).toBeFocused();
    }
    await page.keyboard.press("Enter");
    await expect(page.getByTestId("context-panel")).toBeVisible();
    await expect(
      page.getByTestId("context-panel").locator("#title"),
    ).toBeFocused();
    await expect(page.locator("#tool-fan-actions")).toHaveCount(0);
  });

  test("repeated contribution preserves the current draft", async ({
    page,
  }) => {
    await page.getByTestId("tool-fan-weave").click();
    const title = page.getByTestId("context-panel").locator("#title");
    await expect(title).toBeFocused();
    await title.fill("Gemeinsamer Werkzeugpool");
    await page.getByTestId("tool-fan-weave").click();
    await expect(title).toHaveValue("Gemeinsamer Werkzeugpool");
    await expect(title).toBeFocused();
  });

  test("Escape closes a new empty composer and restores focus", async ({
    page,
  }) => {
    await page.getByTestId("tool-fan-weave").click();
    await expect(
      page.getByTestId("context-panel").locator("#title"),
    ).toBeFocused();
    await page.keyboard.press("Escape");
    await expect(page.getByTestId("context-panel")).toHaveCount(0);
    await expect(page.getByTestId("tool-fan-weave")).toBeFocused();
  });

  test("starting composition closes either open lens", async ({ page }) => {
    for (const [id, lens] of [
      ["tool-fan-find", "search-overlay"],
      ["tool-fan-map-content", "filter-overlay"],
    ]) {
      await page.getByTestId(id).click();
      await expect(page.getByTestId(lens)).toBeVisible();
      await page.getByTestId("tool-fan-weave").click();
      await expect(page.getByTestId(lens)).toHaveCount(0);
      await expect(
        page.getByTestId("context-panel").locator("#title"),
      ).toBeFocused();
      await page.keyboard.press("Escape");
      await expect(page.getByTestId("context-panel")).toHaveCount(0);
    }
  });

  test("primary actions fit a 320 pixel viewport with touch targets", async ({
    page,
  }) => {
    await page.setViewportSize({ width: 320, height: 568 });
    await page.emulateMedia({ reducedMotion: "reduce" });
    for (const id of ROOT_ACTIONS) {
      const box = await page.getByTestId(id).boundingBox();
      expect(box, id).not.toBeNull();
      expect(box!.x).toBeGreaterThanOrEqual(0);
      expect(box!.y).toBeGreaterThanOrEqual(0);
      expect(box!.x + box!.width).toBeLessThanOrEqual(320);
      expect(box!.y + box!.height).toBeLessThanOrEqual(568);
      expect(box!.height).toBeGreaterThanOrEqual(44);
      expect(box!.width).toBeGreaterThanOrEqual(44);
      expect(
        await page
          .getByTestId(id)
          .locator(".fan-label")
          .evaluate((el) => el.scrollWidth <= el.clientWidth),
      ).toBe(true);
    }
    const duration = await page
      .getByTestId("tool-fan")
      .evaluate((el) => getComputedStyle(el).transitionDuration);
    expect(duration).toMatch(/^0s(,\s*0s)*$/);
    await page.getByTestId("tool-fan-weave").click();
    await expect(page.getByTestId("context-panel")).toBeVisible();
  });
});

test("authenticated guests contribute directly and keep the role badge", async ({
  page,
}) => {
  await mockApiResponses(page, {
    auth: { authenticated: true, account_id: "e2e-guest", role: "gast" },
  });
  await page.setViewportSize({ width: 320, height: 568 });
  await page.emulateMedia({ reducedMotion: "reduce" });
  await page.goto("/map");
  const weave = page.getByTestId("tool-fan-weave");
  await expect(weave).toBeEnabled();
  await expect(weave).toContainText("Beitragen");
  await expect(page.getByTestId("topbar-guest-badge")).toBeVisible();
  expect((await weave.boundingBox())!.width).toBeLessThan(120);
  await weave.click();
  await expect(page.getByTestId("context-panel")).toBeVisible();
  await expect(
    page.getByTestId("context-panel").locator("#title"),
  ).toBeFocused();
});
