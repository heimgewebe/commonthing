import { expect, test } from "@playwright/test";
import { mockApiResponses } from "./fixtures/mockApi";

const key = "commonthing.map-welcome.dismissed.v1";

test("first visit: dismiss, recall, Escape and persistence", async ({
  page,
}) => {
  await mockApiResponses(page);
  await page.goto("/map");
  const welcome = page.getByTestId("map-welcome");
  await expect(welcome).toBeVisible();
  await expect(welcome).toContainText("Garnrolle");
  await expect(
    welcome.getByRole("link", { name: /Eintrag erstellen/ }),
  ).toHaveAttribute("href", "/login");
  await expect(
    welcome.getByRole("link", { name: /Anträge ansehen/ }),
  ).toHaveAttribute("href", "/antraege");
  await welcome.getByRole("button", { name: "Einführung schließen" }).click();
  const recall = page.getByRole("button", { name: "Karte kennenlernen" });
  await expect(recall).toBeFocused();
  await recall.press("Enter");
  await welcome.getByRole("button", { name: /Suchen/ }).focus();
  await page.keyboard.press("Escape");
  await expect(recall).toBeFocused();
  await page.reload();
  await expect(welcome).toHaveCount(0);
  await expect(recall).toBeVisible();
  expect(await page.evaluate((k) => localStorage.getItem(k), key)).toBe("1");
});

for (const width of [320, 390]) {
  for (const colorScheme of ["light", "dark"] as const) {
    test(`search handoff and layout ${width} ${colorScheme}`, async ({
      page,
    }) => {
      await page.setViewportSize({ width, height: 640 });
      await page.emulateMedia({ colorScheme });
      await mockApiResponses(page);
      await page.goto("/map");
      const welcome = page.getByTestId("map-welcome");
      await expect(welcome).toBeVisible();
      const box = await welcome.boundingBox();
      expect(box!.x).toBeGreaterThanOrEqual(0);
      expect(box!.x + box!.width).toBeLessThanOrEqual(width);
      expect(box!.y).toBeGreaterThanOrEqual(52);
      for (const selector of [
        ".topbar",
        ".maplibregl-ctrl-bottom-right",
        "[data-testid=tool-fan-dock]",
      ]) {
        const other = await page.locator(selector).first().boundingBox();
        expect(other).not.toBeNull();
        const overlaps =
          box!.x < other!.x + other!.width &&
          box!.x + box!.width > other!.x &&
          box!.y < other!.y + other!.height &&
          box!.y + box!.height > other!.y;
        expect(overlaps, `introduction overlaps ${selector}`).toBe(false);
      }
      for (const target of await welcome.locator("button, a, summary").all()) {
        expect((await target.boundingBox())!.height).toBeGreaterThanOrEqual(44);
      }
      await welcome.getByRole("button", { name: /Suchen/ }).click();
      await expect(welcome).toHaveCount(0);
      await expect(page.getByTestId("search-overlay")).toBeVisible();
      await page.keyboard.press("Escape");
      await expect(
        page.getByRole("button", { name: "Karte kennenlernen" }),
      ).toBeFocused();
    });
  }
}

for (const viewport of [
  { width: 320, height: 640 },
  { width: 390, height: 844 },
  { width: 641, height: 600 },
  { width: 768, height: 600 },
  { width: 820, height: 1180 },
]) {
  test(`welcome does not cover the initial map markers at ${viewport.width}px`, async ({
    page,
  }) => {
    await page.setViewportSize(viewport);
    await mockApiResponses(page);
    await page.goto("/map");
    await expect(page.getByTestId("map-welcome")).toBeVisible();
    await expect(page.locator(".map-marker").first()).toBeVisible();

    const covered = await page.evaluate(() => {
      const welcome = document.querySelector<HTMLElement>(".welcome");
      if (!welcome) throw new Error("Welcome card missing");
      const card = welcome.getBoundingClientRect();
      return [...document.querySelectorAll<HTMLElement>(".map-marker")]
        .filter((marker) => {
          const rect = marker.getBoundingClientRect();
          return (
            rect.width > 0 &&
            rect.height > 0 &&
            rect.right > 0 &&
            rect.left < window.innerWidth &&
            rect.bottom > 0 &&
            rect.top < window.innerHeight
          );
        })
        .filter((marker) => {
          const rect = marker.getBoundingClientRect();
          return (
            rect.left < card.right &&
            rect.right > card.left &&
            rect.top < card.bottom &&
            rect.bottom > card.top
          );
        })
        .map((marker) => marker.getAttribute("data-testid") ?? "unlabeled");
    });
    expect(covered, "intro must not hide visible map marker hitboxes").toEqual(
      [],
    );
  });
}

test("short landscape keeps introduction controls below topbar", async ({
  page,
}) => {
  await page.setViewportSize({ width: 568, height: 320 });
  await mockApiResponses(page);
  await page.goto("/map");
  const welcome = page.getByTestId("map-welcome");
  await expect(welcome).toBeVisible();
  const bar = await page.locator(".topbar").boundingBox();
  const heading = await welcome
    .getByRole("heading", { name: /Finden, teilen, mitentscheiden/ })
    .boundingBox();
  const close = await welcome
    .getByRole("button", { name: "Einführung schließen" })
    .boundingBox();
  expect(bar && heading && close).toBeTruthy();
  expect(heading!.y).toBeGreaterThanOrEqual(bar!.y + bar!.height);
  expect(close!.y).toBeGreaterThanOrEqual(bar!.y + bar!.height);
  expect(close!.y + close!.height).toBeLessThanOrEqual(320);
});

test("short landscape welcome retains native scrolling", async ({ page }) => {
  await page.setViewportSize({ width: 568, height: 320 });
  await mockApiResponses(page);
  await page.goto("/map");
  const welcome = page.getByTestId("map-welcome");
  await expect(welcome).toBeVisible();
  const headingBox = await welcome.getByRole("heading").boundingBox();
  expect(headingBox).not.toBeNull();
  const area = await welcome.evaluate((element) => ({
    scrollHeight: element.scrollHeight,
    clientHeight: element.clientHeight,
    pointerEvents: getComputedStyle(element).pointerEvents,
  }));
  expect(area.scrollHeight).toBeGreaterThan(area.clientHeight);
  expect(area.pointerEvents).toBe("auto");
  await page.mouse.move(
    headingBox!.x + headingBox!.width / 2,
    headingBox!.y + Math.min(14, headingBox!.height / 2),
  );
  await page.mouse.wheel(0, 150);
  await expect
    .poll(() => welcome.evaluate((element) => element.scrollTop))
    .toBeGreaterThan(0);
});

test("authenticated offering opens the existing composition", async ({
  page,
}) => {
  await mockApiResponses(page, {
    auth: { authenticated: true, account_id: "e2e-weber", role: "weber" },
  });
  await page.goto("/map");
  await page
    .getByTestId("map-welcome")
    .getByRole("button", { name: /Eintrag erstellen/ })
    .click();
  await expect(page.getByTestId("context-panel")).toBeVisible();
  await expect(
    page.getByTestId("context-panel").locator(".panel-header h2"),
  ).toHaveText("Knoten knüpfen");
  await expect(page.getByTestId("map-welcome")).toHaveCount(0);
});

test("storage failure and existing tools do not block the map", async ({
  page,
}) => {
  await page.addInitScript(() => {
    Storage.prototype.getItem = () => {
      throw new Error("storage unavailable");
    };
    Storage.prototype.setItem = () => {
      throw new Error("storage unavailable");
    };
  });
  await mockApiResponses(page);
  await page.goto("/map");
  await expect(page.getByTestId("map-welcome")).toBeVisible();
  await page.getByTestId("tool-fan-find").click();
  await expect(page.getByTestId("map-welcome")).toHaveCount(0);
  await expect(
    page.getByRole("combobox", { name: "Suchbegriff" }),
  ).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(page.getByTestId("search-overlay")).toHaveCount(0);
  await expect(
    page.getByRole("button", { name: "Karte kennenlernen" }),
  ).toBeVisible();
});

test("deep-linked search has priority over the introduction", async ({
  page,
}) => {
  await mockApiResponses(page);
  await page.goto("/map?lens=search");
  await expect(page.getByTestId("search-overlay")).toBeVisible();
  await expect(page.getByTestId("map-welcome")).toHaveCount(0);
  expect(await page.evaluate((k) => localStorage.getItem(k), key)).toBeNull();
  await page.goto("/map");
  await expect(page.getByTestId("map-welcome")).toBeVisible();
});

test("anonymous offering reaches the real login page", async ({ page }) => {
  await mockApiResponses(page);
  await page.goto("/map");
  await page
    .getByTestId("map-welcome")
    .getByRole("link", { name: /Eintrag erstellen/ })
    .click();
  await expect(page).toHaveURL(/\/login$/);
  await expect(page.getByTestId("login-page")).toBeVisible();
  await page.goBack();
  await expect(page.getByTestId("map-welcome")).toBeVisible();
});

test("participation opens the existing decisions page", async ({ page }) => {
  await mockApiResponses(page);
  await page.goto("/map");
  await page
    .getByTestId("map-welcome")
    .getByRole("link", { name: /Anträge ansehen/ })
    .click();
  await expect(page).toHaveURL(new RegExp("/antraege$"));
  await expect(page.getByTestId("applications-page")).toBeVisible();
});

for (const viewport of [
  { width: 390, height: 844 },
  { width: 1180, height: 820 },
]) {
  test(`first-visit help leaves map markers clickable at ${viewport.width}px`, async ({
    page,
  }) => {
    await page.setViewportSize(viewport);
    await mockApiResponses(page);
    await page.goto("/map");
    await expect(page.getByTestId("map-welcome")).toBeVisible();
    await page.waitForFunction(
      () => (window as any).__TEST_MAP__ !== undefined,
    );
    await page.evaluate(() => {
      (window as any).__TEST_MAP__.jumpTo({
        center: [10.060228407382967, 53.558894813662505],
        zoom: 14,
      });
    });
    if (viewport.width === 390) {
      // Camera jump alone is not a user gesture; a real map interaction
      // outside the nonmodal introduction dismisses it before selection.
      await page.locator("#map").click({
        position: { x: viewport.width - 6, y: viewport.height / 2 },
      });
      await expect(page.getByTestId("map-welcome")).toHaveCount(0);
    }
    const marker = page
      .locator('.map-marker[data-marker-category="node"]')
      .first();
    await expect(marker).toBeVisible();
    await marker.click({ timeout: 5000 });
    await expect(page.getByTestId("context-panel")).toBeVisible();
  });
}

test("first-visit help grid does not intercept a Garnrolle marker", async ({
  page,
}) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await mockApiResponses(page);
  await page.goto("/map");
  await expect(page.getByTestId("map-welcome")).toBeVisible();
  await page.waitForFunction(() => (window as any).__TEST_MAP__ !== undefined);
  await page.evaluate(() => {
    (window as any).__TEST_MAP__.jumpTo({
      center: [10.060228407382967, 53.558894813662505],
      zoom: 14,
    });
  });
  // The mobile user has interacted with the map to move the camera;
  // the existing nonmodal introduction must then yield the marker targets.
  await page.locator("#map").click({ position: { x: 384, y: 422 } });
  await expect(page.getByTestId("map-welcome")).toHaveCount(0);
  const marker = page
    .locator('.map-marker[data-marker-category="account"]')
    .first();
  await expect(marker).toBeVisible();
  await marker.click({ timeout: 5000 });
  await expect(page.getByTestId("context-panel")).toBeVisible();
});

test("map interaction dismisses without returning or taking focus", async ({
  page,
}) => {
  await mockApiResponses(page);
  await page.goto("/map");
  await expect(page.getByTestId("map-welcome")).toBeVisible();
  await page.locator("#map").click({ position: { x: 20, y: 120 } });
  await expect(page.getByTestId("map-welcome")).toHaveCount(0);
  const recall = page.getByRole("button", { name: "Karte kennenlernen" });
  await expect(recall).not.toBeFocused();
  await recall.click();
  await expect(
    page.getByTestId("map-welcome").getByRole("button", { name: /Suchen/ }),
  ).toBeFocused();
});

for (const viewport of [
  { width: 320, height: 640 },
  { width: 390, height: 844 },
  { width: 641, height: 600 },
  { width: 768, height: 600 },
  { width: 820, height: 1180 },
  { width: 1180, height: 820 },
]) {
  test(`compact introduction exposes all actions without scrolling at ${viewport.width}px`, async ({
    page,
  }) => {
    await page.setViewportSize(viewport);
    await mockApiResponses(page);
    await page.goto("/map");
    const welcome = page.getByTestId("map-welcome");
    await expect(welcome).toBeVisible();
    const geometry = await welcome.evaluate((element) => {
      const card = element.getBoundingClientRect();
      const bounds = element.parentElement!.getBoundingClientRect();
      const terms = element.querySelector(".terms")!.getBoundingClientRect();
      const inside = (r: DOMRect) =>
        r.top >= card.top - 1 &&
        r.bottom <= card.bottom + 1 &&
        r.left >= card.left - 1 &&
        r.right <= card.right + 1;
      const overlaps = (a: DOMRect, b: DOMRect) =>
        a.x < b.right && a.right > b.x && a.y < b.bottom && a.bottom > b.y;
      return {
        scroll: element.scrollHeight - element.clientHeight,
        targetsFit: [...element.querySelectorAll("button,a,summary")].every(
          (target) => {
            const r = target.getBoundingClientRect();
            return r.width >= 44 && r.height >= 44 && inside(r);
          },
        ),
        termsFit: inside(terms),
        obstructedControls: [
          ".topbar",
          ".maplibregl-ctrl-bottom-right",
          '[data-testid="tool-fan-dock"]',
        ].filter((selector) => {
          const target = document.querySelector(selector);
          return target && overlaps(bounds, target.getBoundingClientRect());
        }),
      };
    });
    expect(geometry.scroll).toBeLessThanOrEqual(1);
    expect(geometry.targetsFit).toBe(true);
    expect(geometry.termsFit).toBe(true);
    expect(geometry.obstructedControls).toEqual([]);
    await expect(
      welcome.getByRole("heading", { name: "Finden, teilen, mitentscheiden" }),
    ).toBeVisible();
    for (const term of ["Garnrolle", "Knoten", "Faden"]) {
      await expect(
        welcome.locator(".terms").getByText(term, { exact: true }),
      ).toBeVisible();
    }
    await expect(
      welcome.getByRole("link", { name: /Eintrag erstellen/ }),
    ).toContainText("Zuerst anmelden");
    await expect(
      page.getByRole("button", { name: "Später entdecken" }),
    ).toHaveCount(0);
  });
}

for (const viewport of [
  { width: 320, height: 640 },
  { width: 390, height: 844 },
  { width: 568, height: 320 },
  { width: 820, height: 1180 },
  { width: 1180, height: 820 },
]) {
  test(`Gewebezeichen are optional and readable at ${viewport.width}px`, async ({
    page,
  }) => {
    await page.setViewportSize(viewport);
    await mockApiResponses(page);
    await page.goto("/map");
    const welcome = page.getByTestId("map-welcome");
    const signs = welcome.locator("details");
    const toggle = signs.locator("summary");
    const descriptions = signs.locator("dl");
    await expect(toggle).toHaveAccessibleName(/Gewebezeichen erklären/);
    await expect(descriptions).toBeHidden();
    await expect(signs).not.toHaveAttribute("open", "");
    await toggle.focus();
    await toggle.press("Enter");
    await expect(signs).toHaveAttribute("open", "");
    await expect(descriptions).toBeVisible();
    await expect(toggle).toBeFocused();
    for (const term of [
      "Garnrolle",
      "Knüpfkern",
      "Gesprächsring",
      "Äußere Antragsbögen",
      "Stimmstiche",
      "Fäden",
      "Farben",
    ]) {
      await expect(descriptions.locator("dt", { hasText: term })).toBeVisible();
    }
    await expect(descriptions).toContainText(
      "Die Zahl am Stapel zählt Garnrollen",
    );
    await expect(descriptions).toContainText("Durchmesser");
    await expect(descriptions).toContainText("keinen Verfahrensstatus");
    await expect(descriptions).toContainText("jeweiligen Antragsbogen");
    await expect(descriptions).toContainText(
      "nicht jede einzelne vergangene Handlung",
    );
    const note = signs.locator(".sign-note");
    await note.scrollIntoViewIfNeeded();
    await expect(note).toBeInViewport();
    const geometry = await welcome.evaluate((element) => {
      const card = element.getBoundingClientRect();
      const bounds = element.parentElement!.getBoundingClientRect();
      const overlaps = (a: DOMRect, b: DOMRect) =>
        a.x < b.right && a.right > b.x && a.y < b.bottom && a.bottom > b.y;
      return {
        withinViewport:
          card.left >= 0 &&
          card.right <= innerWidth &&
          card.top >= 0 &&
          card.bottom <= innerHeight,
        noHorizontalOverflow: element.scrollWidth <= element.clientWidth + 1,
        boundedHeight: card.height <= Math.min(200, innerHeight * 0.32) + 1,
        obstructedControls: [
          ".topbar",
          ".maplibregl-ctrl-bottom-right",
          '[data-testid="tool-fan-dock"]',
        ].filter((selector) => {
          const target = document.querySelector(selector);
          return target && overlaps(bounds, target.getBoundingClientRect());
        }),
      };
    });
    expect(geometry.withinViewport).toBe(true);
    expect(geometry.noHorizontalOverflow).toBe(true);
    expect(geometry.boundedHeight).toBe(true);
    expect(geometry.obstructedControls).toEqual([]);
    await toggle.press("Space");
    await expect(descriptions).toBeHidden();
    await toggle.click();
    await expect(descriptions).toBeVisible();
    await page.keyboard.press("Escape");
    const recall = page.getByRole("button", { name: "Karte kennenlernen" });
    await expect(recall).toBeFocused();
    await recall.press("Enter");
    await expect(descriptions).toBeHidden();
    await expect(welcome.getByRole("button", { name: "Suchen" })).toBeFocused();
  });
}
