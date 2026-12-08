<script lang="ts">
  import { tick } from "svelte";
  import FanAction from "./FanAction.svelte";
  import ToolFanMenu from "./ToolFanMenu.svelte";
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
    mapChrome,
    toggleToolFan,
    closeToolFan as closeToolFanState,
  } from "$lib/stores/mapChrome";
  import {
    setRestoreTarget,
    suppressNextRestore,
  } from "$lib/utils/focusManager";
  import { authStore } from "$lib/auth/store";

  let fanEl: HTMLDivElement | undefined = $state();

  let open = $derived($mapChrome.toolFanOpen);
  let canCreateNode = $derived($authStore.authenticated);
  let canCreateProposal = $derived(
    $authStore.authenticated && $authStore.role === "gast",
  );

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

  function closeFan(restoreFocus = false): void {
    if (!open) return;
    closeToolFanState();
    if (restoreFocus)
      void tick().then(() => actionElement("tool-fan-weave")?.focus());
  }

  function onFind(): void {
    const target = actionElement("tool-fan-find");
    if (target) setRestoreTarget("search", target);
    closeFan();
    toggleSearchExclusive();
  }

  function onMapContent(): void {
    const target = actionElement("tool-fan-map-content");
    if (target) setRestoreTarget("filter", target);
    closeFan();
    toggleFilterExclusive();
  }

  function toggleCreateMenu(): void {
    if (!canCreateNode) return;
    if (open) {
      closeFan();
      return;
    }
    closeLensesWithoutRestore();
    toggleToolFan();
    void tick().then(() => actionElement("tool-fan-create-node")?.focus());
  }

  function onCreateNode(): void {
    if (!canCreateNode) return;
    closeLensesWithoutRestore();
    closeToolFanState();
    enterKomposition({ mode: "new-knoten", source: "tool-fan" });
  }

  function handleWindowPointerDown(event: PointerEvent): void {
    if (open && fanEl && !fanEl.contains(event.target as Node)) closeFan();
  }

  function handleWindowKeydown(event: KeyboardEvent): void {
    if (!open || event.defaultPrevented || event.repeat) return;
    if (event.key === "Escape") {
      event.preventDefault();
      closeFan(true);
    }
  }

  function handleFocusOut(event: FocusEvent): void {
    if (!open) return;
    const next = event.relatedTarget as Node | null;
    if (next && fanEl?.contains(next)) return;
    void tick().then(() => {
      if (open && fanEl && !fanEl.contains(document.activeElement)) closeFan();
    });
  }

  // Auth changes must not leave a stale creation popover accessible.
  $effect(() => {
    if (!canCreateNode && open) closeToolFanState();
  });
</script>

<svelte:window
  onpointerdown={handleWindowPointerDown}
  onkeydown={handleWindowKeydown}
/>

<div
  class="tool-fan"
  class:panel-open={$contextPanelOpen}
  class:placing-garnrolle={$kompositionDraft?.mode === "place-garnrolle"}
  bind:this={fanEl}
  data-testid="tool-fan"
  data-expanded={open ? "true" : "false"}
  onfocusout={handleFocusOut}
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
      label="Erstellen"
      symbol="+"
      testId="tool-fan-weave"
      active={$systemState === "komposition"}
      expanded={canCreateNode ? open : undefined}
      controls={open ? "tool-fan-actions" : undefined}
      disabled={!canCreateNode}
      ariaLabel={canCreateNode
        ? undefined
        : "Erstellen – Anmeldung erforderlich"}
      title={canCreateNode
        ? "Eintrag oder Antrag erstellen"
        : "Zum Erstellen ist eine Anmeldung erforderlich"}
      onclick={toggleCreateMenu}
    />
  </div>
  <ToolFanMenu
    {open}
    {canCreateNode}
    {canCreateProposal}
    on:createNode={onCreateNode}
    on:close={() => closeToolFanState()}
  />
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

  .action-dock :global(.fan-action.active),
  .action-dock :global(.fan-action[aria-expanded="true"]) {
    border-color: var(--accent);
    background: var(--accent-soft);
  }

  .action-dock :global(.fan-action:hover:not(:disabled)) {
    border-color: var(--panel-border-strong);
  }

  .action-dock
    :global(.fan-action[data-testid="tool-fan-weave"]:not(:disabled)) {
    border-color: var(--accent);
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

  @media (max-width: 520px) {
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
      width: min(330px, calc(100vw - var(--context-panel-width) - 24px));
    }
  }

  @media (min-width: 769px) and (max-width: 950px) {
    .tool-fan.panel-open {
      bottom: calc(42px + var(--tool-fan-edge) + env(safe-area-inset-bottom));
    }
  }

  @media (max-width: 1024px), (max-width: 1400px) and (any-pointer: coarse) {
    .tool-fan.placing-garnrolle {
      display: none;
    }
  }

  @media (prefers-reduced-motion: reduce) {
    .tool-fan {
      transition: none;
    }
  }
</style>
