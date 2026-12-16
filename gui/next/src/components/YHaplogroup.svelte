<script lang="ts">
  import { text } from "../strings.ts";
  import { yHaplogroupDisplay, yMarkerEvidence, yQcDetails } from "../y-result.ts";

  let {
    value,
    note,
    metrics,
    mode = "disclosure",
    part = "all",
  }: {
    value: string;
    note?: string;
    metrics?: Record<string, unknown>;
    mode?: "compact" | "disclosure" | "inline";
    part?: "all" | "call" | "evidence";
  } = $props();
  const call = $derived(yHaplogroupDisplay(value));
  const evidence = $derived(yMarkerEvidence(metrics));
  const quality = $derived(mode === "compact" ? [] : yQcDetails(metrics));
</script>

{#if part !== "evidence"}
  <strong><bdi>{call.label}</bdi></strong>
  {#if note}<small>{note}</small>{/if}
  {#if call.basal}<small>{text.yBasalCall}</small>{/if}
  {#if evidence.few}<small>{text.yFewMarkers}</small>{/if}
  {#if mode !== "compact" && evidence.conflict}<small>{text.yConflictingMarkers}</small>{/if}
  {#if mode === "inline" && evidence.summary}<p>{evidence.summary}</p>{/if}
{/if}
{#if part !== "call"}
  {#if mode !== "compact" && ((mode === "disclosure" && evidence.summary) || evidence.terminalAncestral || quality.length)}
    <details>
      <summary>{text.yMarkerEvidence}</summary>
      {#if mode === "disclosure" && evidence.summary}<p>{evidence.summary}</p>{/if}
      {#if evidence.terminalAncestral}<p>{evidence.terminalAncestral}</p>{/if}
      {#if quality.length}
        <ul>
          {#each quality as check (check)}<li>{check}</li>{/each}
        </ul>
        <p>{text.yQcCaveat}</p>
      {/if}
    </details>
  {/if}
  {#if call.exclusions}
    <details>
      <summary>{text.yExcludedSubclades}</summary>
      <p><bdi>{call.exclusions.join(", ")}</bdi></p>
    </details>
  {/if}
{/if}

<style>
  small {
    display: block;
  }
  details {
    margin-block-start: 4px;
    font-size: var(--fs-sm, 13px);
  }
  summary {
    cursor: pointer;
  }
  p {
    margin-block: 4px 0;
    overflow-wrap: anywhere;
  }
  ul {
    margin-block: 4px 0;
    padding-inline-start: 1.5em;
  }
</style>
