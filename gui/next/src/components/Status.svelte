<script lang="ts">
  import type { Snippet } from "svelte";

  let {
    tone = "neutral",
    children,
  }: {
    tone?: "ready" | "being_made" | "needs_fix" | "failed" | "neutral";
    children: Snippet;
  } = $props();
</script>

<span class="status">
  <span class="pip" data-status={tone} aria-hidden="true"></span>
  <span>{@render children()}</span>
</span>
