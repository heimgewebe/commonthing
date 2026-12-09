import { beforeEach, describe, expect, it } from "vitest";
import { get } from "svelte/store";
import {
  closeMapFans,
  mapChrome,
  setAttentionCardOpen,
  setAttentionOverflowOpen,
} from "./mapChrome";

describe("mapChrome", () => {
  beforeEach(() => closeMapFans());

  it("tracks attention surfaces independently", () => {
    setAttentionOverflowOpen(true);
    expect(get(mapChrome)).toEqual({
      attentionOverflowOpen: true,
      attentionCardOpen: false,
    });
    setAttentionCardOpen(true);
    setAttentionOverflowOpen(false);
    expect(get(mapChrome)).toEqual({
      attentionOverflowOpen: false,
      attentionCardOpen: true,
    });
  });

  it("resets both attention surfaces", () => {
    setAttentionOverflowOpen(true);
    setAttentionCardOpen(true);
    closeMapFans();
    expect(get(mapChrome)).toEqual({
      attentionOverflowOpen: false,
      attentionCardOpen: false,
    });
  });
});
