<script lang="ts">
  import type { Snippet } from "svelte";
  import { Database, Folder } from "@lucide/svelte";
  import ActionMenu from "../components/ActionMenu.svelte";
  import StateSpinner from "../components/StateSpinner.svelte";
  import { desktopLocation } from "../desktop-location.ts";
  import WgseIcon from "../icons/WgseIcon.svelte";
  import type { Inventory } from "./api.ts";
  import type { ReferenceSection } from "./routes.ts";
  import { referenceText as t } from "./strings.ts";

  let {
    section,
    title,
    intro,
    demo,
    inventory,
    folderStatus,
    folderError,
    creating,
    loading,
    createFolders,
    actions,
  }: {
    section: ReferenceSection;
    title: string;
    intro: string;
    demo: boolean;
    inventory?: Inventory;
    folderStatus: string;
    folderError: boolean;
    creating: boolean;
    loading: boolean;
    createFolders: () => void;
    actions?: Snippet;
  } = $props();

  let dataPathsOpen = $state(false);
  const { remote } = desktopLocation();
  const folderLabel = $derived(section === "genomes" ? t.genomeRoot : t.dataRoot);
  const folderPath = $derived(
    section === "genomes"
      ? (inventory?.status.referenceGenomeLibrary.path ?? inventory?.status.referenceLibrary.path)
      : inventory?.status.referenceLibrary.path
  );
  const secondaryPath = $derived(
    section === "genomes" &&
      inventory?.status.referenceGenomeLibrary.path &&
      inventory.status.referenceGenomeLibrary.path !== inventory.status.referenceLibrary.path
      ? inventory.status.referenceLibrary.path
      : undefined
  );
</script>

<div class="heading">
  <div>
    <h1 class:heading-title={section === "genomes" || section === "data"}>
      {#if section === "genomes"}<WgseIcon name="reference-genome" size={18} aria-hidden="true" />
      {:else if section === "data"}<Database size={18} aria-hidden="true" />{/if}{title}
    </h1>
    <p>{intro}</p>
  </div>
  {#if actions && !demo}
    <div class="refresh-slot">
      <div class="ref-actions">
        {@render actions()}
        {#if section === "data"}
          <ActionMenu label={t.view}>
            {#snippet children(close: () => void)}
              <a role="menuitem" href="/next/references/examples">{t.examplesLink}</a>
              {#if folderPath && !remote()}
                <a role="menuitem" href="/next/settings">{t.chooseFolder}</a>
                <button
                  type="button"
                  role="menuitem"
                  onclick={() => {
                    close();
                    dataPathsOpen = !dataPathsOpen;
                  }}
                >
                  {t.showPaths}
                </button>
              {/if}
            {/snippet}
          </ActionMenu>
        {/if}
      </div>
      {#if section !== "examples"}
        <div class="refresh-status" role="status" aria-live="polite">
          {#if loading && inventory}
            <StateSpinner />
            <span>{t.loading}</span>
          {/if}
        </div>
      {/if}
    </div>
  {/if}
</div>

{#if !demo && section !== "examples" && inventory}
  {#if folderPath && !remote() && section !== "data"}
    <div class="folder-strip" aria-label={t.locations}>
      <a class="ui-button" data-size="small" href="/next/settings">
        <Folder size={16} aria-hidden="true" />
        <span>{t.chooseFolder}</span>
      </a>
      <details class="folder-paths-disclosure">
        <summary>{t.showPaths}</summary>
        <dl class="folder-paths-list">
          <div>
            <dt>{folderLabel}</dt>
            <dd><code>{folderPath}</code></dd>
          </div>
          {#if secondaryPath}
            <div>
              <dt>{t.dataRoot}</dt>
              <dd><code>{secondaryPath}</code></dd>
            </div>
          {/if}
        </dl>
      </details>
    </div>
  {/if}

  {#if section === "data" && dataPathsOpen && folderPath && !remote()}
    <dl class="folder-paths-list data-paths">
      <div>
        <dt>{folderLabel}</dt>
        <dd><code>{folderPath}</code></dd>
      </div>
    </dl>
  {/if}

  {#if folderStatus}<p role="status">{folderStatus}</p>{/if}
  {#if folderError}<p role="alert">{t.folderError}</p>{/if}

  {#if inventory.folders && inventory.folders.state !== "ready"}
    <div class="sheet folder-notice">
      <strong>{inventory.folders.state === "setup" ? t.notSetUp : t.disconnected}</strong>
      {#if inventory.folders.canCreate && !remote()}<p>{t.setupHelp}</p>{/if}
      {#if !remote()}
        <ul>
          {#each inventory.folders.missingLabels ?? inventory.folders.missing as folder (folder)}
            <li><code>{folder}</code></li>
          {/each}
        </ul>
      {/if}
      {#if inventory.folders.canCreate && !remote()}
        <div class="ref-actions">
          <button class="utility-button" type="button" disabled={creating || loading} onclick={createFolders}>
            {t.createFolders}
          </button>
        </div>
      {/if}
    </div>
  {:else if section === "genomes" && !inventory.status.referenceGenomeLibrary.available}
    <p class="notice">{t.disconnected}</p>
  {:else if !inventory.status.referenceLibrary.exists}
    <p class="notice">{t.annotationsDisconnected}</p>
  {/if}
{/if}

<style>
  .heading-title {
    display: inline-flex;
    align-items: center;
    gap: 10px;
  }
  .heading-title :global(svg) {
    flex: none;
  }
  .ref-actions {
    display: flex;
    flex-wrap: wrap;
    gap: var(--sp-1);
    align-items: center;
  }
  .folder-strip {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px 14px;
    margin-block-end: var(--sp-3);
    color: var(--c-text-2);
    font-size: var(--fs-sm);
  }
  .folder-strip :global(svg) {
    flex: none;
  }
  .folder-paths-disclosure {
    font-size: var(--fs-xs);
    color: var(--c-text-2);
  }
  .folder-paths-disclosure[open] {
    flex: 1 0 100%;
  }
  .folder-paths-disclosure > summary {
    cursor: pointer;
    color: var(--c-text-2);
    font-weight: 500;
    user-select: none;
  }
  .folder-paths-disclosure > summary:hover {
    color: var(--c-text);
  }
  .folder-paths-list {
    display: grid;
    gap: 6px;
    margin: 8px 0 0;
    padding: 8px 12px;
    border: 1px solid var(--c-border);
    border-radius: var(--v2-r);
    background: var(--c-surface);
  }
  .folder-paths-list > div {
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: 2px 8px;
    min-inline-size: 0;
  }
  .folder-paths-list dt {
    font-weight: 600;
    color: var(--c-text);
  }
  .folder-paths-list dd {
    margin: 0;
    min-inline-size: 0;
    overflow-wrap: anywhere;
  }
  .folder-paths-list code {
    font-size: var(--fs-xs);
    color: var(--c-text-2);
  }
  .data-paths {
    margin-block-end: var(--sp-3);
  }
  .folder-notice {
    padding: 12px 14px;
    margin-block-end: var(--sp-3);
    overflow-wrap: anywhere;
  }
  .folder-notice p,
  .folder-notice ul {
    margin-block: 6px;
  }
  .notice {
    margin-block: 0 var(--sp-3);
    color: var(--c-text-2);
  }
  @media (max-width: 720px) {
    .heading {
      flex-wrap: wrap;
    }
  }
</style>
