<script lang="ts">
  import { Info } from "@lucide/svelte";
  import TermLink from "../routes/learn/TermLink.svelte";
  import { message } from "../locale.ts";

  let { caveat }: { caveat: string } = $props();
</script>

<span class="guided-source-caveat">
  <TermLink mode="tooltip" term="depth" definition={caveat}>
    <Info size={16} aria-hidden="true" />
    <span class="visually-hidden">{message("next.coverage.meanDepth")}</span>
  </TermLink>
</span>
