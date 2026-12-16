<script lang="ts">
  import type { JobInvocation } from "./api.ts";
  import { jobsText as text } from "./text.ts";

  let { invocation }: { invocation: JobInvocation } = $props();
  let notice = $state("");

  async function copy() {
    try {
      await navigator.clipboard.writeText(invocation.command);
      notice = text.commandCopied;
    } catch {
      notice = text.commandCopyFailed;
    }
  }
</script>

<section class="job-log" aria-label={text.jobCommand}>
  <div class="job-row">
    <strong>{text.jobCommand}</strong>
    <span class="job-muted">{invocation.shell === "powershell" ? text.powerShell : text.posixShell}</span>
    <button class="job-button" type="button" onclick={copy}>{text.copyCommand}</button>
    {#if notice}<span role="status">{notice}</span>{/if}
  </div>
  <!-- svelte-ignore a11y_no_noninteractive_tabindex (Long commands need keyboard scrolling.) -->
  <pre role="region" aria-label={text.commandText} tabindex="0"><code>{invocation.command}</code></pre>
</section>

<style>
  section {
    display: grid;
    gap: 8px;
  }
  pre {
    margin: 0;
    max-height: 5rem;
    white-space: pre-wrap;
    overflow-wrap: anywhere;
  }
</style>
