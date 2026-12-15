<script lang="ts">
  import type { Snippet } from "svelte";
  import type { JobsApi } from "../jobs/api.ts";
  import FailureNotice from "../jobs/FailureNotice.svelte";
  import type { SubmissionOrigin } from "../jobs/origin.ts";
  import type { Diagnostic } from "./api.ts";
  import InlineRepairAction from "./InlineRepairAction.svelte";
  import { canInlineRepair } from "./inline-repair.ts";
  import PublicDataPrompt from "./PublicDataPrompt.svelte";
  import { downloadTarget } from "./public-data.ts";
  import type { Params } from "./schema.ts";

  let {
    status,
    details,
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
    details?: Snippet;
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
  const inlineRepair = $derived(
    diagnostic?.repair && canInlineRepair(diagnostic.repair, op) ? diagnostic.repair : undefined
  );
</script>

<div class="action-summary">
  <strong role="status">{status}</strong>
  {@render details?.()}
  {#if error}<span class="visually-hidden" role="alert">{error}</span>{/if}
  {#if diagnostic}
    <FailureNotice
      {diagnostic}
      {op}
      announce="status"
      inline
      actions={download || inlineRepair ? summaryActions : undefined}
      onFolderAllowed={onDownloaded}
    />
  {/if}
</div>

{#snippet summaryActions()}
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
  {#if inlineRepair}
    <InlineRepairAction
      repair={inlineRepair}
      code={diagnostic?.code}
      {api}
      {origin}
      {disabled}
      primary={!download}
      {onPendingChange}
      onRepaired={onDownloaded}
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
</style>
