<script lang="ts">
  import { onDestroy, onMount, tick } from "svelte";
  import { afterNavigate, beforeNavigate, replaceState } from "$app/navigation";
  import { page } from "$app/stores";
  import { nodeKindLabel } from "$lib/ui/productLanguage";
  import { parseMapUrlState } from "$lib/map/urlState";
  import { searchNodes } from "$lib/api/search";
  import {
    stageDiscoverySearch,
    enterDiscoveryHistory,
    rememberDiscoveryHistory,
    onDiscoveryAccountChange,
  } from "$lib/stores/searchStore";
  import type { Node } from "$lib/map/types";

  let query = $state("");
  let nodes: Node[] = $state([]);
  let cursor: string | null = $state(null);
  let loading = $state(true);
  let error = $state("");
  let activeQuery = $state("");
  let searching = $derived(Boolean(activeQuery));
  let controller: AbortController | undefined;
  let resultHeading: HTMLHeadingElement | undefined = $state();

  async function load(more = false, returnTo?: string) {
    controller?.abort();
    const request = new AbortController();
    controller = request;
    loading = true;
    error = "";
    // Non-append loads may switch between owner-only search and public listing.
    // Clear previous results before the request so private owner hits cannot
    // linger in the public catalog while a slow request or retry is in flight.
    if (!more) {
      nodes = [];
      cursor = null;
    }
    const term = query.trim();
    activeQuery = term;
    try {
      let items: Node[];
      let nextCursor: string | null = null;
      if (term) {
        const result = await searchNodes(term, {
          signal: request.signal,
        });
        items = result.items;
      } else {
        const params = new URLSearchParams({
          pagination: "cursor",
          limit: "50",
        });
        if (more && cursor) params.set("cursor", cursor);
        const base = import.meta.env.PUBLIC_GEWEBE_API_BASE ?? "";
        const response = await fetch(`${base}/api/public/nodes?${params}`, {
          signal: request.signal,
        });
        if (!response.ok)
          throw new Error("Knoten konnten nicht geladen werden.");
        const result = await response.json();
        // Older APIs do not have this route, and therefore fail with 404
        // rather than returning private node data from GET /nodes.
        if (!result || !Array.isArray(result.items) || !result.page)
          throw new Error("Invalid public node list response.");
        const candidates: Node[] = result.items;
        // Even a misconfigured new backend must not be allowed to advance
        // through private/hidden/revoked pages via an untrusted next_cursor.
        if (candidates.some((node) => node?.search_visibility !== "public"))
          throw new Error("Public node list contains non-public records.");
        if (
          result.page.next_cursor != null &&
          typeof result.page.next_cursor !== "string"
        )
          throw new Error("Invalid public node cursor.");
        items = candidates;
        nextCursor = result.page.next_cursor ?? null;
      }
      if (request.signal.aborted) return;
      nodes = more ? [...nodes, ...items] : items;
      cursor = nextCursor;
      if (returnTo) {
        await tick();
        // Keep a user's new focus while the list loads. Only current results
        // are candidates, even when a previous link has since disappeared.
        if (
          !request.signal.aborted &&
          document.activeElement === document.body
        ) {
          const link = document.getElementById(`commons-node-${returnTo}`);
          (link ?? resultHeading)?.focus();
        }
      }
    } catch {
      if (!request.signal.aborted)
        error = "Knoten konnten nicht geladen werden. Bitte erneut versuchen.";
    } finally {
      if (controller === request) loading = false;
    }
  }

  async function resetPublicCatalog() {
    query = "";
    void load();
    await tick();
    resultHeading?.focus();
  }

  let discoveryHistoryId: string | undefined;
  beforeNavigate(({ to }) => {
    // The map consumes its focus URL on close. Keep the return target with
    // this account-bound in-memory entry, never in the browser history state.
    const focus =
      to?.route.id === "/map"
        ? parseMapUrlState(to.url.searchParams).focus
        : null;
    rememberDiscoveryHistory(
      discoveryHistoryId,
      "commons",
      query.trim(),
      focus?.type === "node" ? focus.id : undefined,
    );
  });
  afterNavigate(({ type, from }) => {
    const previousId = $page.state.discoveryHistoryId;
    const entry = enterDiscoveryHistory("commons", previousId, type);
    discoveryHistoryId = entry.id;
    if (previousId !== entry.id) {
      replaceState("", { ...$page.state, discoveryHistoryId: entry.id });
    }
    query = entry.query ?? "";
    // Only the original in-memory entry can restore focus after browser Back.
    const returnNode =
      type === "popstate" &&
      from?.route.id === "/map" &&
      entry.id === previousId
        ? entry.returnNode
        : undefined;
    void load(false, returnNode);
  });
  onMount(() =>
    onDiscoveryAccountChange(() => {
      // The old entry was invalidated. Reset the visible search and renew only
      // the current entry, never a historical entry from the previous account.
      query = "";
      if ($page.route.id !== "/commons") return;
      if (
        discoveryHistoryId &&
        $page.state.discoveryHistoryId === discoveryHistoryId
      ) {
        const entry = enterDiscoveryHistory("commons", undefined, "enter");
        discoveryHistoryId = entry.id;
        replaceState("", { ...$page.state, discoveryHistoryId: entry.id });
      }
      // load aborts the old owner search and immediately clears its results.
      void load();
    }),
  );
  onDestroy(() => controller?.abort());
</script>

<svelte:head><title>Knoten · commonThing</title></svelte:head>
<main>
  <h1>Knoten im Gewebe</h1>
  <p>
    Hier findest du Knoten mit und ohne Kartenort. Garnrollen und Zentren
    findest du auf der Karte.
  </p>
  <nav aria-label="Knotenansichten">
    <a
      href={query.trim() ? "/map?lens=search" : "/map"}
      onclick={(event) => stageDiscoverySearch(event, "map", query)}
      >{query.trim() ? "Auf Karte weitersuchen" : "Karte öffnen"}</a
    >
    <a href="/map?compose=node">Beitragen</a>
  </nav>
  <form
    onsubmit={(event) => {
      event.preventDefault();
      void load();
    }}
  >
    <label for="commons-query">Knoten suchen</label>
    <input
      id="commons-query"
      type="search"
      maxlength="512"
      bind:value={query}
    />
    <button type="submit" disabled={loading}>Suchen</button>
    {#if searching || query.trim()}
      <button type="button" onclick={resetPublicCatalog}
        >Alle öffentlichen Einträge</button
      >
    {/if}
  </form>
  <h2 tabindex="-1" bind:this={resultHeading}>
    {searching ? `Suchergebnisse für „${activeQuery}“` : "Öffentliche Einträge"}
  </h2>
  {#if loading}<p role="status">Knoten werden geladen…</p>{/if}
  {#if error}
    <p role="alert">{error}</p>
    <button onclick={() => void load()}>Erneut versuchen</button>
  {:else}
    <ul aria-label="Knoten">
      {#each nodes as node (node.id)}
        <li>
          <a
            id={`commons-node-${node.id}`}
            href={`/map?focus=node:${encodeURIComponent(node.id)}`}
            onclick={(event) => stageDiscoverySearch(event, "map", activeQuery)}
            aria-labelledby={`node-title-${node.id}`}
            aria-describedby={`node-description-${node.id}`}
          >
            <strong id={`node-title-${node.id}`}>{node.title}</strong>
            <span id={`node-description-${node.id}`}
              >{node.summary?.trim() || nodeKindLabel(node.kind)} · {node.location
                ? "Mit Kartenort"
                : "Ohne Kartenort"}</span
            >
          </a>
        </li>
      {/each}
    </ul>
    {#if !loading && !error && nodes.length === 0}
      <p role="status">
        Keine Knoten gefunden.{searching
          ? " Suchst du eine Garnrolle oder ein Zentrum? Auf der Karte bleibt dein Suchbegriff erhalten."
          : ""}
      </p>
    {/if}
    {#if cursor && !searching && !query.trim()}<button
        disabled={loading}
        onclick={() => void load(true)}>Weitere Knoten</button
      >{/if}
  {/if}
</main>

<style>
  main {
    max-width: 48rem;
    margin: 2rem auto;
    padding: 1rem;
  }
  nav,
  form {
    display: flex;
    flex-wrap: wrap;
    gap: 1rem;
    margin: 1rem 0;
    align-items: center;
  }
  input {
    flex: 1;
    min-width: 10rem;
  }
  nav a,
  li a,
  input,
  form button {
    box-sizing: border-box;
    min-height: 44px;
  }
  nav a,
  li a {
    min-width: 44px;
    display: inline-flex;
    align-items: center;
    max-width: 100%;
    overflow-wrap: anywhere;
  }
  li {
    padding: 0.125rem 0;
  }
  li a {
    display: flex;
    flex-direction: column;
    align-items: flex-start;
    justify-content: center;
    gap: 0.25rem;
    padding-block: 0.4rem;
    text-decoration: none;
  }
  li a strong {
    text-decoration: underline;
  }
  li a span {
    color: var(--text, inherit);
  }
  li a:focus-visible {
    outline: 2px solid currentColor;
    outline-offset: 2px;
  }
</style>
