import { writable } from "svelte/store";

export interface MapChromeState {
  attentionOverflowOpen: boolean;
  attentionCardOpen: boolean;
}

const initialState: MapChromeState = {
  attentionOverflowOpen: false,
  attentionCardOpen: false,
};

export const mapChrome = writable<MapChromeState>(initialState);

export function setAttentionOverflowOpen(open: boolean): void {
  mapChrome.update((state) =>
    state.attentionOverflowOpen === open
      ? state
      : { ...state, attentionOverflowOpen: open },
  );
}

export function setAttentionCardOpen(open: boolean): void {
  mapChrome.update((state) =>
    state.attentionCardOpen === open
      ? state
      : { ...state, attentionCardOpen: open },
  );
}

export function closeMapFans(): void {
  mapChrome.set(initialState);
}
