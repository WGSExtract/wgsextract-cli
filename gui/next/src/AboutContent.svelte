<script lang="ts">
  import { aboutVersionRows, aboutVersions, formatVersionsForCopy, PROJECT_REPOSITORY_URL } from "./about.ts";
  import ExternalLink from "./routes/learn/ExternalLink.svelte";
  import type { DesktopSettings } from "./settings/api.ts";
  import { settingsText } from "./settings/strings.ts";
  import type { UpdateResult } from "./settings/updates.ts";
  import { text } from "./strings.ts";

  let {
    settings,
    update,
    checkUpdate,
    inline = false,
    showHostName = false,
    onNavigate,
    copyStatus: externalCopyStatus,
  }: {
    settings?: DesktopSettings;
    update?: UpdateResult;
    checkUpdate?: () => void;
    inline?: boolean;
    showHostName?: boolean;
    onNavigate?: () => void;
    copyStatus?: "copied" | "failed";
  } = $props();

  let localCopyStatus = $state<"copied" | "failed">();
  const copyStatus = $derived(inline ? localCopyStatus : externalCopyStatus);
  const versions = $derived(aboutVersions(settings, update?.currentVersion));
  const rows = $derived(aboutVersionRows(versions));

  async function copyVersions() {
    try {
      await navigator.clipboard.writeText(formatVersionsForCopy(versions));
      localCopyStatus = "copied";
    } catch {
      localCopyStatus = "failed";
    }
  }
</script>

<div class="about-content">
  <p>{text.aboutLicense}</p>
  <dl class="about-versions">
    {#each rows as row (row.id)}
      <div class="about-version-row">
        <dt>{row.label}</dt>
        <dd>{row.value}</dd>
      </div>
    {/each}
    {#if showHostName && settings?.hostName}
      <div class="about-version-row">
        <dt>{settingsText.computerName}</dt>
        <dd>{settings.hostName}</dd>
      </div>
    {/if}
  </dl>
  <p>
    {text.aboutSource}
    <ExternalLink href={PROJECT_REPOSITORY_URL} onOpenSettings={onNavigate}>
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
  {#if inline}
    <div class="utility-actions">
      <button type="button" class="utility-button" onclick={copyVersions}>
        {text.aboutCopyVersions}
      </button>
    </div>
  {/if}
  {#if copyStatus === "copied"}
    <p class="about-copy-status" role="status">{text.aboutVersionsCopied}</p>
  {:else if copyStatus === "failed"}
    <p class="about-copy-error" role="alert">{text.aboutVersionsCopyFailed}</p>
  {/if}
</div>

<style>
  .about-content {
    display: grid;
    gap: var(--sp-3);
  }
  .about-content > p {
    margin: 0;
  }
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
