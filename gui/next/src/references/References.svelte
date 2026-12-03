<script lang="ts">
  import { onMount, tick } from "svelte";
  import { diskSize } from "../library.ts";
  import { text } from "../strings.ts";
  import { readReferences, ReferenceRequestError, removeReference, type CatalogGenome, type Inventory, type LocalGenome } from "./api.ts";
  import { referenceText as t } from "./strings.ts";

  let { demo }: { demo: boolean } = $props();
  const controller = new AbortController();
  let inventory = $state<Inventory>();
  let loading = $state(false);
  let loadError = $state(false);
  let removalStatus = $state("");
  let removalError = $state("");
  let removing = $state(false);
  let selected = $state<CatalogGenome>();
  let confirmDialog: HTMLDialogElement;
  const byFile = $derived(new Map(inventory?.listing.genomes.map((row) => [row.file, row]) ?? []));
  const catalog = $derived([...byFile.values()]);
  const local = $derived(new Map(inventory?.status.genomes.map((row) => [row.name, row]) ?? []));
  const files = $derived([...new Set([
    ...local.keys(), ...catalog.filter((row) => row.status !== "missing" && row.status !== "unknown").map((row) => row.file),
  ])].sort((a, b) => Number(!!local.get(b)?.configured) - Number(!!local.get(a)?.configured) || a.localeCompare(b)));
  const missing = $derived(catalog.filter((row) => !local.has(row.file) && (row.status === "missing" || row.status === "unknown")));
  const annotations = $derived(Object.entries(inventory?.status.annotations ?? {}).flatMap(([resource, builds]) =>
    Object.entries(builds).map(([build, item]) => ({
      id: `${resource}-${build}`, name: t.labels[resource] ?? resource, build: t.buildLabel[build] ?? build,
      state: item.installed ? t.status.installed : item.file ? t.status.unindexed : t.status.missing,
    })),
  ));

  onMount(() => {
    if (!demo) void load();
    return () => controller.abort();
  });

  async function load() {
    if (loading) return;
    loading = true;
    loadError = false;
    try { inventory = await readReferences(controller.signal); }
    catch { if (!controller.signal.aborted) loadError = true; }
    finally { loading = false; }
  }

  function indexes(row?: LocalGenome) {
    return [
      row?.faiIndex && "FASTA (.fai)", row?.gziIndex && "BGZF (.gzi)", row?.dictionary && "Dictionary",
      row?.bwaIndex && "bwa", row?.bwaMem2Index && "bwa-mem2", row?.bwaMem3Index && "bwa-mem3",
    ].filter(Boolean).join(" · ") || t.noIndexes;
  }

  async function confirm(row: CatalogGenome) {
    removalStatus = removalError = "";
    selected = row;
    await tick();
    confirmDialog.showModal();
  }

  async function remove() {
    if (!selected?.removal_token || !inventory || removing) return;
    removing = true;
    const { code } = selected;
    confirmDialog.close();
    try {
      await removeReference(inventory.status.referenceLibrary.path, code, selected.removal_token, controller.signal);
      removalStatus = t.removed(code);
    } catch (error) {
      if (!controller.signal.aborted) {
        removalError = error instanceof ReferenceRequestError && error.status === 409 ? t.inUse : t.removeFailed;
      }
    } finally {
      if (!controller.signal.aborted) await load();
      removing = false;
    }
  }
</script>

<div class="heading">
  <div><h1>{text.references}</h1><p>{t.intro}</p></div>
  {#if !demo}<button type="button" class="ref-button" disabled={loading || removing} onclick={load}>{t.refresh}</button>{/if}
</div>
<details class="sheet ref-basics">
  <summary>{t.basics}</summary>
  <p>{t.coordinateMap}</p>
  <p>{t.builds}</p>
</details>

{#if demo}
  <p>{t.demo}</p>
{:else}
  {#if loading}<p role="status">{t.loading}</p>{/if}
  {#if loadError}<p role="alert">{t.unavailable}</p>{/if}
  {#if removing}<p role="status">{t.removing}</p>{/if}
  {#if removalStatus}<p role="status">{removalStatus}</p>{/if}
  {#if removalError}<p role="alert">{removalError}</p>{/if}
  {#if inventory}
    {#if !inventory.status.referenceGenomeLibrary.available}<p class="notice">{t.disconnected}</p>{/if}
    {#if inventory.status.referenceGenomeLibrary.available && !inventory.status.referenceLibrary.exists}
      <p class="notice">{t.annotationsDisconnected}</p>
    {/if}
    {#if inventory.status.referenceGenomeLibrary.available}
    <section aria-labelledby="installed-references">
      <h2 id="installed-references">{t.installed}</h2>
      {#if files.length}
        <div class="sheet">
          <table aria-labelledby="installed-references">
            <thead><tr><th scope="col">{t.name}</th><th scope="col">{t.build}</th><th scope="col">{t.state}</th>
              <th scope="col">{t.indexes}</th><th scope="col" class="num">{t.onDisk}</th><th scope="col">{t.action}</th></tr></thead>
            <tbody>
              {#each files as file (file)}
                {@const row = byFile.get(file)}
                {@const installed = local.get(file)}
                {@const indexed = installed?.faiIndex && (!/\.(?:gz|bgz)$/i.test(file) || installed.gziIndex)}
                {@const state = installed ? (indexed ? "installed" : "unindexed") : row?.status ?? "unindexed"}
                {@const size = installed?.sizeBytes ?? row?.size_bytes}
                <tr>
                  <th scope="row">{row?.code ?? file}</th>
                  <td>{row?.build || t.custom}</td>
                  <td><span class="status"><span class="pip" data-status={state === "installed" ? "ready" : "needs_fix"}></span>{t.status[state]}</span>
                    {#if installed?.configured}<small>{t.configured}</small>{/if}</td>
                  <td>{indexes(installed)}{#if installed?.indexing}<small>{t.indexing}</small>{/if}</td>
                  <td class="num">{size ? diskSize(size / 1e9) : "—"}</td>
                  <td>
                    {#if inventory.removalAllowed && row?.removal_token && !installed?.configured && !installed?.indexing}
                      <button type="button" class="ref-button" disabled={loading || removing || loadError} onclick={() => confirm(row)}>{t.remove(row.code)}</button>
                    {/if}
                  </td>
                </tr>
              {/each}
            </tbody>
          </table>
        </div>
      {:else}
        <p>{t.empty}</p>
      {/if}
      {#if !inventory.removalAllowed && inventory.status.referenceLibrary.exists}<p class="note">{t.removalDisabled}</p>{/if}
    </section>
    {/if}
    {#if missing.length}
      <section aria-labelledby="reference-catalog">
        <h2 id="reference-catalog">{t.catalog}</h2>
        <div class="sheet">
          <table aria-labelledby="reference-catalog">
            <thead><tr><th scope="col">{t.name}</th><th scope="col">{t.build}</th><th scope="col">{t.state}</th></tr></thead>
            <tbody>
              {#each missing as row (row.file)}
                <tr><th scope="row">{row.code}{#if row.description}<small>{row.description}</small>{/if}</th><td>{row.build ?? ""}</td><td>{t.status[row.status]}</td></tr>
              {/each}
            </tbody>
          </table>
        </div>
        {#if inventory.status.referenceGenomeLibrary.available}<p class="note">{t.download} <a href="/classic/">{t.classic}</a></p>{/if}
      </section>
    {/if}
    {#if inventory.status.referenceLibrary.exists}<section aria-labelledby="reference-annotations">
      <h2 id="reference-annotations">{t.annotations}</h2>
      <div class="sheet">
        <table aria-labelledby="reference-annotations">
          <thead><tr><th scope="col">{t.name}</th><th scope="col">{t.build}</th><th scope="col">{t.state}</th></tr></thead>
          <tbody>
            {#each annotations as row (row.id)}
              <tr><th scope="row">{row.name}</th><td>{row.build}</td><td>{row.state}</td></tr>
            {/each}
            <tr><th scope="row">{t.vep}</th><td>{inventory.status.vepCache.versions.join(" · ") || "—"}</td>
              <td>{inventory.status.vepCache.versions.length ? t.status.installed : t.status.missing}</td></tr>
          </tbody>
        </table>
      </div>
      <p class="note">{t.annotationNote} {t.annotationManage}</p>
    </section>{/if}
  {/if}
{/if}

<dialog bind:this={confirmDialog} aria-labelledby="remove-reference-title">
  {#if selected}
    <h2 id="remove-reference-title">{t.confirm(selected.code)}</h2>
    <p>{t.impact}</p>
    <div class="dialog-actions">
      <button type="button" class="ref-button" onclick={() => confirmDialog.close()}>{t.keep}</button>
      <button type="button" class="ref-button danger" disabled={removing} onclick={remove}>{t.remove(selected.code)}</button>
    </div>
  {/if}
</dialog>

<style>
  section { margin-block: 24px; }
  h2 { font-size: 15px; margin: 0 0 8px; }
  th, td { vertical-align: top; }
  th small, td small { display: block; color: var(--c-text-2); margin-top: 2px; font-weight: 400; }
  .ref-basics { padding: 10px 12px; }
  summary { cursor: pointer; font-weight: 600; }
  .note { margin-block: 8px; }
  .note a { color: var(--c-primary); }
  .ref-button { min-height: 32px; border: 1px solid var(--c-border-strong); border-radius: var(--v2-r); padding: 4px 10px;
    background: var(--c-surface); color: var(--c-text); cursor: pointer; }
  .ref-button:hover:not(:disabled) { background: var(--c-surface-2); }
  .ref-button:disabled { color: var(--c-text-3); }
  .ref-button.danger { color: var(--c-danger); }
  dialog { max-width: min(460px, calc(100vw - 32px)); padding: 18px; border: 1px solid var(--c-border-strong);
    border-radius: var(--v2-r-lg); background: var(--c-surface); color: var(--c-text); }
  dialog::backdrop { background: rgb(0 0 0 / 55%); }
  .dialog-actions { display: flex; justify-content: flex-end; gap: 8px; }
  @media (max-width: 720px) { .heading { flex-wrap: wrap; } }
</style>
