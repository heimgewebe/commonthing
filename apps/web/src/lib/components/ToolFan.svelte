<script lang="ts">
  import { tick } from "svelte";
  import FanAction from "./FanAction.svelte";
  import {
    contextPanelOpen,
    systemState,
    enterKomposition,
    kompositionDraft,
  } from "$lib/stores/uiView";
  import { isSearchOpen, closeSearch } from "$lib/stores/searchStore";
  import {
    isFilterOpen,
    activeFilterCount,
    closeFilter,
  } from "$lib/stores/filterStore";
  import {
    toggleSearchExclusive,
    toggleFilterExclusive,
  } from "$lib/stores/overlayManager";
  import {
    setRestoreTarget,
    suppressNextRestore,
  } from "$lib/utils/focusManager";
  import { authStore } from "$lib/auth/store";
  import { rememberNodeOffer } from "$lib/map/nodeContribution";

  let { fanEl = $bindable() }: { fanEl?: HTMLDivElement } = $props();

  let canCreateNode = $derived($authStore.authenticated);
  let needsLogin = $derived($authStore.state === "unauthenticated");
  let creatingNode = $derived($kompositionDraft?.mode === "new-knoten");
  let placingGarnrolle = $derived(
    $kompositionDraft?.mode === "place-garnrolle",
  );
  let restoreAfterComposition = false;

  function actionElement(testId: string): HTMLElement | undefined {
    return (
      fanEl?.querySelector<HTMLElement>('[data-testid="' + testId + '"]') ??
      undefined
    );
  }

  function closeLensesWithoutRestore(): void {
    if ($isSearchOpen) {
      suppressNextRestore("search");
      closeSearch();
    }
    if ($isFilterOpen) {
      suppressNextRestore("filter");
      closeFilter();
    }
  }

  function onFind(): void {
    const target = actionElement("tool-fan-find");
    if (target) setRestoreTarget("search", target);
    toggleSearchExclusive();
  }

  function onMapContent(): void {
    const target = actionElement("tool-fan-map-content");
    if (target) setRestoreTarget("filter", target);
    toggleFilterExclusive();
  }

  function onCreateNode(event: MouseEvent): void {
    if (needsLogin && !placingGarnrolle) {
      rememberNodeOffer(event);
      return;
    }
    if (!canCreateNode || placingGarnrolle) return;
    closeLensesWithoutRestore();
    // Repeated activation must not discard an existing draft.
    if (creatingNode) {
      void tick().then(() =>
        document
          .querySelector<HTMLElement>('[data-testid="context-panel"] #title')
          ?.focus(),
      );
      return;
    }
    restoreAfterComposition = true;
    enterKomposition({ mode: "new-knoten", source: "tool-fan" });
  }

  $effect(() => {
    if ($systemState === "navigation" && restoreAfterComposition) {
      restoreAfterComposition = false;
      void tick().then(() => {
        if (
          $systemState === "navigation" &&
          document.activeElement === document.body
        )
          actionElement("tool-fan-weave")?.focus();
      });
    } else if ($systemState === "fokus") {
      restoreAfterComposition = false;
    }
  });
</script>

<div
  class="tool-fan"
  class:panel-open={$contextPanelOpen}
  class:placing-garnrolle={placingGarnrolle}
  bind:this={fanEl}
  data-testid="tool-fan"
>
  <div
    class="action-dock"
    role="group"
    aria-label="Kartenaktionen"
    data-testid="tool-fan-dock"
  >
    <FanAction
      label="Suchen"
      symbol="⌕"
      testId="tool-fan-find"
      active={$isSearchOpen}
      onclick={onFind}
    />
    <FanAction
      label="Filter"
      symbol="☷"
      testId="tool-fan-map-content"
      active={$isFilterOpen}
      onclick={onMapContent}
    >
      {#if $activeFilterCount > 0}
        <span
          class="count-badge"
          aria-label={String($activeFilterCount) + " aktiv"}
          >{$activeFilterCount}</span
        >
      {/if}
    </FanAction>
    <FanAction
      label="Beitragen"
      symbol="+"
      testId="tool-fan-weave"
      active={creatingNode}
      href={needsLogin ? "/login" : null}
      disabled={placingGarnrolle || (!canCreateNode && !needsLogin)}
      ariaLabel={needsLogin ? "Beitragen – zuerst anmelden" : undefined}
      title={needsLogin ? "Zum Beitragen anmelden" : "Eintrag erstellen"}
      onclick={onCreateNode}
    />
  </div>
</div>

<style>
  .tool-fan {
    position: fixed;
    left: 50%;
    bottom: calc(var(--tool-fan-edge) + env(safe-area-inset-bottom));
    z-index: var(--z-map-fan);
    width: min(330px, calc(100vw - 24px));
    transform: translateX(-50%);
    /* Width-dependent bottom offsets must take effect immediately: native
       attribution moves synchronously when the viewport changes. */
    transition: left var(--motion-ui);
  }

  .action-dock {
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 2px;
    padding: 4px;
    border: 1px solid var(--panel-border-strong);
    border-radius: 16px;
    background: var(--panel-solid);
    box-shadow: var(--shadow);
  }

  .action-dock :global(.fan-action) {
    min-width: 0;
    width: 100%;
    min-height: 48px;
    padding: 0 0.3rem;
    justify-content: center;
    gap: 0.2rem;
    border-color: transparent;
    border-radius: 11px;
    background: transparent;
    box-shadow: none;
    backdrop-filter: none;
    font-size: 0.875rem;
    font-weight: 600;
  }

  .action-dock :global(.fan-action.active) {
    border-color: var(--accent);
    background: var(--accent-soft);
  }

  .action-dock :global(.fan-action:hover:not(:disabled)) {
    border-color: var(--panel-border-strong);
  }

  .action-dock
    :global(.fan-action[data-testid="tool-fan-weave"]:not(:disabled)) {
    border-color: var(--accent);
    background: var(--accent);
    color: var(--bg);
  }

  .action-dock
    :global(
      .fan-action[data-testid="tool-fan-weave"]:not(:disabled) .fan-symbol
    ) {
    color: var(--bg);
  }

  .action-dock :global(.fan-action[data-testid="tool-fan-weave"].active) {
    box-shadow: inset 0 0 0 2px var(--bg);
  }

  .count-badge {
    min-width: 1.15rem;
    height: 1.15rem;
    padding: 0 0.15rem;
    display: grid;
    place-items: center;
    border-radius: 999px;
    background: var(--accent);
    color: var(--bg);
    font-size: 0.75rem;
    font-variant-numeric: tabular-nums;
  }

  /* The attribution stays below the dock until the full map is wide
     enough to keep both corner controls beside it. */
  @media (max-width: 768px) {
    .tool-fan {
      bottom: calc(42px + var(--tool-fan-edge) + env(safe-area-inset-bottom));
    }
  }

  @media (max-width: 768px), (max-height: 500px) and (pointer: coarse) {
    .tool-fan.panel-open {
      display: none;
    }
  }

  @media (min-width: 769px) {
    .tool-fan.panel-open {
      left: calc((100vw - var(--context-panel-width)) / 2);
      /* Leave room for the native zoom control in the remaining map,
         even just above the mobile focus-panel breakpoint. */
      width: min(330px, calc(100vw - var(--context-panel-width) - 148px));
    }
  }

  @media (min-width: 769px) and (max-width: 1040px) {
    .tool-fan.panel-open {
      bottom: calc(42px + var(--tool-fan-edge) + env(safe-area-inset-bottom));
    }
  }

  @media (max-width: 1024px), (max-width: 1400px) and (any-pointer: coarse) {
    .tool-fan.placing-garnrolle {
      display: none;
    }
  }

  @media (max-width: 380px) {
    .action-dock :global(.fan-symbol) {
      display: none;
    }
    .action-dock :global(.fan-action) {
      padding-inline: 0.1rem;
    }
    .action-dock :global(.fan-label) {
      white-space: normal;
      overflow-wrap: anywhere;
      overflow: visible;
    }
  }

  @media (prefers-reduced-motion: reduce) {
    .tool-fan {
      transition: none;
    }
  }
</style>
