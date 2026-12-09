<script lang="ts">
  import type { JobsApi } from "../jobs/api.ts";
  import FailureNotice from "../jobs/FailureNotice.svelte";
  import type { SubmissionOrigin } from "../jobs/origin.ts";
  import type { Diagnostic } from "./api.ts";
  import PublicDataPrompt from "./PublicDataPrompt.svelte";
  import { downloadTarget } from "./public-data.ts";
  import type { Params } from "./schema.ts";

  let {
    status,
    output,
    location,
    detail,
    error,
    diagnostic,
    diagnostics,
    op,
    params,
    origin,
    api,
    disabled = false,
    onStarted,
    onDownloaded,
    onPendingChange,
  }: {
    status: string;
    output: string;
    location?: string;
    detail?: string;
    error?: string;
    diagnostic?: Partial<Diagnostic>;
    diagnostics?: readonly Diagnostic[];
    op: string;
    params?: Params;
    origin?: SubmissionOrigin;
    api?: JobsApi;
    disabled?: boolean;
    onStarted?: (id: string) => void;
    onDownloaded?: () => void;
    onPendingChange?: (pending: boolean) => void;
  } = $props();
  const download = $derived(downloadTarget(diagnostic));
</script>

<div class="action-summary">
  <strong role="status">{status}</strong>
  <span>{output}{location ? ` · ${location}` : ""}</span>
  {#if detail}<span>{detail}</span>{/if}
  {#if error}<span class="visually-hidden" role="alert">{error}</span>{/if}
  {#if diagnostic}
    <FailureNotice {diagnostic} {op} announce="status" inline actions={download ? downloadAction : undefined} />
  {/if}
</div>

{#snippet downloadAction()}
  {#if download}
    <PublicDataPrompt
      target={download}
      {params}
      {origin}
      {api}
      {disabled}
      {diagnostics}
      primary
      {onStarted}
      {onDownloaded}
      {onPendingChange}
    />
  {/if}
{/snippet}

<style>
  .action-summary {
    flex: 1 1 210px;
    overflow-wrap: anywhere;
  }
  strong {
    font-variant-numeric: tabular-nums;
  }
  span {
    display: block;
    color: var(--c-text-3);
    font-size: 13px;
  }
</style>
