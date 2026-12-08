<script lang="ts">
  import { createEventDispatcher } from "svelte";
  import FanAction from "./FanAction.svelte";

  interface Props {
    open?: boolean;
    canCreateNode?: boolean;
    canCreateProposal?: boolean;
  }

  let {
    open = false,
    canCreateNode = false,
    canCreateProposal = false,
  }: Props = $props();

  const dispatch = createEventDispatcher<{
    createNode: void;
    close: void;
  }>();
</script>

{#if open}
  <div
    id="tool-fan-actions"
    class="create-menu"
    role="group"
    aria-label="Erstellen"
  >
    <h2>Etwas beitragen</h2>
    <div class="create-actions">
      <FanAction
        label="Eintrag erstellen"
        symbol="+"
        testId="tool-fan-create-node"
        disabled={!canCreateNode}
        onclick={() => dispatch("createNode")}
      />
      <FanAction
        label="Weberstatus beantragen"
        symbol="◇"
        testId="tool-fan-create-proposal"
        href={canCreateProposal ? "/antraege#antrag-stellen" : null}
        disabled={!canCreateProposal}
        title={canCreateProposal
          ? "Weberstatus beantragen"
          : "Weitere Antragstypen sind noch nicht freigeschaltet"}
        onclick={() => dispatch("close")}
      />
    </div>
    {#if canCreateProposal}
      <p>Hier beantragst du den Weberstatus.</p>
    {:else}
      <p>Allgemeine Antragstypen sind noch nicht produktiv freigeschaltet.</p>
    {/if}
  </div>
{/if}

<style>
  .create-menu {
    box-sizing: border-box;
    position: absolute;
    left: 50%;
    bottom: calc(100% + var(--tool-fan-menu-gap));
    transform: translateX(-50%);
    width: min(var(--tool-fan-menu-width), calc(100vw - 24px));
    padding: 0.9rem;
    border: 1px solid var(--panel-border-strong);
    border-radius: 16px;
    background: var(--panel-solid);
    box-shadow: var(--shadow);
  }

  h2 {
    margin: 0 0 0.75rem;
    font-size: 1rem;
    font-weight: 650;
  }

  .create-actions {
    display: grid;
    gap: 0.5rem;
  }

  .create-actions :global(.fan-action) {
    width: 100%;
    min-width: 0;
    border-radius: 10px;
    background: var(--panel-solid);
    box-shadow: none;
    backdrop-filter: none;
  }

  p {
    margin: 0.75rem 0 0;
    color: var(--muted);
    font-size: 0.875rem;
    line-height: 1.45;
  }

  @media (min-width: 769px) {
    :global(.tool-fan.panel-open) .create-menu {
      width: min(
        var(--tool-fan-menu-width),
        calc(100vw - var(--context-panel-width) - 24px)
      );
    }
  }
</style>
