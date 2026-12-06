<script lang="ts">
  import { onMount } from "svelte";
  import {
    aboutVersionRows,
    aboutVersions,
    formatVersionsForCopy,
    PROJECT_REPOSITORY_URL,
    refreshLocalAboutVersions,
  } from "./about.ts";
  import ExternalLink from "./routes/learn/ExternalLink.svelte";
  import type { DesktopSettings } from "./settings/api.ts";
  import { settingsText } from "./settings/strings.ts";
  import type { UpdateResult } from "./settings/updates.ts";
  import { text } from "./strings.ts";
  let {
    demo = false,
    settings,
    update,
    checkUpdate,
    refresh,
    close,
  }: {
    demo?: boolean;
    settings?: DesktopSettings;
    update?: UpdateResult;
    checkUpdate?: () => void;
    refresh?: (patch: Partial<DesktopSettings>) => void;
    close: () => void;
  } = $props();
  let dialog: HTMLDialogElement;
  let closed = false;
  let copyStatus = $state<"copied" | "failed">();
  const versions = $derived(aboutVersions(settings, update?.currentVersion));
  const rows = $derived(aboutVersionRows(versions));

  onMount(() => {
    dialog.showModal();
    if (demo || !refresh || settings?.cliVersion) return;
    const controller = new AbortController();
    void refreshLocalAboutVersions(controller.signal).then((fresh) => {
      if (fresh && !controller.signal.aborted) refresh(fresh);
    });
    return () => controller.abort();
  });

  function dismiss() {
    if (closed) return;
    closed = true;
    if (dialog.open) dialog.close();
    close();
  }

  async function copyVersions() {
    try {
      await navigator.clipboard.writeText(formatVersionsForCopy(versions));
      copyStatus = "copied";
    } catch {
      copyStatus = "failed";
    }
  }
</script>

<dialog bind:this={dialog} class="library-dialog about-dialog" aria-labelledby="about-title" onclose={dismiss}>
  <header><h2 id="about-title">{text.aboutTitle}</h2></header>
  <div class="library-dialog-body">
    <p>{text.aboutLicense}</p>
    <dl class="about-versions">
      {#each rows as row (row.id)}
        <div class="about-version-row">
          <dt>{row.label}</dt>
          <dd>{row.value}</dd>
        </div>
      {/each}
    </dl>
    <p>
      {text.aboutSource}
      <ExternalLink href={PROJECT_REPOSITORY_URL} onOpenSettings={dismiss}>
        {PROJECT_REPOSITORY_URL}
      </ExternalLink>
    </p>
    {#if update?.availableVersion}
      <p><strong>{settingsText.updateAvailable(update.availableVersion)}</strong></p>
      {#if update.body}<details>
          <summary>{settingsText.updateNotes}</summary>
          <p class="release-notes">{update.body.slice(0, 16_384)}</p>
        </details>{/if}
      {#if checkUpdate}<button type="button" class="ui-button" onclick={checkUpdate}>
          {settingsText.updateCheck}
        </button>{/if}
    {:else if update}
      <p>{settingsText.updateCurrent}</p>
    {/if}
    {#if copyStatus === "copied"}
      <p class="about-copy-status" role="status">{text.aboutVersionsCopied}</p>
    {:else if copyStatus === "failed"}
      <p class="about-copy-error" role="alert">{text.aboutVersionsCopyFailed}</p>
    {/if}
  </div>
  <footer>
    <button type="button" class="ui-button push-start" onclick={copyVersions}>
      {text.aboutCopyVersions}
    </button>
    <button type="button" class="primary" onclick={dismiss}>{text.done}</button>
  </footer>
</dialog>

<style>
  .about-versions {
    display: grid;
    gap: var(--sp-2);
    margin: 0;
  }
  .about-version-row {
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    gap: var(--sp-1) var(--sp-3);
    padding-block-end: var(--sp-2);
    border-bottom: 1px solid var(--c-border);
  }
  .about-version-row:last-child {
    padding-block-end: 0;
    border-bottom: none;
  }
  .about-version-row dt {
    color: var(--c-text-2);
  }
  .about-version-row dd {
    margin: 0;
    font-variant-numeric: tabular-nums;
    font-weight: var(--fw-semibold);
    overflow-wrap: anywhere;
  }
  .about-copy-status {
    color: var(--c-text-2);
    font-size: var(--fs-sm);
  }
  .about-copy-error {
    color: var(--c-warn);
    font-size: var(--fs-sm);
  }
  .release-notes {
    white-space: pre-wrap;
    overflow-wrap: anywhere;
  }
</style>
