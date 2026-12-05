<script lang="ts">
  import type { GenomeFile } from "../library.ts";
  import { buildName } from "../routes/library/model.ts";
  import { bytes } from "../jobs/format.ts";

  let { file, label = "Made from" }: { file: GenomeFile; label?: string } = $props();
  const build = $derived(buildName(file.build));
  const facts = $derived(
    [
      build && file.ref ? `${build} (${file.ref})` : build || file.ref,
      file.depth != null ? `${file.depth_estimated ? "About " : ""}${file.depth}× mean depth` : undefined,
      file.size_gb > 0 ? bytes(file.size_gb * 1e9) : undefined,
    ].filter(Boolean)
  );
</script>

<div class="guided-source-summary">
  <span>{label}</span>
  <span class="tag" data-kind="plain">{file.tag}</span>
  <code><bdi>{file.name}</bdi></code>
  {#if facts.length}<span>· {facts.join(" · ")}</span>{/if}
</div>
