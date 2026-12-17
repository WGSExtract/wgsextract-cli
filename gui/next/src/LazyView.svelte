<script lang="ts" generics="C">
  import type { Snippet } from "svelte";
  import type { LazyComponent } from "./route-loaders.ts";
  import StateLoading from "./components/StateLoading.svelte";
  import StateNotice from "./components/StateNotice.svelte";
  import { text } from "./strings.ts";

  let {
    loader,
    loadingLabel = "",
    fallback,
    failed,
    children,
  }: {
    loader: LazyComponent<C>;
    loadingLabel?: string;
    fallback?: Snippet;
    failed?: Snippet;
    children: Snippet<[C]>;
  } = $props();

  let attempt = $state(0);
</script>

{#if loader.current}
  {@render children(loader.current)}
{:else}
  {#key attempt}
    {#await loader.load()}
      {#if fallback}
        {@render fallback()}
      {:else}
        <StateLoading label={loadingLabel} />
      {/if}
    {:then Loaded}
      {@render children(Loaded)}
    {:catch}
      {#if failed}
        {@render failed()}
      {:else}
        <StateNotice kind="failed" title={text.failed}>
          {#snippet actions()}
            <button type="button" class="quiet" onclick={() => (attempt += 1)}>{text.retry}</button>
          {/snippet}
        </StateNotice>
      {/if}
    {/await}
  {/key}
{/if}
