import { test, expect } from "@playwright/test";
import { mockApiResponses } from "./fixtures/mockApi";
import { EDGE_VISUAL_STYLE } from "../src/lib/map/overlay/edges";
import {
  gradeColorExpression,
  gradeMapCanvasColor,
} from "../src/lib/map/canvasColorGrade";
import { waitForMapReady } from "./fixtures/mapReady";
import { demoEdges, demoNodes, demoAccounts } from "../src/lib/demo/demoData";

for (const mode of [
  "available",
  "unavailable",
  "mismatch",
  "hidden",
] as const) {
  test(
    "visible thread and its current endpoints: " + mode,
    async ({ page }) => {
      await mockApiResponses(page);
      if (mode === "available")
        await page.setViewportSize({ width: 390, height: 844 });
      const edge = demoEdges[0];
      const account = demoAccounts[0];
      const node = demoNodes[0];
      let reads = 0;
      await page.route("**/api/edges/" + edge.id, async (route) => {
        reads++;
        if (mode === "unavailable") return route.fulfill({ status: 404 });
        return route.fulfill({
          json: {
            ...edge,
            source_details:
              mode === "hidden"
                ? null
                : {
                    id: mode === "mismatch" ? node.id : account.id,
                    title: account.title,
                  },
            target_details: { id: node.id, title: node.title },
          },
        });
      });
      await page.goto("/map");
      await waitForMapReady(page);
      await page.getByTestId("marker-node-" + node.id).press("Enter");
      const panel = page.getByTestId("context-panel");
      await panel.getByRole("button", { name: "Faden öffnen" }).click();
      const thread = panel.getByRole("region", { name: "Fadenverlauf" });
      if (mode === "available") {
        const openSource = thread.getByRole("button", {
          name: "Ursprung öffnen · " + account.title,
        });
        await openSource.focus();
        await openSource.press("Enter");
        await expect(panel.getByTestId("account-heading")).toContainText(
          account.title,
        );
        await panel.getByRole("button", { name: "Zurück zum Faden" }).click();
        await thread
          .getByRole("button", { name: "Ziel öffnen · " + node.title })
          .click();
        await expect(panel).toContainText(node.title);
        expect(reads).toBe(2);
      } else {
        await expect(thread).toContainText(
          mode === "unavailable"
            ? "nicht mehr verfügbar"
            : "Ursprung nicht verfügbar",
        );
        await expect(thread).not.toContainText(account.title);
        await expect(thread).not.toContainText(account.id);
        await expect(
          thread.getByRole("button", { name: /Ursprung öffnen/ }),
        ).toHaveCount(0);
        expect(reads).toBe(1);
      }
    },
  );
}

test.describe("Edge visibility on load", () => {
  test("edges are rendered after map load without filter toggle", async ({
    page,
  }) => {
    await mockApiResponses(page);

    await page.goto("/map");
    await waitForMapReady(page);

    // Wait for the map to fully load (including style)
    await page.waitForFunction(
      () => {
        const m = (window as any).__TEST_MAP__;
        return m && typeof m.isStyleLoaded === "function" && m.isStyleLoaded();
      },
      undefined,
      { timeout: 15000 },
    );

    // Wait for the yarn stack: shadow, body and highlight for legacy edges.
    await page.waitForFunction(
      () => {
        const m = (window as any).__TEST_MAP__;
        return (
          m &&
          m.getLayer("edges-layer") !== undefined &&
          m.getLayer("edges-shadow-layer") !== undefined &&
          m.getLayer("edges-highlight-layer") !== undefined
        );
      },
      undefined,
      { timeout: 5000 },
    );

    await page.waitForFunction(
      () => {
        const m = (window as any).__TEST_MAP__;
        const source = m?.getSource("edges-source");
        return (source?.serialize?.()?.data?.features?.length ?? 0) > 0;
      },
      undefined,
      { timeout: 10_000 },
    );

    // Verify the full rendering pipeline: source exists, layers exist, features are populated
    const edgeState = await page.evaluate(() => {
      const m = (window as any).__TEST_MAP__;
      if (!m)
        return {
          source: false,
          layer: false,
          shadowLayer: false,
          highlightLayer: false,
          featureCount: 0,
        };

      const source = m.getSource("edges-source");
      const layer = m.getLayer("edges-layer");
      const shadowLayer = m.getLayer("edges-shadow-layer");
      const highlightLayer = m.getLayer("edges-highlight-layer");

      let shadowColor = null;
      let shadowWidth = null;
      let shadowOpacity = null;
      let mainOpacity = null;
      let shadowBlur = null;
      let mainColor = null;
      let mainWidth = null;
      let highlightColor = null;
      let highlightWidth = null;
      let isUnderMain = false;
      let highlightAboveMain = false;

      let shadowDasharray = null;
      let mainDasharray = null;
      let highlightDasharray = null;

      if (shadowLayer && layer && highlightLayer) {
        shadowColor = m.getPaintProperty("edges-shadow-layer", "line-color");
        shadowWidth = m.getPaintProperty("edges-shadow-layer", "line-width");
        shadowOpacity = m.getPaintProperty(
          "edges-shadow-layer",
          "line-opacity",
        );
        mainOpacity = m.getPaintProperty("edges-layer", "line-opacity");
        shadowBlur = m.getPaintProperty("edges-shadow-layer", "line-blur");
        mainColor = m.getPaintProperty("edges-layer", "line-color");
        mainWidth = m.getPaintProperty("edges-layer", "line-width");
        highlightColor = m.getPaintProperty(
          "edges-highlight-layer",
          "line-color",
        );
        highlightWidth = m.getPaintProperty(
          "edges-highlight-layer",
          "line-width",
        );
        shadowDasharray = m.getPaintProperty(
          "edges-shadow-layer",
          "line-dasharray",
        );
        mainDasharray = m.getPaintProperty("edges-layer", "line-dasharray");
        highlightDasharray = m.getPaintProperty(
          "edges-highlight-layer",
          "line-dasharray",
        );

        const styleLayers = m.getStyle().layers;
        if (styleLayers) {
          const shadowIndex = styleLayers.findIndex(
            (l: any) => l.id === "edges-shadow-layer",
          );
          const mainIndex = styleLayers.findIndex(
            (l: any) => l.id === "edges-layer",
          );
          const highlightIndex = styleLayers.findIndex(
            (l: any) => l.id === "edges-highlight-layer",
          );
          if (
            shadowIndex !== -1 &&
            mainIndex !== -1 &&
            shadowIndex < mainIndex
          ) {
            isUnderMain = true;
          }
          if (
            highlightIndex !== -1 &&
            mainIndex !== -1 &&
            highlightIndex > mainIndex
          ) {
            highlightAboveMain = true;
          }
        }
      }

      let featureCount = 0;
      if (source && typeof source.serialize === "function") {
        const serialized = source.serialize();
        featureCount = serialized?.data?.features?.length ?? 0;
      }

      return {
        source: source !== undefined,
        layer: layer !== undefined,
        shadowLayer: shadowLayer !== undefined,
        highlightLayer: highlightLayer !== undefined,
        shadowColor,
        shadowWidth,
        shadowOpacity,
        mainOpacity,
        shadowBlur,
        mainColor,
        mainWidth,
        highlightColor,
        highlightWidth,
        shadowDasharray,
        mainDasharray,
        highlightDasharray,
        isUnderMain,
        highlightAboveMain,
        featureCount,
      };
    });

    expect(edgeState.source).toBe(true);
    expect(edgeState.layer).toBe(true);
    expect(edgeState.shadowLayer).toBe(true);
    expect(edgeState.highlightLayer).toBe(true);
    // Paint colours carry the canvas colour grade (canvasColorGrade.ts).
    expect(edgeState.shadowColor).toBe(
      gradeMapCanvasColor(EDGE_VISUAL_STYLE.shadowColor),
    );
    expect(edgeState.shadowWidth).toBe(
      EDGE_VISUAL_STYLE.bodyWidth + EDGE_VISUAL_STYLE.shadowWidthExtra,
    );
    expect(edgeState.shadowBlur).toBe(EDGE_VISUAL_STYLE.shadowBlur);
    expect(edgeState.mainColor).toEqual(
      gradeColorExpression([
        "coalesce",
        ["get", "themeColor"],
        EDGE_VISUAL_STYLE.bodyColor,
      ]),
    );
    expect(edgeState.mainWidth).toBe(EDGE_VISUAL_STYLE.bodyWidth);
    expect(edgeState.highlightColor).toBe(
      gradeMapCanvasColor(EDGE_VISUAL_STYLE.highlightColor),
    );
    expect(edgeState.highlightWidth).toBe(
      Math.max(
        0.55,
        EDGE_VISUAL_STYLE.bodyWidth * EDGE_VISUAL_STYLE.highlightWidthFactor,
      ),
    );
    expect(edgeState.mainOpacity).toEqual([
      "coalesce",
      ["to-number", ["get", "opacity"]],
      0,
    ]);
    expect(edgeState.shadowOpacity).toEqual([
      "*",
      edgeState.mainOpacity,
      EDGE_VISUAL_STYLE.shadowOpacityFactor,
    ]);
    // Structural invariant: legacy shadow/body stay continuous yarn; braid
    // rhythm lives on the narrow highlight (not three mismatched strokes).
    expect(edgeState.shadowDasharray == null).toBe(true);
    expect(edgeState.mainDasharray == null).toBe(true);
    expect(edgeState.highlightDasharray).toEqual([
      ...EDGE_VISUAL_STYLE.dashArray,
    ]);

    expect(edgeState.isUnderMain).toBe(true);
    expect(edgeState.highlightAboveMain).toBe(true);
    expect(edgeState.featureCount).toBeGreaterThan(0);
  });
});
