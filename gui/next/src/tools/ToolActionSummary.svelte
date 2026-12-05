<script lang="ts">
  let {
    status,
    output,
    location,
    detail,
    error,
  }: {
    status: string;
    output: string;
    location?: string;
    detail?: string;
    error?: string;
  } = $props();
</script>

<div class="action-summary">
  <strong role="status">{status}</strong>
  <span>{output}{location ? ` · ${location}` : ""}</span>
  {#if detail}<span>{detail}</span>{/if}
  {#if error}<span class="visually-hidden" role="alert">{error}</span>{/if}
</div>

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
