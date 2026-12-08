import { beforeEach, describe, expect, it } from "vitest";
import { get } from "svelte/store";
import {
  closeMapFans,
  closeToolFan,
  mapChrome,
  setAttentionCardOpen,
  setAttentionOverflowOpen,
  toggleToolFan,
} from "./mapChrome";

describe("mapChrome", () => {
  beforeEach(() => closeMapFans());

  it("toggles the tool fan without a second governance fan state", () => {
    toggleToolFan();
    expect(get(mapChrome)).toEqual({
      toolFanOpen: true,
      attentionOverflowOpen: false,
      attentionCardOpen: false,
    });

    toggleToolFan();
    expect(get(mapChrome)).toEqual({
      toolFanOpen: false,
      attentionOverflowOpen: false,
      attentionCardOpen: false,
    });
  });

  it("tracks attention surfaces independently from the tool fan", () => {
    setAttentionOverflowOpen(true);
    toggleToolFan();
    expect(get(mapChrome)).toEqual({
      toolFanOpen: true,
      attentionOverflowOpen: true,
      attentionCardOpen: false,
    });

    setAttentionCardOpen(true);
    expect(get(mapChrome).attentionCardOpen).toBe(true);

    closeMapFans();
    expect(get(mapChrome).attentionOverflowOpen).toBe(false);
    expect(get(mapChrome).attentionCardOpen).toBe(false);
  });

  it("closing creation preserves independent attention state", () => {
    toggleToolFan();
    setAttentionCardOpen(true);
    closeToolFan();
    expect(get(mapChrome)).toEqual({
      toolFanOpen: false,
      attentionOverflowOpen: false,
      attentionCardOpen: true,
    });
  });
});
