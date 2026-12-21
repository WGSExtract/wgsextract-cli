<script lang="ts">
  import { message } from "../locale.ts";
  import { onMount } from "svelte";
  import { readReferences, type Inventory } from "../references/api.ts";
  import { referenceText } from "../references/strings.ts";
  import { buildName, referenceHref } from "../routes/library/model.ts";
  import { scoreChoices } from "./recipe-shared.ts";

  let {
    build,
    engine,
    cache,
    scores,
    genome,
    sourceBuild,
    actionHref = $bindable<string | undefined>(),
  }: {
    build?: string | null;
    engine?: string;
    cache?: string;
    scores?: readonly string[];
    genome?: string;
    sourceBuild?: string | null;
    actionHref?: string;
  } = $props();
  let status = $state<Inventory["status"]>();
  let listing = $state<Inventory["listing"]>();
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
  const catalogGenome = $derived(genome ? listing?.genomes.find((item) => item.code === genome) : undefined);
  const localGenome = $derived(
    catalogGenome ? status?.genomes.find((item) => item.name === catalogGenome.file) : undefined
  );
  const genomeState = $derived.by(() => {
    if (!genome || !listing) return undefined;
    if (localGenome) {
      const indexed =
        localGenome.faiIndex &&
        Boolean(localGenome.dictionary) &&
        (!/\.(?:gz|bgz|bgzf)$/i.test(localGenome.name) || Boolean(localGenome.gziIndex));
      return indexed ? ("installed" as const) : ("unindexed" as const);
    }
    return catalogGenome?.status ?? ("missing" as const);
  });
  const alreadyT2t = $derived(genome === "T2Tv20" && buildName(sourceBuild) === "T2T CHM13");
  const genomeTitle = $derived(
    genome === "T2Tv20" ? referenceText.referenceNames.T2Tv20 : (catalogGenome?.description ?? genome ?? "")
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

  const visible = $derived(
    Boolean(
      genome ? genomeState !== undefined || alreadyT2t : scores ? tracks.length : cache || (localCache && assembly)
    )
  );
  $effect(() => {
    actionHref = visible ? (genome ? referenceHref(genome) : "/next/references/data") : undefined;
  });

  onMount(() => {
    const scope = new AbortController();
    void readReferences(scope.signal)
      .then((value) => {
        status = value.status;
        listing = value.listing;
      })
      .catch(() => {});
    return () => scope.abort();
  });
</script>

{#if visible}
  <section
    class="sheet sheet-row reference-readiness"
    aria-label={message("next.ui.tools.referenceReadiness.local-reference-data")}
  >
    {#if genome}
      <div class="sheet-row-main">
        <strong>{genomeTitle}</strong>
        <small>
          {#if alreadyT2t}
            {message("next.referenceReadiness.genomeAlreadyT2t")}
          {:else if genomeState === "installed"}
            {message("next.referenceReadiness.genomeInstalled")}
          {:else if genomeState === "unindexed"}
            {message("next.referenceReadiness.genomeUnindexed")}
          {:else}
            {message("next.referenceReadiness.genomeMissing")}
          {/if}
        </small>
      </div>
      <a
        class="ui-button"
        data-kind={!alreadyT2t && genomeState !== "installed" && genomeState !== "unindexed" ? "primary" : undefined}
        data-size="small"
        href={referenceHref(genome)}
      >
        {!alreadyT2t && genomeState !== "installed" && genomeState !== "unindexed"
          ? message("next.referenceReadiness.downloadGenome")
          : message("next.ui.tools.referenceReadiness.reference-data")}
      </a>
    {:else if scores}
      <div class="sheet-row-main">
        <strong>
          {message("next.ui.tools.referenceReadiness.local-score-data")}{assembly ? ` · ${assembly}` : ""}
        </strong>
        <ul>
          {#each tracks as item (item.name)}<li>{item.name}: {item.state}</li>{/each}
        </ul>
      </div>
      <a class="ui-button" data-size="small" href="/next/references/data">
        {message("next.ui.tools.referenceReadiness.reference-data")}
      </a>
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
      <a class="ui-button" data-size="small" href="/next/references/data">
        {message("next.ui.tools.referenceReadiness.reference-data")}
      </a>
    {/if}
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
