import type { Page } from "@playwright/test";

export const TOOL_FAN_TEST_ID = {
  find: "tool-fan-find",
  sight: "tool-fan-map-content",
  weave: "tool-fan-weave",
} as const;

export type ToolFanAction = "find" | "sight" | "weave";

export async function activateToolFanAction(
  page: Page,
  action: ToolFanAction,
): Promise<void> {
  await page.getByTestId(TOOL_FAN_TEST_ID[action]).click();
}
