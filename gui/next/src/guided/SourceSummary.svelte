<script lang="ts">
  import type { GenomeFile } from "../library.ts";
  import { buildName, fileDepth } from "../routes/library/model.ts";
  import { bytes } from "../jobs/format.ts";
  import { message } from "../locale.ts";

  let { file, label = "Made from" }: { file: GenomeFile; label?: string } = $props();
  const build = $derived(buildName(file.build));
  const mean = $derived(fileDepth(file));
  const facts = $derived(
    [
      build && file.ref ? `${build} (${file.ref})` : build || file.ref,
      mean ? message("next.coverage.sourceMean", { depth: mean }) : undefined,
      file.size_gb > 0 ? bytes(file.size_gb * 1e9) : undefined,
    ].filter(Boolean)
  );
</script>

<div class="guided-source-summary">
  <div class="guided-source-name">
    <span>{label}</span>
    <span class="tag" data-kind="plain">{file.tag}</span>
    <code><bdi>{file.name}</bdi></code>
  </div>
  {#if facts.length}
    <ul class="guided-source-facts" role="list">
      {#each facts as fact, index (index)}<li>{fact}</li>{/each}
    </ul>
  {/if}
</div>
