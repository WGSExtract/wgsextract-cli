<script lang="ts">
  import Status from "../components/Status.svelte";
  import type { DatasetInventory, DownloadSelection } from "./api.ts";
  import ResourceAction from "./ResourceAction.svelte";
  import { resourceText } from "./resource-text.ts";
  import { referenceText as t } from "./strings.ts";

  let {
    catalog,
    busy,
    review,
    changed,
  }: {
    catalog: DatasetInventory;
    busy: boolean;
    review: (item: DownloadSelection) => void;
    changed: () => void;
  } = $props();
  let tag = $state("");
  let method = $state("auto");
  let asperaKey = $state("");
  let force = $state(false);
  const r = $derived(resourceText());
  const tags = $derived([...new Set(catalog.examples.flatMap((row) => row.tags ?? []))].sort());
  const visible = $derived(tag ? catalog.examples.filter((row) => row.tags?.includes(tag)) : catalog.examples);
  const canDownload = $derived(catalog.downloadsAvailable && !busy);
  const bulk = $derived(tag ? r.tagExamples(tag) : r.allExamples);

  function examplesDownload(kind: "example" | "example-tag" | "example-all", id: string, label: string) {
    const options = {
      method,
      force,
      ...(method === "aspera" && asperaKey.trim() ? { aspera_key: asperaKey.trim() } : {}),
    };
    const note = [kind === "example" ? "" : r.bulkNote, force ? r.replaceNote : ""].filter(Boolean).join(" ");
    review({ kind, id, label, options, note });
  }
</script>

{#if !catalog.downloadsAvailable}<p>{t.upgrade}</p>{/if}
{#if catalog.testGenome}
  {@const testGenome = catalog.testGenome}
  {@const selection = { resource: "test-genome" as const, expected: testGenome.path }}
  <section aria-labelledby="test-genome">
    <h2 id="test-genome">{r.testGenome}</h2>
    <p>{r.testGenomeIntro}</p>
    <div class="test-actions">
      <Status tone={testGenome.status === "installed" ? "ready" : "neutral"}>
        {testGenome.status === "unavailable"
          ? r.unavailable
          : testGenome.status === "incomplete"
            ? r.incomplete
            : r.state(testGenome.status)}
      </Status>
      <button
        type="button"
        class="utility-button"
        disabled={!canDownload || testGenome.status === "unavailable"}
        onclick={() => review({ kind: "resource", id: "test-genome", label: r.testGenome })}
      >
        {testGenome.status === "incomplete" ? t.resume : r.install(r.testGenome)}
      </button>
      <ResourceAction
        action="verify"
        copy={r}
        label={r.testGenome}
        checkLabel={r.check}
        {selection}
        disabled={testGenome.status === "unavailable"}
        {changed}
      />
      {#if catalog.resourceRemovalAllowed && (testGenome.status === "installed" || testGenome.status === "incomplete")}
        <ResourceAction action="remove" copy={r} label={r.testGenome} {selection} {changed} />
      {/if}
    </div>
    {#if !catalog.resourceRemovalAllowed}<p>{r.removalDisabled}</p>{/if}
  </section>
{/if}

<section aria-labelledby="public-examples">
  <h2 id="public-examples">{t.publicExamples}</h2>
  {#if catalog.collection}<p class="collection">{catalog.collection}</p>{/if}
  <div class="transfer-fields">
    <label>
      {r.tag}
      <select bind:value={tag}>
        <option value="">{r.allTags}</option>
        {#each tags as item (item)}<option>{item}</option>{/each}
      </select>
    </label>
    <label>
      {r.transfer}
      <select bind:value={method}>
        <option value="auto">{r.auto}</option>
        <option value="https">HTTPS</option>
        <option value="aspera">{r.aspera}</option>
      </select>
    </label>
    {#if method === "aspera"}
      <label>{r.asperaKey}<input bind:value={asperaKey} spellcheck="false" /></label>
    {/if}
  </div>
  <div class="test-actions">
    <label><input type="checkbox" bind:checked={force} /> {r.force}</label>
    <button
      type="button"
      class="utility-button"
      disabled={!canDownload || !visible.length}
      onclick={() => examplesDownload(tag ? "example-tag" : "example-all", tag || "all", bulk)}
    >
      {r.bulk(bulk)}
    </button>
  </div>
  <!-- svelte-ignore a11y_no_noninteractive_tabindex (Keyboard users can scroll wide reference tables.) -->
  <div class="sheet table-scroll" tabindex="0" role="region" aria-labelledby="public-examples">
    <table class="data-table" aria-labelledby="public-examples">
      <thead>
        <tr>
          <th scope="col">{t.exampleName}</th><th scope="col">{t.dataType}</th><th scope="col">{t.action}</th>
        </tr>
      </thead>
      <tbody>
        {#each visible as row (row.id)}
          <tr>
            <th scope="row">
              {row.label}<small>{row.size} · {t.exampleFiles(row.files)}</small>
              {#if row.tags?.length}<small>{row.tags.join(" · ")}</small>{/if}
            </th>
            <td>{row.type}</td>
            <td>
              <button
                class="utility-button"
                type="button"
                disabled={!canDownload}
                onclick={() => examplesDownload("example", row.id, row.label)}
              >
                {t.review(row.label)}
              </button>
            </td>
          </tr>
        {/each}
      </tbody>
    </table>
  </div>
</section>

<style>
  section {
    margin-block: var(--section-gap);
  }
  h2 {
    margin: 0 0 var(--section-heading-gap);
  }
  .test-actions,
  .transfer-fields {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
    margin-block: 8px;
  }
  .transfer-fields label {
    display: grid;
    gap: 4px;
  }
  th small {
    display: block;
    color: var(--c-text-2);
    font-weight: 400;
  }
  .collection {
    overflow-wrap: anywhere;
  }
</style>
