import { expect, test } from "@playwright/test";
import {
  demoAccounts,
  demoNodes,
  demoWebgemeindezentren,
} from "../src/lib/demo/demoData";
import { mockApiResponses, mockListResponse } from "./fixtures/mockApi";
import { waitForMapReady } from "./fixtures/mapReady";

const anchor = demoNodes[0].location;
const otherNodeId = "8f8a1d16-0fcb-4354-a27b-b7cfe14e121e";
const nearbyNodeId = "aae87a58-6548-4467-a4f5-399c9406df85";
const secondNode = {
  ...demoNodes[0],
  id: otherNodeId,
  title: "Zweites öffentliches Gut",
};
const nearbyNode = {
  ...demoNodes[0],
  id: nearbyNodeId,
  title: "Naher, anderer Ort",
  location: { lat: anchor.lat + 0.018, lon: anchor.lon + 0.018 },
};
const account = {
  ...demoAccounts[0],
  public_pos: { ...anchor },
  location: { ...anchor },
};
const center = { ...demoWebgemeindezentren[0], location: { ...anchor } };

async function overlappingMap(
  page: import("@playwright/test").Page,
  accounts: (typeof account)[] = [account],
) {
  await mockApiResponses(page);
  await page.route("**/api/nodes*", async (route) => {
    if (
      route.request().method() !== "GET" ||
      new URL(route.request().url()).pathname !== "/api/nodes"
    ) {
      await route.fallback();
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(
        mockListResponse(route.request().url(), [
          demoNodes[0],
          secondNode,
          nearbyNode,
        ]),
      ),
    });
  });
  await page.route("**/api/accounts*", async (route) => {
    if (
      route.request().method() !== "GET" ||
      new URL(route.request().url()).pathname !== "/api/accounts"
    ) {
      await route.fallback();
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(mockListResponse(route.request().url(), accounts)),
    });
  });
  await page.route("**/api/webgemeindezentren*", async (route) => {
    if (
      route.request().method() !== "GET" ||
      new URL(route.request().url()).pathname !== "/api/webgemeindezentren"
    ) {
      await route.fallback();
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(mockListResponse(route.request().url(), [center])),
    });
  });
  await page.goto("/map");
  await waitForMapReady(page);
  await expect(
    page.getByTestId(`marker-node-${demoNodes[0].id}`),
  ).toBeInViewport({
    ratio: 0.5,
  });
}

async function anchorScreenPoint(page: import("@playwright/test").Page) {
  return await page.evaluate(({ lat, lon }) => {
    const map = window.__TEST_MAP__ as unknown as
      | { project(coords: [number, number]): { x: number; y: number } }
      | undefined;
    if (!map) throw new Error("no map");
    const marker = map.project([lon, lat]);
    const box = document.querySelector("#map")?.getBoundingClientRect();
    if (!box) throw new Error("no viewport");
    return { x: box.x + marker.x, y: box.y + marker.y };
  }, anchor);
}

test("real pointer selects each co-located node, Garnrolle and center through one chooser", async ({
  page,
}) => {
  await overlappingMap(page);
  const point = await anchorScreenPoint(page);
  const targetAtPoint = await page.evaluate(
    ({ x, y }) =>
      document
        .elementFromPoint(x, y)
        ?.closest(".map-marker")
        ?.getAttribute("data-id"),
    point,
  );
  expect([
    demoNodes[0].id,
    otherNodeId,
    nearbyNodeId,
    account.id,
    center.id,
  ]).toContain(targetAtPoint);

  await page.mouse.click(point.x, point.y);
  const chooser = page.getByTestId("map-object-chooser");
  await expect(chooser).toBeVisible();
  await expect(chooser).toContainText(
    "5 Objekte zur Auswahl, davon 1 Garnrolle",
  );
  for (const id of [demoNodes[0].id, otherNodeId, account.id, center.id]) {
    await expect(page.getByTestId(`choose-map-object-${id}`)).toBeVisible();
  }
  await expect(
    chooser.locator("button.map-object-chooser__item").first(),
  ).toBeFocused();
  await page.getByTestId(`choose-map-object-${otherNodeId}`).click();
  await expect(chooser).toHaveCount(0);
  await expect(page.getByTestId("context-panel")).toContainText(
    secondNode.title,
  );

  // Same-screen hit-box collision does not create a new geographic address.
  const canvasNode = page.getByTestId(`marker-node-${otherNodeId}`);
  await expect(canvasNode).toHaveAttribute("data-id", otherNodeId);
});

test("choosing an overlap restores marker keyboard focus after closing the panel", async ({
  page,
}) => {
  await overlappingMap(page);
  const point = await anchorScreenPoint(page);
  await page.mouse.click(point.x, point.y);
  const chooser = page.getByTestId("map-object-chooser");
  await expect(chooser).toBeVisible();
  const choice = page.getByTestId(`choose-map-object-${otherNodeId}`);
  await choice.focus();
  await page.keyboard.press("Enter");
  const panel = page.getByTestId("context-panel");
  await expect(panel).toContainText(secondNode.title);
  await expect(chooser).toHaveCount(0);
  await page.keyboard.press("Escape");
  await expect(panel).toHaveCount(0);
  await expect(page.getByTestId(`marker-node-${otherNodeId}`)).toBeFocused();
});

test("zoom separates nearby locations; Escape and keyboard access work", async ({
  page,
}) => {
  await overlappingMap(page);
  const point = await anchorScreenPoint(page);
  await page.mouse.click(point.x, point.y);
  const chooser = page.getByTestId("map-object-chooser");
  await expect(chooser).toBeVisible();

  // Escape restores focus to the original mapped marker.
  await page.keyboard.press("Escape");
  await expect(chooser).toHaveCount(0);

  await page.evaluate(({ lat, lon }) => {
    window.__TEST_MAP__?.jumpTo({ center: [lon, lat], zoom: 16 });
  }, anchor);
  await expect(
    page.getByTestId(`marker-node-${demoNodes[0].id}`),
  ).toBeInViewport({
    ratio: 0.5,
  });
  const zoomed = await anchorScreenPoint(page);
  await page.mouse.click(zoomed.x, zoomed.y);
  await expect(chooser).toBeVisible();
  await expect(
    page.getByTestId(`choose-map-object-${nearbyNodeId}`),
  ).toHaveCount(0);
  await page.keyboard.press("Enter");
  await expect(chooser).toHaveCount(0);
  await expect(page.getByTestId("context-panel")).toBeVisible();
});

test("panning the map closes an obsolete screen-space object choice", async ({
  page,
}) => {
  await overlappingMap(page);
  const point = await anchorScreenPoint(page);
  await page.mouse.click(point.x, point.y);
  const chooser = page.getByTestId("map-object-chooser");
  await expect(chooser).toBeVisible();
  await page.evaluate(() => {
    window.__TEST_MAP__?.jumpTo({ center: [12.5, 50], zoom: 5 });
  });
  await expect(chooser).toHaveCount(0);
});

test("focused marker Enter opens its detail directly despite nearby overlapping objects", async ({
  page,
}) => {
  await overlappingMap(page);
  const marker = page.getByTestId(`marker-node-${demoNodes[0].id}`);
  await marker.focus();
  await page.keyboard.press("Enter");
  await expect(page.getByTestId("context-panel")).toContainText(
    demoNodes[0].title,
  );
  await expect(page.getByTestId("map-object-chooser")).toHaveCount(0);
});

test.describe("touchscreen emulation, not physical iPad Safari", () => {
  test.use({ hasTouch: true, viewport: { width: 820, height: 1180 } });

  test("a nearby spool is counted separately from the tapped stack", async ({
    page,
  }) => {
    await page.setViewportSize({ width: 320, height: 680 });
    const same = {
      ...account,
      id: "bff8798f-54f4-4a28-bcac-a54493ca04f1",
      title: "Weitere Garnrolle im Stapel",
    };
    const nearby = {
      ...account,
      id: "9f1e89d3-6992-41eb-90ad-bbb4887cbbc8",
      title: "Anderer Ort",
      public_pos: { ...nearbyNode.location },
      location: { ...nearbyNode.location },
    };
    await overlappingMap(page, [account, same, nearby]);
    const stack = page.locator(".marker-household-stack");
    await expect(stack).toHaveAttribute("data-household-count", "2");
    await stack.tap();
    const chooser = page.getByTestId("map-object-chooser");
    await expect(chooser).toContainText(
      "7 Objekte zur Auswahl · 2 Garnrollen im Stapel, 1 daneben",
    );
    expect(
      await chooser.evaluate((el) => el.scrollWidth <= el.clientWidth),
    ).toBe(true);
    const panel = page.getByTestId("context-panel");
    await page.waitForFunction(() => {
      const map = window.__TEST_MAP__ as
        | (NonNullable<typeof window.__TEST_MAP__> & { isMoving(): boolean })
        | undefined;
      return Boolean(map && !map.isMoving());
    });
    const camera = () =>
      page.evaluate(() => {
        const map = window.__TEST_MAP__!;
        const center = map.getCenter();
        return [map.getZoom(), center.lng, center.lat];
      });
    const origin = await camera();
    // A choice from the current screen-space group is not a request to
    // navigate elsewhere. Preserve every choice through open and close.
    const targets = [
      nearby,
      account,
      same,
      demoNodes[0],
      secondNode,
      nearbyNode,
      center,
    ];
    for (const [index, target] of targets.entries()) {
      if (index > 0) {
        // Separate distinct user taps from the map's double-tap gesture.
        // The immediate synthetic sequence can suppress the click event.
        await page.waitForTimeout(400);
        await stack.tap();
      }
      await expect(chooser).toContainText(
        "7 Objekte zur Auswahl · 2 Garnrollen im Stapel, 1 daneben",
      );
      await page.getByTestId("choose-map-object-" + target.id).tap();
      await expect(panel).toContainText(target.title);
      await panel
        .getByRole("button", { name: /^Schließen/ })
        .first()
        .tap();
      await expect(panel).toHaveCount(0);
      await page.waitForFunction(() => {
        const map = window.__TEST_MAP__ as
          | (NonNullable<typeof window.__TEST_MAP__> & { isMoving(): boolean })
          | undefined;
        return Boolean(map && !map.isMoving());
      });
      expect(await camera(), "chooser detail changed the map camera").toEqual(
        origin,
      );
    }
  });

  test("ordinary touch on a household stacked over a node opens the shared chooser", async ({
    page,
  }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    const neighbour = {
      ...account,
      id: "bff8798f-54f4-4a28-bcac-a54493ca04f1",
      title: "Weitere Garnrolle am selben Haus",
    };
    await overlappingMap(page, [account, neighbour]);
    const point = await anchorScreenPoint(page);
    const top = await page.evaluate(
      ({ x, y }) =>
        document.elementFromPoint(x, y)?.closest(".map-marker")?.className,
      point,
    );
    expect(top).toContain("marker-household-stack");

    // Normal mobile touch has no Alt key; the top household must not hide
    // the distinct node and community centre sharing its exact map anchor.
    await page.touchscreen.tap(point.x, point.y);
    const chooser = page.getByTestId("map-object-chooser");
    await expect(chooser).toBeVisible();
    await expect(chooser).toContainText(
      "6 Objekte zur Auswahl, davon 2 Garnrollen",
    );
    for (const id of [
      demoNodes[0].id,
      otherNodeId,
      account.id,
      neighbour.id,
      center.id,
    ]) {
      await expect(page.getByTestId("choose-map-object-" + id)).toBeVisible();
    }
    await page.getByTestId("choose-map-object-" + demoNodes[0].id).tap();
    await expect(chooser).toHaveCount(0);
    await expect(page.getByTestId("context-panel")).toContainText(
      demoNodes[0].title,
    );
  });

  test("touch on a covered marker exposes all authorized object choices", async ({
    page,
  }) => {
    await overlappingMap(page);
    const point = await anchorScreenPoint(page);
    await page.touchscreen.tap(point.x, point.y);
    const chooser = page.getByTestId("map-object-chooser");
    await expect(chooser).toBeVisible();
    await page.getByTestId(`choose-map-object-${account.id}`).tap();
    await expect(chooser).toHaveCount(0);
    await expect(page.getByTestId("context-panel")).toContainText(
      account.title,
    );
  });
});
