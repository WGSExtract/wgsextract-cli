<script lang="ts">
  import type { Theme } from "../settings/api.ts";
  import { text } from "../strings.ts";
  import Segmented from "./Segmented.svelte";

  let { theme, change }: { theme: Theme; change: (next: Theme) => void } = $props();
  const options = $derived([
    { value: "system", label: text.system },
    { value: "light", label: text.light },
    { value: "dark", label: text.dark },
  ] as const);
</script>

<div class="utility-field">
  <span>{text.theme}</span>
  <Segmented label={text.theme} {options} value={theme} {change} />
</div>
