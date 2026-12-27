<script lang="ts">
  import { settingsText as t } from "./strings.ts";
  let {
    log,
    title: titleProp,
    initiallyOpen = false,
  }: { log: string; title?: string; initiallyOpen?: boolean } = $props();
  const title = $derived(titleProp ?? t.progressLog);
  let feedback = $state("");
  async function copy() {
    try {
      await navigator.clipboard.writeText(log);
      feedback = t.logCopied;
    } catch {
      feedback = t.logCopyFailed;
    }
  }
</script>

{#if log}
  <details class="setup-log" open={initiallyOpen || undefined}>
    <summary>{title}</summary>
    <!-- svelte-ignore a11y_no_noninteractive_tabindex (Keyboard users can scroll the installation log.) -->
    <pre role="region" aria-label={title} tabindex="0">{log}</pre>
    <button class="utility-button" type="button" onclick={copy}>{t.copyLog}</button>
    {#if feedback}<small role="status">{feedback}</small>{/if}
  </details>
{/if}

<style>
  details {
    margin-block: 8px;
    min-width: 0;
  }
  summary {
    cursor: pointer;
  }
  pre {
    margin: 8px 0 10px;
    max-block-size: 16rem;
    overflow: auto;
    padding: 10px 12px;
    border: 1px solid var(--c-border);
    border-radius: var(--r-sm);
    background: var(--c-surface-2);
    color: var(--c-text);
    white-space: pre-wrap;
    overflow-wrap: anywhere;
    font-size: var(--fs-xs);
  }
</style>
