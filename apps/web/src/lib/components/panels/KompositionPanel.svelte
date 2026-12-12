<script lang="ts">
  import { hasRenderableMapPosition } from "$lib/map/coordinates";
  import { browser } from "$app/environment";
  import { goto, invalidateAll } from "$app/navigation";
  import {
    kompositionDraft,
    lastCreatedNodeId,
    leaveToNavigation,
    systemState,
  } from "$lib/stores/uiView";
  import { authStore } from "$lib/auth/store";
  import { sensitiveSession } from "$lib/auth/sensitiveSession";
  import { rememberGarnrolleLocation } from "$lib/garnrolle/locationHandoff";
  import { createNode, ApiRequestError } from "$lib/api/domainWrites";
  import { listMyCircles, type AudienceCircle } from "$lib/api/audienceCircles";
  import {
    getNodeAudience,
    setNodeAudience,
    type NodeAudienceScope,
  } from "$lib/api/nodeAudience";
  import { combineKnottingTags, type KnottingTopic } from "$lib/knottingTopics";
  import { NODE_KIND_OPTIONS, isNodeKind } from "$lib/ui/productLanguage";
  import KnottingTopicsSelector from "$lib/components/KnottingTopicsSelector.svelte";
  import { onMount, tick } from "svelte";

  let title = $state("");
  let description = $state("");
  let address = $state("");
  let nodeType = $state("");
  let topics: KnottingTopic[] = $state([]);
  let isSubmitting = $state(false);
  let audienceScope: NodeAudienceScope = $state("public");
  let availableCircleList: AudienceCircle[] = $state([]);
  let chosenCircleIds: string[] = $state([]);
  let circleLoadError = $state("");
  let privateCreatedNodeId: string | null = $state(null);
  let createdNodeId: string | null = $state(null);
  let staleCreatedNode = $state(false);
  let activeCircles = $derived(
    availableCircleList.filter(
      (circle) =>
        circle.state === "active" && circle.membership_status === "active",
    ),
  );
  let titleInput: HTMLInputElement | null = $state(null);

  let titleError = $state(false);
  let geographic = $state(true);
  let formError: string | null = $state(null);

  // One operation id identifies one semantic user action. A transport failure
  // may hide a successful server write, so retries reuse the same id while the
  // payload stays unchanged. Editing the form starts a new semantic action.
  let nodeOperationId: string | null = null;
  let nodeOperationSignature: string | null = null;

  let canWrite = $derived($authStore.authenticated);
  let placingGarnrolle = $derived(
    $kompositionDraft?.mode === "place-garnrolle",
  );
  let canSubmit = $derived.by(() => {
    const selected: NodeAudienceScope = audienceScope;
    return (
      privateCreatedNodeId === null &&
      createdNodeId === null &&
      !!title.trim() &&
      isNodeKind(nodeType) &&
      (!geographic || !!$kompositionDraft?.lngLat) &&
      (selected !== "circles" ||
        (chosenCircleIds.length > 0 && chosenCircleIds.length <= 8))
    );
  });

  onMount(async () => {
    await tick();
    titleInput?.focus();
  });

  // The circle picker is a view onto the existing confirmed memberships,
  // not a location-derived list or a second house resource store.
  $effect(() => {
    const actor = $authStore.authenticated ? $authStore.account_id : null;
    availableCircleList = [];
    chosenCircleIds = [];
    circleLoadError = "";
    if (!actor) return;
    const controller = new AbortController();
    void listMyCircles(controller.signal)
      .then((circles) => {
        if (!controller.signal.aborted) availableCircleList = circles;
      })
      .catch(() => {
        if (!controller.signal.aborted)
          circleLoadError = "Gemeinschaften konnten nicht geladen werden.";
      });
    return () => controller.abort();
  });

  function toggleAudienceCircle(id: string, checked: boolean) {
    chosenCircleIds = checked
      ? [...chosenCircleIds, id]
      : chosenCircleIds.filter((value) => value !== id);
    formError = null;
  }

  function operationIdForNode(payload: {
    title: string;
    kind: string;
    address: string | null;
    location: { lat: number; lon: number } | null;
    summary?: string;
    tags: string[];
    search_visibility?: "private";
    audience_scope: NodeAudienceScope;
    circle_ids: string[];
  }): string {
    const signature = JSON.stringify(payload);
    if (!nodeOperationId || nodeOperationSignature !== signature) {
      nodeOperationId = crypto.randomUUID();
      nodeOperationSignature = signature;
    }
    return nodeOperationId;
  }

  async function returnToGarnrolleSettings(withLocation: boolean) {
    formError = null;
    const location = withLocation ? $kompositionDraft?.lngLat : undefined;
    const accountId = $authStore.account_id;
    if (withLocation) {
      if (!browser || !location || !accountId) {
        formError =
          "Der private Kartenanker konnte nicht für die Rückkehr gespeichert werden. Bitte versuche es erneut.";
        return;
      }
      const selected = { lat: location[1], lon: location[0] };
      const memoryReady = rememberGarnrolleLocation(accountId, selected);
      const stored = sensitiveSession.write(
        accountId,
        `weltgewebe:garnrolle-return-location:${accountId}`,
        JSON.stringify(selected),
      );
      if (!stored && !memoryReady) {
        formError =
          "Der private Kartenanker konnte nicht sicher an dein Profil übergeben werden. Bitte melde dich erneut an.";
        return;
      }
    }
    leaveToNavigation();
    await goto("/settings#meine-garnrolle");
  }

  export function requestClose() {
    handleCancel();
  }

  function handleCancel() {
    if (placingGarnrolle) {
      void returnToGarnrolleSettings(false);
      return;
    }
    leaveToNavigation();
  }

  function describeCreateNodeError(err: unknown): string {
    if (err instanceof ApiRequestError) {
      if (err.status === 401 || err.status === 403) {
        return "Du hast keine Berechtigung, einen Knoten anzulegen.";
      }
      if (err.status === 400) {
        return "Bitte prüfe deine Eingaben: Name und Knotenart sowie ein gültiger optionaler Ort werden benötigt.";
      }
      if (err.status === 409) {
        return "Dieser Knoten existiert bereits.";
      }
    }
    return "Der Knoten konnte nicht gespeichert werden. Bitte versuche es später erneut.";
  }

  async function finalizeSuccess(nodeId: string) {
    await invalidateAll();
    if (geographic) lastCreatedNodeId.set(nodeId);
    leaveToNavigation();
    if (!geographic)
      await goto(`/map?focus=node:${encodeURIComponent(nodeId)}`);
  }

  async function handleSubmit(e: Event) {
    e.preventDefault();
    // Creation has already succeeded: never re-POST this canonical node after
    // its separate audience grant fails. Open the persisted private node.
    if (privateCreatedNodeId !== null || createdNodeId !== null) return;
    formError = null;
    titleError = !title.trim();

    if (!canSubmit || titleError || !canWrite) {
      return;
    }

    isSubmitting = true;
    try {
      // Create a local snapshot to guard against stale state transitions
      const submitDraft = $kompositionDraft;
      const location =
        geographic && submitDraft?.lngLat
          ? { lat: submitDraft.lngLat[1], lon: submitDraft.lngLat[0] }
          : null;
      if (location && !hasRenderableMapPosition(location)) {
        formError = "Die Koordinaten sind ungültig.";
        return;
      }

      const creator = $authStore.account_id;
      const selectedCircleIds =
        audienceScope === "circles" ? [...chosenCircleIds].sort() : [];
      const nodePayload = {
        title: title.trim(),
        kind: nodeType,
        address: address.trim() || null,
        location,
        summary: description.trim() || undefined,
        tags: combineKnottingTags(topics, []),
        // A restricted node must be private from its FIRST canonical INSERT.
        // Giving it to a circle happens only after this durable owner-only step.
        ...(audienceScope === "public"
          ? {}
          : { search_visibility: "private" as const }),
      };
      const node = await createNode({
        ...nodePayload,
        operation_id: operationIdForNode({
          ...nodePayload,
          audience_scope: audienceScope,
          circle_ids: selectedCircleIds,
        }),
      });
      createdNodeId = node.id;

      if (audienceScope === "circles") {
        if (!creator || $authStore.account_id !== creator) {
          privateCreatedNodeId = node.id;
          formError =
            "Der Knoten ist privat gespeichert. Nach einem Kontowechsel kann er nicht automatisch freigegeben werden.";
          return;
        }
        try {
          const initial = await getNodeAudience(node.id);
          await setNodeAudience(node.id, "circles", selectedCircleIds, {
            scope: initial.scope,
            circle_ids: initial.circle_ids,
          });
        } catch {
          // Never fall back to creating a public node or a new duplicate.
          privateCreatedNodeId = node.id;
          formError =
            "Der Knoten wurde privat gespeichert, aber die Gemeinschaftsfreigabe ist fehlgeschlagen. Du kannst sie direkt am Knoten nachholen.";
          return;
        }
      }

      // Guard: only proceed if we are still in komposition state and the
      // draft hasn't been replaced in the meantime.
      if ($systemState === "komposition" && $kompositionDraft === submitDraft) {
        // Der Faden ist keine zweite Nutzeraktion. Der Server hat ihn bereits
        // als Projektion derselben Webungsaktion erzeugt oder die Anfrage
        // fehlgeschlagen zurückgegeben.
        await finalizeSuccess(node.id);
      } else if ($systemState === "komposition") {
        // A new map point replaced this draft while the earlier POST was
        // pending. Keep the committed result visible without re-posting it.
        staleCreatedNode = true;
      }
    } catch (err) {
      formError = createdNodeId
        ? "Der Knoten wurde gespeichert, aber die Anzeige konnte nicht aktualisiert werden. Öffne den gespeicherten Knoten über den Link."
        : describeCreateNodeError(err);
    } finally {
      isSubmitting = false;
    }
  }
</script>

<div class="komposition-mode">
  {#if !canWrite}
    <div class="state-pending">
      {#if $authStore.state === "checking"}
        <p role="status">Anmeldung wird geprüft…</p>
      {:else if $authStore.state === "degraded"}
        <p role="status">Anmeldung konnte nicht geprüft werden.</p>
        <button
          type="button"
          class="btn btn-secondary"
          onclick={() => authStore.checkAuth({ force: true })}
          >Erneut prüfen</button
        >
      {:else}
        <p>Zum Beitragen brauchst du eine Anmeldung.</p>
        <a href="/login">Mit E-Mail anmelden</a>
      {/if}
    </div>
    <div class="actions">
      <button type="button" class="btn btn-secondary" onclick={handleCancel}
        >Schließen</button
      >
    </div>
  {:else if staleCreatedNode && createdNodeId}
    <div
      class="state-set"
      role="status"
      data-testid="node-creation-stale-draft"
    >
      <p><strong>Knoten gespeichert</strong></p>
      <p>
        Während des Speicherns wurde ein anderer Kartenort gewählt. Der Knoten
        wurde am ursprünglich gewählten Ort gespeichert.
      </p>
      <a href={"/map?focus=node:" + encodeURIComponent(createdNodeId)}>
        Gespeicherten Knoten öffnen
      </a>
      <div class="actions">
        <button type="button" class="btn btn-secondary" onclick={handleCancel}>
          Zur Karte
        </button>
      </div>
    </div>
  {:else if placingGarnrolle}
    <div data-testid="garnrolle-placement">
      {#if formError}
        <div class="form-error" role="alert">{formError}</div>
      {/if}
      {#if $kompositionDraft?.lngLat}
        <div class="state-set">
          <p><strong>Privater Kartenanker gewählt</strong></p>
          <p class="ghost">
            Prüfe, ob dies dein gewünschter privater Anker ist. Zum Verschieben
            tippe oder klicke einfach auf eine andere Stelle. Vorhandene
            Garnrollen und Knoten sind während der Wahl transparent und
            durchklickbar. Ein Tipp nahe einer exakt öffentlich verorteten
            Garnrolle übernimmt deren genauen Kartenpunkt. Erst in den
            Einstellungen entscheidest du über die öffentliche Sichtbarkeit und
            speicherst deine Garnrolle.
          </p>
        </div>
      {:else}
        <div class="state-pending">
          <p><strong>Ort ausstehend</strong></p>
          <p>
            Tippe oder klicke auf den gewünschten Ort auf der Karte, um den
            Punkt zu setzen. Andere Garnrollen und Knoten erscheinen dafür
            transparent und blockieren das Tippen nicht. Ein Tipp nahe einer
            exakt öffentlich sichtbaren Garnrolle übernimmt ihre genaue
            Kartenposition. Du kannst den Punkt danach bestätigen oder erneut
            setzen. (Ein längeres Gedrückthalten funktioniert ebenfalls.)
          </p>
        </div>
      {/if}
      <div class="actions">
        <button
          type="button"
          class="btn btn-secondary"
          onclick={() => returnToGarnrolleSettings(false)}
        >
          Abbrechen
        </button>
        <button
          type="button"
          class="btn btn-primary"
          disabled={!$kompositionDraft?.lngLat}
          onclick={() => returnToGarnrolleSettings(true)}
          data-testid="confirm-garnrolle-location"
        >
          Diesen Punkt übernehmen
        </button>
      </div>
    </div>
  {:else}
    <form onsubmit={handleSubmit} class="komposition-form">
      <label
        ><input
          type="checkbox"
          bind:checked={geographic}
          disabled={isSubmitting}
        /> Mit Kartenort</label
      >
      {#if !geographic}
        <p>
          Dieser Knoten hat keinen Kartenort. Er bleibt über die Knotenansicht,
          Suche und Links erreichbar.
        </p>
      {:else if $kompositionDraft?.lngLat}
        <div class="state-set">
          <p><strong>Ort gewählt</strong></p>
          <p class="ghost">
            Du kannst den Ort ändern, indem du einen anderen Punkt auf der Karte
            etwa eine Sekunde gedrückt hältst.
          </p>
        </div>
      {:else}
        <div class="state-pending">
          <p><strong>Ort ausstehend</strong></p>
          <p>
            Halte den gewünschten Ort auf der Karte etwa eine Sekunde gedrückt.
          </p>
        </div>
      {/if}

      {#if formError}
        <div class="form-error" role="alert">
          {formError}
          {#if privateCreatedNodeId}
            <a
              href={`/map?focus=node:${encodeURIComponent(privateCreatedNodeId)}`}
            >
              Privat gespeicherten Knoten öffnen
            </a>
          {:else if createdNodeId}
            <a href={"/map?focus=node:" + encodeURIComponent(createdNodeId)}>
              Gespeicherten Knoten öffnen
            </a>
          {/if}
        </div>
      {/if}

      <div class="form-group">
        <label for="nodeType">Knotenart</label>
        <select
          id="nodeType"
          bind:value={nodeType}
          class="input"
          disabled={isSubmitting}
        >
          <option value="" disabled>Art auswählen</option>
          {#each NODE_KIND_OPTIONS as option}
            <option value={option.id}>{option.label}</option>
          {/each}
        </select>
      </div>

      <div class="form-group">
        <label for="title">Name *</label>
        <input
          type="text"
          id="title"
          bind:this={titleInput}
          bind:value={title}
          class="input"
          class:error={titleError}
          placeholder="Name des Knotens"
          disabled={isSubmitting}
          required
          aria-invalid={titleError}
          aria-describedby={titleError ? "title-error" : undefined}
        />
        {#if titleError}
          <span id="title-error" class="error-msg">Name ist erforderlich</span>
        {/if}
      </div>

      <KnottingTopicsSelector
        id="create-knot-topics"
        bind:value={topics}
        disabled={isSubmitting}
      />

      <div class="form-group">
        <label for="address">Adresse (optional)</label>
        <input
          type="text"
          id="address"
          bind:value={address}
          class="input"
          placeholder="Straße, Hausnummer, Ort"
          disabled={isSubmitting}
        />
      </div>

      <div class="form-group">
        <label for="description">Kurze Beschreibung</label>
        <textarea
          id="description"
          bind:value={description}
          class="input"
          placeholder="Worum geht es hier?"
          rows="4"
          disabled={isSubmitting}></textarea>
      </div>

      <div class="form-group">
        <label for="new-node-audience-scope"
          >Sichtbarkeit des neuen Knotens</label
        >
        <select
          id="new-node-audience-scope"
          bind:value={audienceScope}
          class="input"
          disabled={isSubmitting}
        >
          <option value="public">Öffentlich</option>
          <option value="private">Nur ich</option>
          <option value="circles">Nur ausgewählte Gemeinschaften</option>
        </select>
        {#if audienceScope === "circles"}
          <fieldset class="audience-circles" disabled={isSubmitting}>
            <legend>Gemeinschaften auswählen</legend>
            {#each activeCircles as circle (circle.id)}
              <label>
                <input
                  type="checkbox"
                  checked={chosenCircleIds.includes(circle.id)}
                  disabled={!chosenCircleIds.includes(circle.id) &&
                    chosenCircleIds.length >= 8}
                  onchange={(event) =>
                    toggleAudienceCircle(
                      circle.id,
                      event.currentTarget.checked,
                    )}
                />
                {circle.name}
              </label>
            {:else}
              <p class="ghost">Keine bestätigte Gemeinschaft verfügbar.</p>
            {/each}
            {#if circleLoadError}
              <p role="alert">{circleLoadError}</p>
            {/if}
          </fieldset>
        {/if}
      </div>

      <div class="actions">
        <button
          type="button"
          class="btn btn-secondary"
          onclick={handleCancel}
          disabled={isSubmitting}
        >
          Abbrechen
        </button>
        <button
          type="submit"
          class="btn btn-primary"
          disabled={isSubmitting || !canSubmit}
        >
          {isSubmitting ? "Wird geknüpft…" : "Knoten knüpfen"}
        </button>
      </div>
    </form>
  {/if}
</div>

<style>
  .komposition-mode {
    min-height: 0;
  }

  .state-set,
  .state-pending {
    background: var(--panel-border, rgba(255, 255, 255, 0.06));
    padding: 1rem;
    border-radius: var(--radius, 8px);
    margin-bottom: 1.5rem;
  }

  .state-pending {
    border: 2px dashed var(--muted, #9aa4b2);
    background: transparent;
  }

  .ghost {
    color: var(--muted, #9aa4b2);
    font-size: 0.85rem;
    margin-top: 0.5rem;
  }

  .form-error {
    background: rgba(255, 107, 107, 0.12);
    border: 1px solid #ff6b6b;
    border-radius: var(--radius, 8px);
    color: var(--text, #e9eef5);
    padding: 0.75rem 1rem;
    margin-bottom: 1.25rem;
    font-size: 0.9rem;
  }

  .form-group {
    margin-bottom: 1.25rem;
  }

  label {
    display: block;
    margin-bottom: 0.5rem;
    font-weight: 500;
    color: var(--text, #e9eef5);
  }

  .input {
    width: 100%;
    padding: 0.75rem;
    border: 1px solid var(--panel-border, rgba(255, 255, 255, 0.06));
    border-radius: var(--radius, 6px);
    font-family: inherit;
    font-size: 1rem;
    background: var(--bg, #0f1115);
    color: var(--text, #e9eef5);
    box-sizing: border-box;
  }

  .input:focus {
    outline: none;
    border-color: var(--accent, #6aa6ff);
    box-shadow: 0 0 0 2px var(--accent-soft, rgba(106, 166, 255, 0.18));
  }

  .input.error {
    border-color: #ff6b6b;
  }

  .error-msg {
    color: #ff6b6b;
    font-size: 0.85rem;
    display: block;
    margin-top: 0.25rem;
  }

  textarea.input {
    resize: vertical;
  }

  .actions {
    display: flex;
    gap: 1rem;
    margin-top: 2rem;
  }

  .btn {
    flex: 1;
    padding: 0.75rem;
    border: none;
    border-radius: var(--radius, 6px);
    font-size: 1rem;
    font-weight: 500;
    cursor: pointer;
    transition: all 0.2s;
  }

  .btn:disabled {
    opacity: 0.5;
    cursor: not-allowed;
  }

  .btn-primary {
    background: var(--accent, #6aa6ff);
    color: var(--bg);
  }

  .btn-primary:hover:not(:disabled) {
    background: #5088e0;
  }

  .btn-secondary {
    background: var(--bg, #0f1115);
    color: var(--text, #e9eef5);
    border: 1px solid var(--panel-border, rgba(255, 255, 255, 0.06));
  }

  .btn-secondary:hover:not(:disabled) {
    background: var(--panel-border, rgba(255, 255, 255, 0.1));
  }
</style>
