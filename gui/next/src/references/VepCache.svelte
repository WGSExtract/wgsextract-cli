<script lang="ts">
  import { message } from "../locale.ts";
  import { untrack } from "svelte";
  import type { DownloadSelection, VepInventory } from "./api.ts";
  import ResourceAction from "./ResourceAction.svelte";
  import type { resourceText } from "./resource-text.ts";
  import { referenceText as t } from "./strings.ts";

  let {
    cache,
    canDownload,
    canRemove,
    busy,
    review,
    changed,
    copy: r,
  }: {
    cache: VepInventory;
    canDownload: boolean;
    canRemove: boolean;
    busy: boolean;
    review: (item: DownloadSelection) => void;
    changed: () => void;
    copy: ReturnType<typeof resourceText>;
  } = $props();
  let engine = $state(untrack(() => (cache.engine === "ensembl" ? "ensembl" : "vep-rs")));
  let species = $state("homo_sapiens");
  let version = $state("116");
  let assembly = $state("GRCh38");
  let mirror = $state("uk");
  let variations = $state(true);
  const label = $derived(`${t.vep} · ${species} · ${version} ${assembly}`);
  const options = $derived({ engine, species, assembly, vep_version: version });
  const valid = $derived(
    /^[A-Za-z0-9_]+$/.test(species) && /^\d+$/.test(version) && (engine === "vep-rs" || assembly !== "T2T-CHM13v2.0")
  );
</script>

{#if cache.versions.length}
  <ul class="versions">
    {#each cache.versions as entry (entry)}
      <li>
        <button
          type="button"
          class="utility-button"
          onclick={() => {
            const match = /^(\d+)_(.+)$/.exec(entry);
            if (match?.[1] && match[2]) {
              version = match[1];
              assembly = match[2];
            }
            engine = cache.engine === "ensembl" ? "ensembl" : "vep-rs";
            species = "homo_sapiens";
          }}
        >
          {entry}{#if cache.states?.[entry]}{` · ${r.state(cache.states[entry])}`}{/if}
        </button>
      </li>
    {/each}
  </ul>
{:else}
  <p class="vep-empty">{r.noCacheVersions}</p>
{/if}
<div class="vep-fields">
  <label>
    {r.engine}
    <select bind:value={engine}>
      <option value="vep-rs">{message("next.ui.references.vepCache.vep-rs")}</option>
      <option value="ensembl">{message("next.ui.references.vepCache.ensembl-vep")}</option>
    </select>
  </label>
  <label>{r.species}<input class="species" bind:value={species} pattern="[A-Za-z0-9_]+" /></label>
  <label>{r.release}<input bind:value={version} inputmode="numeric" pattern="[0-9]+" /></label>
  <label>
    {r.assembly}
    <select bind:value={assembly}>
      <option>{message("next.ui.references.vepCache.grch38")}</option>
      <option>{message("next.ui.references.vepCache.grch37")}</option>
      {#if engine === "vep-rs"}<option>{message("next.ui.references.vepCache.t2t-chm13v2")}</option>{/if}
    </select>
  </label>
  <label>
    {r.mirror}
    <select bind:value={mirror}>
      <option value="uk">{message("next.ui.references.vepCache.ensembl")}</option>
      <option value="ebi">{message("next.ui.references.vepCache.embl-ebi")}</option>
    </select>
  </label>
</div>
{#if engine === "vep-rs" && assembly !== "T2T-CHM13v2.0"}
  <p><label><input type="checkbox" bind:checked={variations} /> {r.variations}</label></p>
{/if}
<div class="vep-actions">
  <button
    type="button"
    class="utility-button"
    disabled={!canDownload || !valid || busy}
    onclick={() => review({ kind: "resource", id: "vep", label, options: { ...options, mirror, variations } })}
  >
    {r.install(t.vep)}
  </button>
  {#if cache.path}
    {@const selection = { resource: "vep" as const, expected: cache.path, options }}
    <ResourceAction action="verify" copy={r} label={t.vep} {selection} disabled={!valid} {changed} />
    {#if canRemove}<ResourceAction action="remove" copy={r} {label} {selection} disabled={!valid} {changed} />{/if}
  {/if}
</div>

<style>
  .vep-fields,
  .vep-actions,
  .versions {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
  }
  .vep-fields label {
    display: grid;
    gap: 4px;
  }
  .vep-fields input {
    max-width: 12ch;
  }
  .vep-fields .species {
    max-width: min(22ch, 100%);
  }
  .versions {
    list-style: none;
    padding: 0;
  }
  .vep-actions {
    margin-block-start: 8px;
  }
  .vep-empty {
    margin: 0 0 8px;
    color: var(--c-text-2);
    font-size: var(--fs-xs);
  }
</style>
