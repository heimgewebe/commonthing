<script lang="ts">
  import { onDestroy } from "svelte";
  import { derived } from "svelte/store";
  import { selection, type Selection } from "$lib/stores/uiView";
  import {
    FADEN_TYPE_LABELS,
    type Edge,
    type MapEdge,
    type MapEntityViewModel,
  } from "$lib/map/types";
  import {
    buildPanelEndpoint,
    createPanelDetailsLoader,
  } from "$lib/panels/panelDetails";
  import { formatDate } from "$lib/utils/formatDate";

  type Participant = { id: string; title: string };
  type EdgeDetails = Edge & {
    source_details?: Participant | null;
    target_details?: Participant | null;
  };
  let {
    edge,
    markers,
    follow,
  }: {
    edge: MapEdge;
    markers: MapEntityViewModel[];
    follow: (next: NonNullable<Selection>) => void;
  } = $props();

  // The shared selection may already have moved to another panel before teardown.
  const selectedEdge = derived(selection, (item) =>
    item?.type === "edge" ? item : null,
  );
  const loader = createPanelDetailsLoader<EdgeDetails>(selectedEdge, {
    buildEndpoint: (id) => buildPanelEndpoint("edge", id),
    resourceLabel: "edge details",
  });
  const result = loader.details;
  const loading = loader.isLoading;
  onDestroy(loader.destroy);

  // The public detail response is authoritative. Never fall back to a
  // previously rendered name, authoring note or internal identifier.
  let current = $derived(
    $result &&
      $result.id === edge.id &&
      $result.source_id === edge.source_id &&
      $result.target_id === edge.target_id &&
      $result.source_type === edge.source_type &&
      $result.target_type === edge.target_type
      ? $result
      : null,
  );

  function endpoint(
    type: string | undefined,
    id: string,
    person?: Participant | null,
  ) {
    if (
      !person ||
      typeof person.title !== "string" ||
      !person.title.trim() ||
      typeof person.id !== "string" ||
      !person.id
    )
      return null;
    if (type === "webgemeindezentrum") {
      // The public centre id differs from the UUID used by the line.
      if (
        !markers.some(
          (m) =>
            m.type === type && m.faden_endpoint_id === id && m.id === person.id,
        )
      )
        return null;
    } else if (person.id !== id || (type !== "node" && type !== "account"))
      return null;
    const next: NonNullable<Selection> = {
      type: type === "account" ? "garnrolle" : type,
      id: person.id,
    };
    return { next, title: person.title.trim() };
  }
</script>

{#snippet participant(label: string, item: ReturnType<typeof endpoint>)}
  {#if item}
    <button type="button" onclick={() => follow(item.next)}
      >{label} öffnen · {item.title}</button
    >
  {:else}
    <p>{label} nicht verfügbar</p>
  {/if}
{/snippet}

<section aria-label="Fadenverlauf">
  {#if $loading}
    <p role="status">Faden wird geladen…</p>
  {:else if current}
    <h3>
      {current.faden_type
        ? FADEN_TYPE_LABELS[current.faden_type]
        : "Verbindung"}
    </h3>
    {#if current.created_at}<p>
        Erstellt am {formatDate(current.created_at)}
      </p>{/if}
    {@render participant(
      "Ursprung",
      endpoint(current.source_type, current.source_id, current.source_details),
    )}
    {@render participant(
      "Ziel",
      endpoint(current.target_type, current.target_id, current.target_details),
    )}
  {:else}
    <p role="status">Dieser Faden ist nicht mehr verfügbar.</p>
  {/if}
</section>

<style>
  button {
    display: block;
    width: 100%;
    margin-block: 0.5rem;
    min-height: 44px;
    text-align: left;
    text-decoration: underline;
    overflow-wrap: anywhere;
    color: inherit;
    background: transparent;
    border: 1px solid currentColor;
    border-radius: 0.5rem;
    padding: 0.5rem;
    cursor: pointer;
  }
</style>
