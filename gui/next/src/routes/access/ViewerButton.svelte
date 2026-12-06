<script lang="ts">
  import { ScanLine } from "@lucide/svelte";
  import { accessText } from "./text.ts";
  import type { OpenViewer, ViewerEntry } from "./viewer.ts";

  let {
    entry,
    open,
    small = false,
    label,
  }: {
    entry: ViewerEntry;
    open: OpenViewer;
    small?: boolean;
    label?: string;
  } = $props();
  const t = accessText.viewer;
</script>

<button
  type="button"
  class="ui-button"
  data-size={small ? "small" : undefined}
  aria-label={t.viewFile(entry.name)}
  title={label ? entry.name : undefined}
  onclick={(event) => open(entry, event.currentTarget)}
>
  <ScanLine size={15} aria-hidden="true" />{label ?? t.view}
</button>
