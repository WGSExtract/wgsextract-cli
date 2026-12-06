<script lang="ts">
  import { message } from "../locale.ts";
  import Status from "../components/Status.svelte";
  import type { DownloadSelection, Inventory, ResourceID } from "./api.ts";
  import ResourceAction from "./ResourceAction.svelte";
  import { resourceText } from "./resource-text.ts";
  import { referenceText as t } from "./strings.ts";
  import VepCache from "./VepCache.svelte";

  let {
    inventory,
    busy,
    review,
    changed,
  }: {
    inventory: Inventory;
    busy: boolean;
    review: (item: DownloadSelection) => void;
    changed: () => void;
  } = $props();

  const library = $derived(inventory.status.referenceLibrary.path);
  const r = $derived(resourceText());
  const canRemove = $derived(inventory.resourceRemovalAllowed === true);
  const canDownload = $derived(inventory.downloadsAvailable === true);
  const resources = $derived<{ id: ResourceID; label: string; source: string; scope?: "build" | "shared" }[]>([
    { id: "gene-map", label: r.geneMap, source: "UCSC RefGene" },
    { id: "dbsnp", label: r.dbsnp, source: "NCBI", scope: "build" },
    { id: "cytobands", label: r.cytobands, source: "UCSC", scope: "build" },
    { id: "microarray-targets", label: r.microarray, source: "WGS Extract · UCSC liftOver" },
    { id: "aadr", label: r.aadr, source: "Harvard Dataverse · CC0", scope: "shared" },
    { id: "ybrowse", label: r.ybrowse, source: "YBrowse.org · GRCh38" },
  ]);
  const state = (id: ResourceID, build: string) => inventory.status.managedResources?.[build]?.[id] ?? "missing";
</script>

<details class="utility-disclosure">
  <summary id="managed-references">{r.managed}</summary>
  <div role="region" aria-labelledby="managed-references">
    {#if !canRemove}<p>{r.removalDisabled}</p>{/if}
    {#if inventory.status.bootstrap?.availableVersion}
      {@const { installedVersion, availableVersion, updateAvailable } = inventory.status.bootstrap}
      <p>
        <strong>{r.bootstrap}</strong> ·
        {updateAvailable && installedVersion
          ? r.bootstrapUpdate(installedVersion, availableVersion)
          : installedVersion
            ? r.bootstrapVersion(installedVersion)
            : r.missing}
      </p>
    {/if}
    <ul class="sheet sheet-rows">
      {#each resources as row (row.id)}
        {@const builds = row.scope === "shared" ? ["shared"] : ["hg38", "hg19"]}
        {@const present = builds.some((build) => state(row.id, build) !== "missing")}
        <li class="resource-row">
          <div class="resource-header">
            <div class="resource-identity"><strong>{row.label}</strong><small>{row.source}</small></div>
            {#if row.scope !== "build"}
              <div class="resource-actions">
                {@render install(row.id, row.label)}
                {#if canRemove && present}
                  <ResourceAction
                    action="remove"
                    copy={r}
                    label={row.label}
                    buttonLabel={message("next.references.removeAction")}
                    selection={{ resource: row.id, expected: library }}
                    {changed}
                  />
                {/if}
              </div>
            {/if}
          </div>
          {#if row.id === "ybrowse"}<small>{r.ybrowseScope}</small>
          {:else if !row.scope}<small>{r.sameScope}</small>{/if}
          {#each builds as build (build)}
            {@const status = state(row.id, build)}
            {@const buildName = build === "shared" ? r.shared : t.buildLabel[build]}
            {@const label = build === "shared" ? row.label : `${row.label} · ${buildName}`}
            <div class="resource-build">
              <span>{buildName}</span>
              <Status tone={status === "installed" ? "ready" : status === "unindexed" ? "needs_fix" : "neutral"}>
                {r.state(status)}
              </Status>
              <div class="resource-actions">
                {#if row.scope === "build"}
                  {@render install(row.id, label, build)}
                  {#if canRemove && status !== "missing"}
                    <ResourceAction
                      action="remove"
                      copy={r}
                      {label}
                      buttonLabel={message("next.references.removeAction")}
                      selection={{ resource: row.id, expected: library, options: { build } }}
                      {changed}
                    />
                  {/if}
                {/if}
                {#if status !== "missing"}
                  <ResourceAction
                    action="verify"
                    copy={r}
                    {label}
                    buttonLabel={message("next.references.verifyAction")}
                    selection={{
                      resource: row.id,
                      expected: library,
                      options: build === "shared" ? undefined : { build },
                    }}
                    {changed}
                  />
                {/if}
              </div>
            </div>
          {/each}
        </li>
      {/each}
    </ul>
    <VepCache cache={inventory.status.vepCache} copy={r} {canDownload} {canRemove} {busy} {review} {changed} />
  </div>
</details>

{#snippet install(id: ResourceID, label: string, build?: string)}
  <button
    type="button"
    class="utility-button"
    disabled={!canDownload || busy}
    aria-label={r.install(label)}
    onclick={() => review({ kind: "resource", id, label, options: build ? { build } : undefined })}
  >
    {message("next.references.installAction")}
  </button>
{/snippet}

<style>
  ul {
    list-style: none;
    padding: 0;
  }
  .resource-row {
    padding: var(--sp-3) var(--sp-4);
  }
  .resource-row + .resource-row {
    border-top: 1px solid var(--c-border);
  }
  .resource-header,
  .resource-build,
  .resource-actions {
    display: flex;
    flex-wrap: wrap;
    gap: var(--sp-1) var(--sp-2);
    align-items: center;
  }
  .resource-header {
    justify-content: space-between;
    margin-block-end: var(--sp-1);
  }
  .resource-identity {
    display: grid;
  }
  .resource-build {
    margin-block-start: var(--sp-2);
  }
  .resource-build > span {
    min-width: 7ch;
  }
  .resource-actions {
    margin-inline-start: auto;
  }
  small {
    color: var(--c-text-2);
  }
</style>
