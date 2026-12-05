<script lang="ts">
  import { ScanLine } from "@lucide/svelte";
  import { accessText } from "./text.ts";
  import type { OpenViewer, ViewerEntry } from "./viewer.ts";

  let { entry, open }: { entry: ViewerEntry; open: OpenViewer } = $props();
  const t = accessText.viewer;
</script>

<button
  type="button"
  class="quiet"
  aria-label={t.viewFile(entry.name)}
  onclick={(event) => open(entry, event.currentTarget)}
>
  <ScanLine size={15} aria-hidden="true" />{t.view}
</button>

<style>
  .quiet {
    gap: 5px;
  }
</style>
