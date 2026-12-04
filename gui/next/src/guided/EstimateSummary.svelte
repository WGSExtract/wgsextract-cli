<script lang="ts">
  import { estimatedBytes, estimatedTime, type Preflight } from "./preflight.svelte.ts";

  let { check }: { check: Preflight } = $props();
  const outcome = $derived(check.current);
  const estimate = $derived(outcome?.state === "checked" ? outcome.estimate : undefined);
</script>

<small role="status">
  Output: <strong>{estimatedBytes(estimate?.output_bytes)}</strong> ·
  Temporary space: <strong>{estimatedBytes(estimate?.temp_bytes)}</strong> ·
  Time: <strong>{estimatedTime(estimate?.wall_time_class)}</strong>
</small>
