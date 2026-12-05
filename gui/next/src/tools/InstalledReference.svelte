<script lang="ts">
  import { installedReferences } from "./installed-references.ts";
  import { message } from "../locale.ts";
  import type { Draft } from "./schema.ts";

  let { value, disabled, choose }: { value?: Draft; disabled: boolean; choose: (value: string) => void } = $props();
  let options = $state<Awaited<ReturnType<typeof installedReferences>>>([]);
  $effect(() => {
    const request = new AbortController();
    void installedReferences(request.signal)
      .then((references) => {
        if (!request.signal.aborted) options = references;
      })
      .catch(() => {});
    return () => request.abort();
  });
</script>

{#if options.length}
  <select
    class="tool-input"
    aria-label={message("next.recipe.installedReference")}
    {disabled}
    value={options.some(({ path }) => path === value) ? value : ""}
    onchange={(event) => {
      if (event.currentTarget.value) choose(event.currentTarget.value);
    }}
  >
    <option value="">{message("next.recipe.installedReference")}</option>
    {#each options as option (option.path)}<option value={option.path}>{option.label}</option>{/each}
  </select>
{/if}
