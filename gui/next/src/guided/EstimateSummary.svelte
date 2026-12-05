<script lang="ts">
  import { message } from "../locale.ts";
  import { estimatedBytes, estimatedTime, type Preflight } from "./preflight.svelte.ts";

  let { check }: { check: Preflight } = $props();
  const outcome = $derived(check.current);
  const estimate = $derived(outcome?.state === "checked" ? outcome.estimate : undefined);
</script>

<small role="status">
  {message("next.ui.guided.estimateSummary.output")} <strong>{estimatedBytes(estimate?.output_bytes)}</strong>
  {message("next.ui.guided.estimateSummary.temporary-space")}
  <strong>{estimatedBytes(estimate?.temp_bytes)}</strong>
  {message("next.ui.guided.estimateSummary.time")} <strong>{estimatedTime(estimate?.wall_time_class)}</strong>
</small>
