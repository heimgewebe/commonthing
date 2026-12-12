import { readFileSync } from "node:fs";
import { expect, test, type Page } from "@playwright/test";
import { mockApiResponses } from "./fixtures/mockApi";
import { demoNodes } from "../src/lib/demo/demoData";
import { centerDemoNode } from "./fixtures/mapCamera";
import { activateToolFanAction } from "./fixtures/toolFan";

type ManifestRecord = {
  file?: string;
  name?: string;
};

function emittedFile(
  manifest: Record<string, ManifestRecord>,
  identity: { source: string; name: string },
) {
  const direct = manifest[identity.source]?.file;
  if (direct) return direct;

  const matches = Object.values(manifest).filter(
    (record) =>
      record.name === identity.name && typeof record.file === "string",
  );
  if (matches.length !== 1) {
    throw new Error(
      `expected one manifest entry for ${identity.source} (${identity.name}), found ${matches.length}`,
    );
  }
  return matches[0].file as string;
}

test("keeps interaction-only map chunks outside the startup request path", async ({
  page,
}) => {
  await mockApiResponses(page);
  const requested = new Set<string>();
  page.on("request", (request) => {
    requested.add(new URL(request.url()).pathname.replace(/^\//, ""));
  });

  await page.goto("/map");
  await page.waitForFunction(
    () => Boolean((window as any).__TEST_MAP__),
    null,
    {
      timeout: 15_000,
    },
  );
  await centerDemoNode(page);
  const marker = page
    .locator('.map-marker[data-marker-category="node"]')
    .first();
  await expect(marker).toBeVisible();

  const manifest = JSON.parse(
    readFileSync(".svelte-kit/output/client/.vite/manifest.json", "utf8"),
  ) as Record<string, ManifestRecord>;
  const searchFile = emittedFile(manifest, {
    source: "src/lib/components/SearchOverlay.svelte",
    name: "SearchOverlay",
  });
  const contextFile = emittedFile(manifest, {
    source: "src/lib/components/ContextPanel.svelte",
    name: "ContextPanel",
  });

  expect(requested.has(searchFile)).toBe(false);
  expect(requested.has(contextFile)).toBe(false);

  await activateToolFanAction(page, "find");
  await expect(page.getByTestId("search-overlay")).toBeVisible();
  await expect.poll(() => requested.has(searchFile)).toBe(true);

  await page.keyboard.press("Escape");
  await marker.click();
  await expect(page.getByTestId("context-panel")).toBeVisible();
  await expect.poll(() => requested.has(contextFile)).toBe(true);
});

async function verifyMapFallback(
  page: Page,
  interaction: "keyboard" | "touch",
) {
  await mockApiResponses(page);

  const manifest = JSON.parse(
    readFileSync(".svelte-kit/output/client/.vite/manifest.json", "utf8"),
  ) as Record<string, ManifestRecord>;
  const nodesFile = emittedFile(manifest, {
    source: "src/lib/map/overlay/nodes.ts",
    name: "nodes",
  });

  // The list must stay usable independently of the map runtime.
  await page.route("**/api/public/nodes*", (route) =>
    route.fulfill({
      json: {
        items: [
          {
            id: "fallback-node",
            title: "Gemeinschaftswerkstatt",
            kind: "Project",
            summary: "Ein gemeinschaftliches Vorhaben",
            location: null,
            search_visibility: "public",
          },
        ],
        page: { limit: 50, next_cursor: null, has_more: false },
      },
    }),
  );

  // The map runtime is imported early; failing it must not strand the overlay.
  await page.route(`**/${nodesFile}`, (route) => route.abort());

  await page.goto("/map");

  const error = page.getByTestId("map-init-error");
  await expect(error).toBeVisible({ timeout: 15_000 });
  await expect(error).toHaveAttribute("role", "alert");
  await expect(page.getByTestId("map-init-error-retry")).toBeVisible();
  await expect(page.locator(".loading-overlay")).toHaveCount(0);

  const listLink = error.getByRole("link", {
    name: "Einträge als Liste öffnen",
  });
  await expect(listLink).toHaveAttribute("href", "/commons");
  await expect(page.getByTestId("map-welcome")).toHaveCount(0);
  if (interaction === "touch") {
    await listLink.tap();
  } else {
    await listLink.focus();
    await page.keyboard.press("Enter");
  }
  await expect(page).toHaveURL(/\/commons\/?$/);
  await expect(
    page.getByRole("link", { name: "Gemeinschaftswerkstatt" }),
  ).toBeVisible();
}

test("replaces the loading state with a recoverable error when the map runtime chunk fails", async ({
  page,
}) => {
  await verifyMapFallback(page, "keyboard");
});

test("a list search survives opening a result and returning without WebGL", async ({
  page,
}) => {
  await mockApiResponses(page);
  await page.addInitScript(() => {
    HTMLCanvasElement.prototype.getContext = new Proxy(
      HTMLCanvasElement.prototype.getContext,
      {
        apply(getContext, canvas, args) {
          if (["webgl", "experimental-webgl", "webgl2"].includes(args[0]))
            return null;
          return Reflect.apply(getContext, canvas, args);
        },
      },
    );
  });
  const node = demoNodes[0];
  const term = "Fair-Schenk";
  await page.route("**/api/search?**", (route) =>
    route.fulfill({
      json: {
        items:
          new URL(route.request().url()).searchParams.get("q") === term
            ? [node]
            : [],
        mode: "hybrid",
        generation_id: "result-return",
        offset: 0,
      },
    }),
  );

  await page.goto("/commons");
  const input = page.getByLabel("Knoten suchen");
  await input.fill(term);
  await page.getByRole("button", { name: "Suchen", exact: true }).click();
  const result = page.getByRole("link", { name: node.title, exact: true });
  await expect(result).toBeVisible();
  await input.fill("noch nicht abgesendet");
  await result.click();

  await expect(page).toHaveURL(new RegExp(`/map\\?focus=node:${node.id}$`));
  const detail = page.getByTestId("context-panel");
  await expect(detail).toContainText(node.title);
  await expect(page.getByTestId("search-overlay")).toBeHidden();
  await page.keyboard.press("Escape");
  await expect(detail).toBeHidden();
  await page.getByRole("link", { name: "Einträge als Liste öffnen" }).click();
  await expect(page).toHaveURL(/\/commons\/?$/);
  await expect(input).toHaveValue(term);
  await expect(result).toBeVisible();
  await expect(
    page.getByRole("heading", { name: `Suchergebnisse für „${term}“` }),
  ).toBeVisible();
  const saved = await page.evaluate(() =>
    JSON.stringify([history.state, { ...localStorage }, { ...sessionStorage }]),
  );
  expect(saved).not.toContain(term);
});

test("browser Back restores the chosen list link without stealing newly moved focus", async ({
  page,
}) => {
  await page.setViewportSize({ width: 320, height: 680 });
  await mockApiResponses(page);
  const target = { ...demoNodes[0], search_visibility: "public" };
  const items = [
    {
      ...target,
      id: "77af0a39-a5bd-4b6a-9fd8-653822f830bf",
      title: "Werkstatt",
      summary: "",
      kind: "event",
    },
    target,
  ];
  let pause: Promise<void> | undefined;
  let resume!: () => void;
  await page.route("**/api/public/nodes*", async (route) => {
    if (pause) await pause;
    await route.fulfill({
      json: { items, page: { limit: 50, next_cursor: null, has_more: false } },
    });
  });
  await page.goto("/commons");
  const link = page.getByRole("link", { name: items[1].title, exact: true });
  await expect(link).toBeVisible();
  const controls = page.locator(
    "main nav a, main form input, main form button, main li a",
  );
  await expect(controls).toHaveCount(6);
  expect(
    await controls.evaluateAll((els) =>
      els.every((el) => {
        const rect = el.getBoundingClientRect();
        return rect.width >= 44 && rect.height >= 44;
      }),
    ),
  ).toBe(true);
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
  const open = async () => {
    await link.press("Enter");
    await expect(page.getByTestId("context-panel")).toContainText(
      items[1].title,
    );
  };
  await expect(page.getByRole("link", { name: "Werkstatt" })).toContainText(
    "Ereignis",
  );
  const unsubmitted = "neu eingegeben";
  const accidental: string[] = [];
  page.on("request", (request) => {
    const url = new URL(request.url());
    if (
      url.pathname === "/api/search" &&
      url.searchParams.get("q") === unsubmitted
    )
      accidental.push(url.pathname);
  });
  await page.getByLabel("Knoten suchen").fill(unsubmitted);
  await link.locator("span").click();
  const panel = page.getByTestId("context-panel");
  await expect(panel).toContainText(items[1].title);
  await panel.getByRole("button", { name: "Schließen", exact: true }).click();
  await expect(page).not.toHaveURL(/focus=/);
  await page.goBack();
  await expect(page.getByLabel("Knoten suchen")).toHaveValue("");
  await expect(link).toBeFocused();
  expect(accidental).toEqual([]);
  await page.keyboard.press("Shift+Tab");
  await expect(
    page.getByRole("link", { name: items[0].title, exact: true }),
  ).toBeFocused();
  await open();
  pause = new Promise<void>((resolve) => {
    resume = resolve;
  });
  const search = page.getByLabel("Knoten suchen");
  try {
    await page.goBack();
    await expect(page.getByText("Knoten werden geladen…")).toBeVisible();
    await search.focus();
  } finally {
    resume();
  }
  await expect(link).toBeVisible();
  await expect(search).toBeFocused();
});

test("profile search retains its term when switching to the node list and back", async ({
  page,
}) => {
  await mockApiResponses(page);
  const term = "weltgewebeknoten1";
  await page.route("**/api/search?**", (route) =>
    route.fulfill({
      json: {
        items: [],
        mode: "hybrid",
        generation_id: "profile-return",
        offset: 0,
      },
    }),
  );
  await page.goto("/map?lens=search");
  const overlay = page.getByTestId("search-overlay");
  await overlay.locator("input").fill(term);
  await expect(overlay).toContainText(term);
  await overlay.getByRole("link", { name: /Knotenliste/ }).click();
  await expect(
    page.getByRole("heading", { name: `Suchergebnisse für „${term}“` }),
  ).toBeVisible();
  await expect(page.getByText(/Keine Knoten gefunden/)).toContainText(
    "Garnrolle",
  );
  await page.getByRole("link", { name: "Auf Karte weitersuchen" }).click();
  await expect(overlay.locator("input")).toHaveValue(term);
  await expect(overlay).toContainText(term);
  expect(page.url()).not.toContain(term);
});

test.describe("mobile map fallback", () => {
  test.use({
    viewport: { width: 390, height: 844 },
    hasTouch: true,
    isMobile: true,
  });

  test("first-visit welcome cannot cover the fallback touch target", async ({
    page,
  }) => {
    await verifyMapFallback(page, "touch");
  });
});
