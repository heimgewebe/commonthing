<script lang="ts">
  import { onMount, tick } from "svelte";
  import { parseMapUrlState } from "$lib/map/urlState";
  import { authStore } from "$lib/auth/store";
  import { rememberNodeOffer, takeNodeOffer } from "$lib/map/nodeContribution";
  import { contextPanelOpen, enterKomposition } from "$lib/stores/uiView";
  import { isSearchOpen } from "$lib/stores/searchStore";
  import { isFilterOpen } from "$lib/stores/filterStore";
  import { mapChrome } from "$lib/stores/mapChrome";
  import { openSearchExclusive } from "$lib/stores/overlayManager";
  import { setRestoreTarget } from "$lib/utils/focusManager";

  const storageKey = "commonthing.map-welcome.dismissed.v1";
  let ready = $state(false);
  let open = $state(false);
  let returning = $state(false);
  let trigger: HTMLButtonElement | undefined = $state();
  let card: HTMLElement | undefined = $state();
  let container: HTMLDivElement | undefined = $state();
  const busy = $derived(
    $contextPanelOpen ||
      $isSearchOpen ||
      $isFilterOpen ||
      $mapChrome.attentionOverflowOpen ||
      $mapChrome.attentionCardOpen,
  );

  onMount(() => {
    try {
      open = localStorage.getItem(storageKey) !== "1";
    } catch {
      open = true;
    }
    // An in-app visit from the list can already be signed out. The map
    // stages the one-time offer before its redirect to login completes.
    const outbound =
      $authStore.state === "unauthenticated" &&
      parseMapUrlState(new URLSearchParams(location.search)).compose === "node";
    const offerPending = !outbound && takeNodeOffer();
    ready = true;
    if (!offerPending) return;
    let handled = false;
    return authStore.subscribe((status) => {
      if (handled || status.state === "checking") return;
      handled = true;
      if (status.state === "authenticated" && !busy) {
        returning = true;
        open = true;
      }
    });
  });

  function dismiss(restore = false) {
    open = false;
    if (returning) {
      returning = false;
      if (restore) void tick().then(() => trigger?.focus());
      return;
    }
    try {
      localStorage.setItem(storageKey, "1");
    } catch {
      // The introduction also works without browser storage.
    }
    if (restore) void tick().then(() => trigger?.focus());
  }

  $effect(() => {
    // Hide for this visit without permanently dismissing an unseen introduction.
    if (ready && busy && open) {
      open = false;
      returning = false;
    }
    if (returning && !$authStore.authenticated) returning = false;
  });

  function find() {
    if (trigger) setRestoreTarget("search", trigger);
    dismiss();
    openSearchExclusive();
  }

  function offer() {
    dismiss();
    enterKomposition({ mode: "new-knoten", source: "tool-fan" });
  }

  function keydown(event: KeyboardEvent) {
    if (!open || busy || event.defaultPrevented || event.key !== "Escape")
      return;
    event.preventDefault();
    dismiss(!!card?.contains(document.activeElement));
  }
</script>

<svelte:window
  onkeydown={keydown}
  onpointerdown={(event) => {
    if (ready && open && !busy && !container?.contains(event.target as Node))
      dismiss();
  }}
/>

{#if ready}
  <div class="welcome" bind:this={container} hidden={busy}>
    {#if open && !busy}
      <section
        bind:this={card}
        id="map-welcome"
        aria-labelledby="map-welcome-title"
        data-testid="map-welcome"
      >
        <header>
          <h2 id="map-welcome-title">
            {returning
              ? "Jetzt einen Knoten erstellen?"
              : "Finden, teilen, mitentscheiden"}
          </h2>
          <button
            aria-label="Einführung schließen"
            onclick={() => dismiss(true)}>×</button
          >
        </header>
        <div class="actions">
          <button onclick={find}>Suchen</button>
          {#if $authStore.authenticated}
            <button onclick={offer}
              >{returning ? "Knoten erstellen" : "Eintrag erstellen"}</button
            >
          {:else if $authStore.state === "checking"}
            <button disabled>Anmeldung wird geprüft…</button>
          {:else}
            <a href="/login" onclick={rememberNodeOffer}
              >Eintrag erstellen <small>Zuerst anmelden</small></a
            >
          {/if}
          <a href="/antraege" onclick={() => dismiss()}>Anträge ansehen</a>
        </div>
        <details class="signs">
          <summary>
            <strong>Gewebezeichen erklären:</strong>
            <span class="terms">
              <strong>Garnrolle</strong>: dein Profil.
              <strong>Knoten</strong>: Ort, Angebot oder Projekt.
              <strong>Faden</strong>: Verbindung.
            </span>
          </summary>
          <dl class="sign-descriptions">
            <dt>Garnrolle</dt>
            <dd>
              Dein persönlicher Ausgangspunkt im Gewebe. Eine Garnrolle ist nur
              mit freigegebener Kartenposition sichtbar. Die Zahl am Stapel
              zählt Garnrollen. Die Auswahl enthält auch Knoten und Zentren,
              deren Zeichen sich überlagern.
            </dd>
            <dt>Knüpfkern</dt>
            <dd>
              Das diagonale X aus zwei gekreuzten Garnsträngen steht für das
              Anlegen und Bearbeiten eines Knotens.
            </dd>
            <dt>Gesprächsring</dt>
            <dd>
              Der Ring um das X zeigt aktive Gesprächsfäden. Mehr belegte
              Gesprächsfäden vergrößern den Durchmesser bis zu einer Obergrenze;
              ohne aktive Gesprächsfäden fehlt der Ring.
            </dd>
            <dt>Äußere Antragsbögen</dt>
            <dd>
              Die äußeren Bögen zeigen belegte aktive Anträge. Viele Anträge
              werden teilweise gebündelt. Der Bogen zeigt keinen
              Verfahrensstatus.
            </dd>
            <dt>Stimmstiche</dt>
            <dd>
              Stiche am jeweiligen Antragsbogen stehen für die zugehörigen
              Stimmen, nicht für einen allgemeinen Stimmring.
            </dd>
            <dt>Fäden</dt>
            <dd>
              Fäden verbinden sichtbare Ausgangs- und Zielpunkte. Sie zeigen
              belegte aktive Webungsbeziehungen: Knüpfen, Gespräch, Antrag und
              Stimme, nicht jede einzelne vergangene Handlung.
            </dd>
            <dt>Farben</dt>
            <dd>
              Farben zeigen den verfügbaren Themenbezug. Lage, Form, Breite und
              Muster unterscheiden die Fadenarten auch ohne Farbe.
            </dd>
          </dl>
          <p class="sign-note">
            Je nach Zoomstufe und Filter sind nicht alle Zeichen und Fäden
            sichtbar. Die Karte zeigt nur belegte Beziehungen.
          </p>
        </details>
      </section>
    {/if}
    <button
      class="recall"
      bind:this={trigger}
      hidden={open}
      aria-expanded={open}
      aria-controls={open ? "map-welcome" : undefined}
      onclick={() => {
        open = true;
        void tick().then(() =>
          card?.querySelector<HTMLButtonElement>(".actions button")?.focus(),
        );
      }}
    >
      Karte kennenlernen
    </button>
  </div>
{/if}

<style>
  .welcome {
    position: fixed;
    /* Keep the interactive introduction clear of centred map markers. */
    top: calc(var(--toolbar-offset) + 8px + env(safe-area-inset-top));
    left: 24px;
    width: min(380px, calc(100vw - 48px));
    z-index: var(--z-map-fan);
    display: grid;
    justify-items: start;
    gap: 4px;
    /* Unoccupied grid area must never swallow a map-marker gesture. */
    pointer-events: none;
  }
  .welcome[hidden] {
    display: none;
  }
  section {
    pointer-events: auto;
    box-sizing: border-box;
    width: 100%;
    max-height: min(200px, 32dvh);
    overflow: auto;
    padding: 8px;
    border: 1px solid var(--panel-border-strong);
    border-radius: 16px;
    background: var(--panel-solid);
    color: var(--text);
    box-shadow: var(--shadow);
  }
  header {
    display: flex;
    align-items: center;
    gap: 8px;
  }
  h2 {
    font-size: 0.95rem;
    line-height: 1.2;
    margin: 0;
    flex: 1;
  }
  .signs {
    margin-top: 4px;
    font-size: 0.8rem;
    line-height: 1.35;
  }
  summary {
    box-sizing: border-box;
    min-height: 44px;
    cursor: pointer;
    padding: 0;
  }
  .sign-descriptions {
    margin: 8px 0 0;
  }
  .sign-descriptions dt {
    font-weight: 700;
    margin-top: 8px;
  }
  .sign-descriptions dd {
    margin: 2px 0 0;
  }
  .sign-note {
    margin: 8px 0 0;
  }
  .actions {
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 4px;
  }
  button,
  a {
    box-sizing: border-box;
    min-height: 44px;
    border: 1px solid var(--panel-border-strong);
    border-radius: 10px;
    background: var(--panel-solid);
    color: var(--text);
    font: inherit;
    cursor: pointer;
    padding: 8px 10px;
    text-decoration: none;
  }
  header button {
    flex: 0 0 44px;
    min-width: 44px;
    padding: 0;
  }
  .actions button,
  .actions a {
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    min-width: 0;
    padding: 4px;
    text-align: center;
    font-size: 0.875rem;
    line-height: 1.2;
    overflow-wrap: anywhere;
    font-weight: 700;
  }
  small {
    display: block;
    font-size: 0.75rem;
    line-height: 1.2;
    font-weight: 400;
  }
  .recall {
    pointer-events: auto;
    font-size: 0.8rem;
    border-radius: 999px;
  }
  .recall[hidden] {
    display: none;
  }
  button:focus-visible,
  a:focus-visible,
  summary:focus-visible {
    outline: 3px solid var(--accent);
    outline-offset: 2px;
  }
  /* Leave room for an extra wrapped line with wider fallback fonts. */
  @media (max-width: 360px) {
    section {
      padding-block: 5px;
    }
    summary {
      line-height: 1.25;
    }
  }
  /* Initial map markers remain exposed; short landscape keeps the original
     top-anchored placement and native welcome-card touch scrolling. */
  @media (min-width: 641px) and (max-width: 900px) {
    .welcome {
      width: min(320px, calc(100vw - 48px));
    }
  }
  @media (max-width: 768px) and (min-height: 541px) {
    .welcome {
      top: auto;
      bottom: calc(170px + env(safe-area-inset-bottom));
    }
  }
</style>
