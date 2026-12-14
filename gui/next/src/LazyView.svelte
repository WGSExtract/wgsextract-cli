<script lang="ts" generics="C">
  import type { Snippet } from "svelte";
  import type { LazyComponent } from "./route-loaders.ts";
  import StateLoading from "./components/StateLoading.svelte";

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
</script>

{#if loader.current}
  {@render children(loader.current)}
{:else}
  {#await loader.load()}
    {#if fallback}
      {@render fallback()}
    {:else}
      <StateLoading label={loadingLabel} />
    {/if}
  {:then Loaded}
    {@render children(Loaded)}
  {:catch error}
    {#if failed}
      {@render failed()}
    {:else}
      {(() => {
        throw error;
      })()}
    {/if}
  {/await}
{/if}
