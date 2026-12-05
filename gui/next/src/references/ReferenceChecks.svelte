<script lang="ts">
  import type { Snippet } from "svelte";
  import Status from "../components/Status.svelte";
  import { message } from "../locale.ts";
  import type { CatalogGenome, Inventory, LocalGenome, ReferenceAligner, ReferenceCheck } from "./api.ts";
  import { namedReference, referenceBuild, referenceIndexes } from "./model.ts";
  import { referenceSize, referenceText as t } from "./strings.ts";

  let {
    inventory,
    catalog,
    local,
    neededFiles,
    checkDisabled,
    removeDisabled,
    check,
    confirm,
    identity,
    resume,
  }: {
    inventory: Inventory;
    catalog: ReadonlyMap<string, CatalogGenome>;
    local: ReadonlyMap<string, LocalGenome>;
    neededFiles: ReadonlySet<string>;
    checkDisabled: boolean;
    removeDisabled: boolean;
    check: (file: string, action: ReferenceCheck, aligner?: ReferenceAligner) => void;
    confirm: (row: CatalogGenome) => void;
    identity: Snippet<[CatalogGenome]>;
    resume: Snippet<[CatalogGenome, boolean]>;
  } = $props();

  let aligners = $state<Record<string, ReferenceAligner>>({});
  const files = $derived(
    [
      ...new Set([
        ...local.keys(),
        ...[...catalog.values()]
          .filter((row) => row.status !== "missing" && row.status !== "unknown")
          .map((row) => row.file),
      ]),
    ].sort((a, b) => Number(!!local.get(b)?.configured) - Number(!!local.get(a)?.configured) || a.localeCompare(b))
  );
  const genomesOnDisk = $derived(
    inventory.status.referenceGenomeLibrary.exists ?? inventory.folders?.state === "ready"
  );
  const installedBytes = $derived(
    inventory.status.genomes.every(({ sizeBytes }) => sizeBytes != null)
      ? inventory.status.genomes.reduce((sum, { sizeBytes }) => sum + (sizeBytes ?? 0), 0)
      : undefined
  );
</script>

<details class="utility-disclosure installed-checks">
  <summary>
    <span>{t.checks}</span>
    {#if genomesOnDisk}
      <span class="storage">
        {installedBytes == null ? t.installedUnknownSize : t.installedSize(referenceSize(installedBytes))}
      </span>
    {/if}
  </summary>
  {#if files.length}
    <!-- svelte-ignore a11y_no_noninteractive_tabindex (Keyboard users can scroll wide reference tables.) -->
    <div class="sheet table-scroll" tabindex="0" role="region" aria-label={t.installed}>
      <table class="data-table" aria-label={t.installed}>
        <thead>
          <tr>
            <th scope="col">{t.name}</th><th scope="col">{t.build} · {t.state}</th>
            <th scope="col">{t.indexes}</th><th scope="col" class="num">{t.onDisk}</th>
            <th class="check-actions" scope="col">{t.action}</th>
          </tr>
        </thead>
        <tbody>
          {#each files as file (file)}
            {@const row = catalog.get(file)}
            {@const installed = local.get(file)}
            {@const indexed = installed?.faiIndex && (!/\.(?:gz|bgz)$/i.test(file) || installed.gziIndex)}
            {@const state = installed ? (indexed ? "installed" : "unindexed") : (row?.status ?? "unindexed")}
            {@const size = installed?.sizeBytes ?? row?.size_bytes}
            {@const name = namedReference(row) || file}
            <tr>
              <th scope="row" aria-label={name}>
                {name}
                {#if row}{@render identity(row)}{/if}
              </th>
              <td>
                <div>{referenceBuild(row) || t.custom}</div>
                <Status tone={state === "installed" ? "ready" : "needs_fix"}>{t.status[state]}</Status>
                {#if installed?.configured}<small>{t.configured}</small>{/if}
              </td>
              <td>
                {referenceIndexes(installed)}{#if installed?.indexing}<small>{t.indexing}</small>{/if}
              </td>
              <td class="num">{size ? referenceSize(size) : "—"}</td>
              <td>
                <div class="check-controls">
                  {#if installed && !installed.indexing}
                    <div class="check-group">
                      <button
                        class="utility-button"
                        type="button"
                        disabled={checkDisabled}
                        aria-label={t.verify(name)}
                        onclick={() => check(file, "verify")}
                      >
                        {message("next.references.verifyAction")}
                      </button>
                      <button
                        class="utility-button"
                        type="button"
                        disabled={checkDisabled}
                        aria-label={t.countNs(name)}
                        onclick={() => check(file, "count-ns")}
                      >
                        {message("next.references.countNsAction")}
                      </button>
                    </div>
                    <div class="check-group">
                      <select aria-label={t.aligner(name)} bind:value={aligners[file]}>
                        <option value="bwa">{message("next.ui.references.references.bwa")}</option>
                        <option value="bwa-mem2">{message("next.ui.references.references.bwa-mem2")}</option>
                      </select>
                      <button
                        class="utility-button"
                        type="button"
                        disabled={checkDisabled}
                        aria-label={t.index(name)}
                        onclick={() => check(file, "index", aligners[file] ?? "bwa")}
                      >
                        {message("next.references.indexAction")}
                      </button>
                    </div>
                  {/if}
                  {#if row?.status === "incomplete" && !installed && !neededFiles.has(file)}
                    <div class="check-group">{@render resume(row, true)}</div>
                  {/if}
                  {#if inventory.removalAllowed && row?.removal_token && !installed?.configured && !installed?.indexing}
                    <div class="check-group">
                      <button
                        type="button"
                        class="utility-button"
                        disabled={removeDisabled}
                        onclick={() => confirm(row)}
                      >
                        {t.remove(name)}
                      </button>
                    </div>
                  {/if}
                </div>
              </td>
            </tr>
          {/each}
        </tbody>
      </table>
    </div>
  {:else}
    <p>{t.empty}</p>
  {/if}
  {#if inventory.status.referenceLibrary.exists}<p class="utility-caption removal-note">
      {inventory.removalAllowed ? t.removalEnabled : t.removalDisabled}
    </p>{/if}
</details>

<style>
  .installed-checks {
    margin-block-start: calc(var(--section-gap) * -0.5);
  }
  .installed-checks[open] > summary,
  .removal-note {
    margin-block: var(--sp-2);
  }
  .storage {
    margin-inline-start: var(--sp-2);
    color: var(--c-text-2);
    font-size: var(--fs-sm);
    font-weight: 400;
  }
  :is(th, td) {
    vertical-align: top;
  }
  th[scope="row"] {
    min-inline-size: 15ch;
    overflow-wrap: anywhere;
  }
  td small {
    display: block;
    color: var(--c-text-2);
  }
  .check-actions {
    inline-size: 36%;
  }
  .check-controls,
  .check-group {
    display: flex;
    gap: var(--sp-1);
  }
  .check-controls {
    flex-direction: column;
  }
  .check-group {
    flex-wrap: wrap;
  }
</style>
