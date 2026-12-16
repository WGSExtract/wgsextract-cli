<script lang="ts">
  import { resultFor, useSavedResults } from "../guided/saved-results.svelte.ts";
  import { resultHeadline } from "../jobs/result-headline.ts";
  import { message } from "../locale.ts";
  import { readerHref } from "./result-readers.ts";
  import { historicYResultNotice } from "../sample-sex.ts";
  import type { GenomeFile } from "../library.ts";

  let { source, op, refresh, file }: { source?: string; op: string; refresh: string; file?: GenomeFile } = $props();
  const supported = $derived(["lineage/y", "lineage/mt", "ancestry/admixture"].includes(op));
  const saved = useSavedResults(
    () => (source ? [source] : []),
    () => `${refresh}|${file?.generation ?? ""}:${file?.status ?? ""}:${file?.size_gb ?? ""}`,
    () => supported
  );
  const previous = $derived(source && supported ? resultFor(saved.forSource(source), op) : undefined);
  const headline = $derived(previous && resultHeadline(previous));
  const notice = $derived(previous && historicYResultNotice(previous, undefined, file));
  const href = $derived(previous && readerHref(op, previous.id));
</script>

{#if href}
  <div class="notice">
    <div>
      <strong>{message("next.recipe.previousResult")}</strong>
      {#if headline}<span>{headline}</span>{/if}
      {#if notice}<small>{notice}</small>{/if}
    </div>
    <a class="ui-button" data-size="small" {href}>{message("next.coverage.openResult")}</a>
  </div>
{/if}
