import { test, expect, type Page } from "@playwright/test";
import { mockApiResponses } from "./fixtures/mockApi";

const ROOT_ACTIONS = [
  "tool-fan-find",
  "tool-fan-map-content",
  "tool-fan-weave",
] as const;

async function openCreation(page: Page) {
  await page.getByTestId("tool-fan-weave").click();
  await expect(page.getByTestId("tool-fan-weave")).toHaveAttribute(
    "aria-expanded",
    "true",
  );
}

test.describe("Direct map action dock", () => {
  test.beforeEach(async ({ page }) => {
    await mockApiResponses(page, {
      auth: { authenticated: true, account_id: "e2e-weber", role: "weber" },
    });
    await page.goto("/map");
    await expect(page.getByTestId("tool-fan-dock")).toBeVisible();
  });

  test("all three actions are immediately visible in stable order", async ({
    page,
  }) => {
    const dock = page.getByTestId("tool-fan-dock");
    const actions = dock.locator(".fan-action");
    await expect(actions).toHaveCount(3);
    for (const [index, label] of ["Suchen", "Filter", "Erstellen"].entries()) {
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
      "aria-expanded",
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

  test("keyboard reaches all primary actions and creation does not trap focus", async ({
    page,
  }) => {
    await page.getByTestId(ROOT_ACTIONS[0]).focus();
    for (const id of ROOT_ACTIONS.slice(1)) {
      await page.keyboard.press("Tab");
      await expect(page.getByTestId(id)).toBeFocused();
    }
    await page.keyboard.press("Enter");
    await expect(page.getByTestId("tool-fan-create-node")).toBeFocused();
    // A real focus change outside the dock dismisses the non-modal popover.
    await page.getByTestId("site-menu-trigger").focus();
    await expect(page.locator("#tool-fan-actions")).toHaveCount(0);
    await expect(page.getByTestId("site-menu-trigger")).toBeFocused();
  });

  test("Erstellen starts node composition", async ({ page }) => {
    await openCreation(page);
    const node = page.getByTestId("tool-fan-create-node");
    await expect(node).toBeEnabled();
    await expect(node).toBeFocused();
    await expect(page.getByTestId("tool-fan-create-proposal")).toBeDisabled();
    await node.click();
    await expect(page.getByTestId("context-panel")).toBeVisible();
    await expect(
      page.getByTestId("context-panel").locator("#title"),
    ).toBeFocused();
  });

  test("Escape closes creation and restores focus", async ({ page }) => {
    await openCreation(page);
    await page.keyboard.press("Escape");
    await expect(page.locator("#tool-fan-actions")).toHaveCount(0);
    await expect(page.getByTestId("tool-fan-weave")).toBeFocused();
  });

  test("creation and map lenses are mutually exclusive", async ({ page }) => {
    for (const [id, lens] of [
      ["tool-fan-find", "search-overlay"],
      ["tool-fan-map-content", "filter-overlay"],
    ]) {
      await page.getByTestId(id).click();
      await expect(page.getByTestId(lens)).toBeVisible();
      await openCreation(page);
      await expect(page.getByTestId(lens)).toHaveCount(0);
      await page.getByTestId(id).click();
      await expect(page.locator("#tool-fan-actions")).toHaveCount(0);
      await expect(page.getByTestId(lens)).toBeVisible();
      await page.keyboard.press("Escape");
    }
  });

  test("primary and creation actions fit a 320 pixel viewport with touch targets", async ({
    page,
  }) => {
    await page.setViewportSize({ width: 320, height: 568 });
    await page.emulateMedia({ reducedMotion: "reduce" });
    await openCreation(page);
    for (const id of [
      ...ROOT_ACTIONS,
      "tool-fan-create-node",
      "tool-fan-create-proposal",
    ]) {
      const box = await page.getByTestId(id).boundingBox();
      expect(box, id).not.toBeNull();
      expect(box!.x).toBeGreaterThanOrEqual(0);
      expect(box!.y).toBeGreaterThanOrEqual(0);
      expect(box!.x + box!.width).toBeLessThanOrEqual(320);
      expect(box!.y + box!.height).toBeLessThanOrEqual(568);
      expect(box!.height).toBeGreaterThanOrEqual(44);
      expect(box!.width).toBeGreaterThanOrEqual(44);
    }
    const duration = await page
      .getByTestId("tool-fan")
      .evaluate((el) => getComputedStyle(el).transitionDuration);
    expect(duration).toMatch(/^0s(,\s*0s)*$/);
  });
});

test.describe("Tool Fan Layout — guest role", () => {
  test("Weben exposes the real Weberantrag action without a wide disabled root button", async ({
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
    await expect(weave).toContainText("Erstellen");
    expect((await weave.boundingBox())!.width).toBeLessThan(120);

    await weave.click();
    await expect(page.getByTestId("tool-fan-create-node")).toBeEnabled();
    const proposal = page.getByTestId("tool-fan-create-proposal");
    await expect(proposal).toBeEnabled();
    await expect(proposal).toHaveAttribute("href", "/antraege#antrag-stellen");
    await expect(page.getByTestId("tool-fan-create-node")).toBeFocused();
  });
});
