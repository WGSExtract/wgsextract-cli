<script lang="ts">
  import { onMount } from "svelte";
  import { readReferences, type Inventory } from "../references/api.ts";
  import { scoreChoices } from "./recipe-data.ts";

  let { build, engine, cache, scores }: {
    build?: string | null; engine?: string; cache?: string; scores?: readonly string[];
  } = $props();
  let status = $state<Inventory["status"]>();
  const buildKey = $derived(build === "GRCh38" ? "hg38" : build === "GRCh37" ? "hg19" : build);
  const assembly = $derived(buildKey === "hg38" ? "GRCh38" : buildKey === "hg19" ? "GRCh37" : build);
  const inventoryCache = $derived(status?.vepCache);
  const inventoryEngine = $derived(inventoryCache && "engine" in inventoryCache && typeof inventoryCache.engine === "string"
    ? inventoryCache.engine : undefined);
  const localCache = $derived(inventoryCache && assembly && inventoryEngine && (!engine || engine === inventoryEngine)
    ? inventoryCache.versions.filter((version) => version.endsWith(`_${assembly}`)) : undefined);
  const tracks = $derived(scores?.flatMap((key) => {
    const name = scoreChoices.find(({ value }) => value === key)?.label;
    const track = buildKey ? status?.annotations?.[key]?.[buildKey] : undefined;
    return name && track ? [{ name, state: track.installed ? "Indexed" : track.file ? "Needs index" : "Not listed locally" }] : [];
  }) ?? []);

  onMount(() => {
    const scope = new AbortController();
    void readReferences(scope.signal).then((value) => { status = value.status; }).catch(() => {});
    return () => scope.abort();
  });
</script>

{#if scores ? tracks.length : cache || (localCache && assembly)}
  <section class="reference-readiness" aria-label="Local reference data">
    {#if scores}
      <div>
        <strong>Local score data{assembly ? ` · ${assembly}` : ""}</strong>
        <ul>{#each tracks as item (item.name)}<li>{item.name}: {item.state}</li>{/each}</ul>
      </div>
    {:else}
      <div>
        <strong>{cache ? "Custom VEP cache selected" : `${inventoryEngine} cache · ${assembly}`}</strong>
        <small>{cache ? "Check inputs with your selected cache." : localCache?.length ? localCache.join(", ") : "No matching cache in the local inventory."}</small>
      </div>
    {/if}
    <a class="tool-button" href="#references">Reference data</a>
  </section>
{/if}

<style>
  .reference-readiness { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px; padding: 12px 15px; margin: 14px 0; border: 1px solid var(--c-border); border-radius: var(--v2-r); background: var(--c-surface); }
  ul { margin: 3px 0; padding-inline-start: 16px; }
  small { display: block; }
  small, li { font-size: 13px; color: var(--c-text-2); }
  a { text-decoration: none; }
</style>
