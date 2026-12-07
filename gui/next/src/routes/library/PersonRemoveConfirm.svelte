<script lang="ts">
  import { onMount } from "svelte";
  import { bytes } from "../../jobs/format.ts";
  import { previewRemovableOutputs, type RemovableOutputsPreview } from "../../library-edit.ts";
  import type { Person } from "../../library.ts";
  import { text } from "../../strings.ts";
  import { metaText, type RemoveOutputsState } from "./metadata-text.ts";

  let {
    person,
    disabled = false,
    onState,
  }: {
    person: Person;
    disabled?: boolean;
    onState: (state: RemoveOutputsState) => void;
  } = $props();

  let loading = $state(true);
  let loadFailed = $state(false);
  let preview = $state<RemovableOutputsPreview>();
  let deleteOutputs = $state(false);
  let confirmedDelete = $state(false);

  const outputFiles = $derived(preview?.files ?? []);
  const canDelete = $derived(Boolean(preview?.destructive_allowed) && outputFiles.length > 0);

  $effect(() => {
    if (!deleteOutputs) confirmedDelete = false;
    onState({
      deleteOutputs: canDelete && deleteOutputs,
      confirmedDelete: canDelete && deleteOutputs && confirmedDelete,
      fileIds: outputFiles.map((file) => file.id),
      version: preview?.version,
      loading,
    });
  });

  onMount(() => {
    const scope = new AbortController();
    void previewRemovableOutputs(person.id, scope.signal)
      .then((result) => {
        if (scope.signal.aborted) return;
        preview = result;
      })
      .catch(() => {
        if (scope.signal.aborted) return;
        loadFailed = true;
      })
      .finally(() => {
        if (!scope.signal.aborted) loading = false;
      });
    return () => scope.abort();
  });
</script>

<p>{text.removePersonHelp(person.name)}</p>

{#if loading}
  <p class="outputs-note" role="status">{metaText.loadingOutputs}</p>
{:else if loadFailed}
  <p class="outputs-note">{metaText.outputsLoadFailed}</p>
{:else if outputFiles.length === 0}
  <p class="outputs-note">{metaText.noGeneratedOutputs}</p>
{:else}
  <div class="delete-outputs-panel">
    <label class="checkbox-row">
      <input type="checkbox" bind:checked={deleteOutputs} disabled={disabled || !canDelete} />
      <span>{metaText.deleteOutputsToggle(outputFiles.length)}</span>
    </label>
    <p class="outputs-note">
      {preview?.destructive_allowed ? metaText.deleteOutputsLabNote : metaText.deleteOutputsDisabled}
    </p>
    {#if canDelete && deleteOutputs}
      <div class="delete-outputs-list">
        <p class="delete-outputs-heading">{metaText.deleteOutputsListHeading}</p>
        <ul>
          {#each outputFiles as item (item.id)}
            <li>
              <strong><bdi>{item.name}</bdi></strong>
              <span class="output-size">{bytes(item.size_bytes)}</span>
              <span class="library-path"><bdi>{item.path}</bdi></span>
              {#if item.indexes.length}
                <span class="library-path">{metaText.deleteOutputsIndexes(item.indexes.join(", "))}</span>
              {/if}
            </li>
          {/each}
        </ul>
        <label class="checkbox-row confirm-delete-row">
          <input type="checkbox" bind:checked={confirmedDelete} {disabled} />
          <span>{metaText.deleteOutputsConfirmCheck(outputFiles.length)}</span>
        </label>
      </div>
    {/if}
  </div>
{/if}

<style>
  .outputs-note {
    color: var(--c-text-2);
    font-size: var(--fs-sm);
  }
  .delete-outputs-panel {
    display: grid;
    gap: var(--sp-2);
    padding: var(--sp-3);
    border: 1px solid var(--c-border);
    border-radius: var(--v2-r);
    background: var(--c-surface-2);
  }
  .checkbox-row {
    display: flex;
    align-items: flex-start;
    gap: var(--sp-2);
    font-weight: var(--fw-semibold);
    cursor: pointer;
  }
  .checkbox-row input[type="checkbox"] {
    inline-size: auto;
    min-block-size: auto;
    margin-block-start: 0.25em;
    flex: none;
  }
  .delete-outputs-list {
    display: grid;
    gap: var(--sp-2);
    border-top: 1px solid var(--c-border);
    padding-block-start: var(--sp-2);
  }
  .delete-outputs-heading {
    font-size: var(--fs-sm);
    font-weight: var(--fw-semibold);
    color: var(--c-danger);
  }
  .delete-outputs-list ul {
    margin: 0;
    padding-inline-start: 1.2em;
    max-block-size: 11rem;
    overflow-y: auto;
    display: grid;
    gap: var(--sp-2);
    font-size: var(--fs-sm);
  }
  .delete-outputs-list li {
    display: grid;
    gap: 2px;
  }
  .output-size {
    color: var(--c-text-2);
    font-size: var(--fs-xs);
  }
  .confirm-delete-row {
    color: var(--c-danger);
    font-size: var(--fs-sm);
  }
</style>
