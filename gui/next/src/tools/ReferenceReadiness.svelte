<script lang="ts">
  import { message } from "../locale.ts";
  import { onMount } from "svelte";
  import { readReferences, type Inventory } from "../references/api.ts";
  import { scoreChoices } from "./recipe-shared.ts";

  let {
    build,
    engine,
    cache,
    scores,
  }: {
    build?: string | null;
    engine?: string;
    cache?: string;
    scores?: readonly string[];
  } = $props();
  let status = $state<Inventory["status"]>();
  const buildKey = $derived(build === "GRCh38" ? "hg38" : build === "GRCh37" ? "hg19" : build);
  const assembly = $derived(
    buildKey === "hg38" ? "GRCh38" : buildKey === "hg19" ? "GRCh37" : buildKey === "t2t" ? "T2T-CHM13v2.0" : build
  );
  const inventoryCache = $derived(status?.vepCache);
  const inventoryEngine = $derived(
    inventoryCache && "engine" in inventoryCache && typeof inventoryCache.engine === "string"
      ? inventoryCache.engine
      : undefined
  );
  const localCache = $derived(
    inventoryCache && assembly && inventoryEngine && (!engine || engine === inventoryEngine)
      ? inventoryCache.versions.filter((version) => version.endsWith(`_${assembly}`))
      : undefined
  );
  const tracks = $derived(
    scores?.flatMap((key) => {
      const name = scoreChoices.find(({ value }) => value === key)?.label;
      const track = buildKey ? status?.annotations?.[key]?.[buildKey] : undefined;
      return name && track
        ? [
            {
              name: message(name),
              state: track.installed
                ? message("next.tools.track.indexed")
                : track.file
                  ? message("next.tools.track.needsIndex")
                  : message("next.tools.track.notListed"),
            },
          ]
        : [];
    }) ?? []
  );

  onMount(() => {
    const scope = new AbortController();
    void readReferences(scope.signal)
      .then((value) => {
        status = value.status;
      })
      .catch(() => {});
    return () => scope.abort();
  });
</script>

{#if scores ? tracks.length : cache || (localCache && assembly)}
  <section
    class="sheet sheet-row reference-readiness"
    aria-label={message("next.ui.tools.referenceReadiness.local-reference-data")}
  >
    {#if scores}
      <div class="sheet-row-main">
        <strong>
          {message("next.ui.tools.referenceReadiness.local-score-data")}{assembly ? ` · ${assembly}` : ""}
        </strong>
        <ul>
          {#each tracks as item (item.name)}<li>{item.name}: {item.state}</li>{/each}
        </ul>
      </div>
    {:else}
      <div class="sheet-row-main">
        <strong>
          {cache
            ? message("next.ui.tools.referenceReadiness.custom-vep-cache-selected")
            : message("next.ui.tools.referenceReadiness.inventoryengine-cache-assembly", {
                inventoryEngine: inventoryEngine ?? "—",
                assembly: assembly ?? "—",
              })}
        </strong>
        <small>
          {cache
            ? message("next.ui.tools.referenceReadiness.check-inputs-with-your-selected-cache")
            : localCache?.length
              ? localCache.join(", ")
              : message("next.ui.tools.referenceReadiness.no-matching-cache-in-the-local")}
        </small>
      </div>
    {/if}
    <a class="ui-button" data-size="small" href="/next/references/data">
      {message("next.ui.tools.referenceReadiness.reference-data")}
    </a>
  </section>
{/if}

<style>
  .reference-readiness {
    flex-wrap: wrap;
    margin-block: var(--sp-4);
  }
  ul {
    margin: 3px 0;
    padding-inline-start: 16px;
  }
  small {
    display: block;
  }
  small,
  li {
    font-size: 13px;
    color: var(--c-text-2);
  }
</style>
