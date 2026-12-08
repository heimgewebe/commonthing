import { test, expect } from "@playwright/test";
import { mockApiResponses } from "./fixtures/mockApi";

async function fanSurface(
  page: import("@playwright/test").Page,
  selector: string,
) {
  return page.locator(selector).evaluate((element) => {
    const style = getComputedStyle(element);
    return {
      backgroundColor: style.backgroundColor,
      borderTopWidth: style.borderTopWidth,
      boxShadow: style.boxShadow,
      backdropFilter: style.backdropFilter,
      pointerEvents: style.pointerEvents,
    };
  });
}

test.describe("Map tool fan surface clarity", () => {
  test.beforeEach(async ({ page }) => {
    await mockApiResponses(page, {
      auth: { authenticated: true, account_id: "e2e-weber", role: "weber" },
    });
    await page.setViewportSize({ width: 1280, height: 800 });
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.goto("/map");
    await page.waitForSelector('[data-testid="tool-fan"]', { timeout: 10000 });
  });

  test("primary actions share one calm, opaque surface", async ({ page }) => {
    const dock = await fanSurface(page, '[data-testid="tool-fan-dock"]');
    expect(dock.backgroundColor).not.toBe("rgba(0, 0, 0, 0)");
    expect(dock.backdropFilter).toBe("none");
    expect(dock.pointerEvents).toBe("auto");
    await expect(page.locator("#tool-fan-actions")).toHaveCount(0);
    await expect(page.getByTestId("governance-fan-trigger")).toHaveCount(0);
  });

  test("root tool actions stay compact without shrinking below touch-target size", async ({
    page,
  }) => {
    for (const testId of [
      "tool-fan-find",
      "tool-fan-map-content",
      "tool-fan-weave",
    ]) {
      const box = await page.getByTestId(testId).boundingBox();
      expect(box).not.toBeNull();
      expect(box!.height).toBeGreaterThanOrEqual(44);
    }

    const findBox = await page.getByTestId("tool-fan-find").boundingBox();
    expect(findBox).not.toBeNull();
    expect(findBox!.width).toBeLessThanOrEqual(110);
  });

  test("the explanatory weaving branch keeps a readable panel surface", async ({
    page,
  }) => {
    await page.getByTestId("tool-fan-weave").click();

    const surface = await fanSurface(page, "#tool-fan-actions");
    expect(surface.backgroundColor).not.toBe("rgba(0, 0, 0, 0)");
    expect(surface.borderTopWidth).not.toBe("0px");
    expect(surface.pointerEvents).toBe("auto");
    expect(surface.backdropFilter).toBe("none");
  });
});
