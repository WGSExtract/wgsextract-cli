<script lang="ts">
  import { activeLocale, message } from "../locale.ts";
  import Status from "../components/Status.svelte";
  import UseTypeNotice from "../components/UseTypeNotice.svelte";
  import { desktopLocation } from "../desktop-location.ts";
  import { disallowedUse } from "../use-type.ts";
  import { canRemoveReferenceResource, type DatasetInventory, type DownloadSelection } from "./api.ts";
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
  const { useType } = desktopLocation();
  let tag = $state("");
  let method = $state("auto");
  let asperaKey = $state("");
  let force = $state(false);
  const r = $derived(resourceText());
  const tags = $derived([...new Set(catalog.examples.flatMap((row) => row.tags ?? []))].sort());
  const visible = $derived(tag ? catalog.examples.filter((row) => row.tags?.includes(tag)) : catalog.examples);
  const canDownload = $derived(catalog.downloadsAvailable && !busy);
  const canRemove = $derived(canRemoveReferenceResource(catalog));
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
    <div class="sheet sheet-pad test-genome">
      <p>{r.testGenomeIntro}</p>
      <div class="utility-actions">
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
        {#if canRemove && (testGenome.status === "installed" || testGenome.status === "incomplete")}
          <ResourceAction action="remove" copy={r} label={r.testGenome} {selection} {changed} />
        {/if}
      </div>
      {#if !canRemove}<p class="removal-note">{r.removalDisabled}</p>{/if}
    </div>
  </section>
{/if}

<section aria-labelledby="public-examples">
  <h2 id="public-examples">{t.publicExamples}</h2>
  {#if catalog.collection}<p class="utility-caption collection">{catalog.collection}</p>{/if}
  <div class="example-controls">
    <div class="utility-actions transfer-fields">
      <label>
        {r.tag}
        <select class="tool-input" bind:value={tag}>
          <option value="">{r.allTags}</option>
          {#each tags as item (item)}<option>{item}</option>{/each}
        </select>
      </label>
      <label>
        {r.transfer}
        <select class="tool-input" bind:value={method}>
          <option value="auto">{r.auto}</option>
          <option value="https">HTTPS</option>
          <option value="aspera">{r.aspera}</option>
        </select>
      </label>
      {#if method === "aspera"}
        <label>
          {r.asperaKey}<input class="tool-input" bind:value={asperaKey} spellcheck="false" />
        </label>
      {/if}
    </div>
    <div class="utility-spread">
      <label class="replace"><input type="checkbox" bind:checked={force} />{r.force}</label>
      <button
        type="button"
        class="utility-button"
        disabled={!canDownload || !visible.length}
        onclick={() => examplesDownload(tag ? "example-tag" : "example-all", tag || "all", bulk)}
      >
        {r.bulk(bulk)}
      </button>
    </div>
  </div>
  {#if visible.length}
    <div class="sheet">
      <!-- svelte-ignore a11y_no_noninteractive_tabindex (Keyboard users can scroll wide reference tables.) -->
      <div class="table-scroll example-table" tabindex="0" role="region" aria-labelledby="public-examples">
        <table class="data-table" aria-labelledby="public-examples">
          <thead>
            <tr>
              <th scope="col">{t.exampleName}</th><th scope="col">{t.dataType}</th><th
                class="example-action"
                scope="col"
              >
                {t.action}
              </th>
            </tr>
          </thead>
          <tbody>
            {#each visible as row (row.id)}
              {@const restriction = disallowedUse(row.id, useType(), activeLocale())}
              <tr>
                <th scope="row">
                  {row.label}
                  <small>
                    {[row.size, t.exampleFiles(row.files), ...(row.tags ?? [])].filter(Boolean).join(" · ")}
                  </small>
                  {#if restriction}<UseTypeNotice restrictions={[restriction]} compact />{/if}
                </th>
                <td>{row.type}</td>
                <td class="example-action">
                  <button
                    class="utility-button"
                    type="button"
                    disabled={!canDownload || Boolean(restriction)}
                    aria-label={t.review(row.label)}
                    onclick={() => examplesDownload("example", row.id, row.label)}
                  >
                    {message("next.references.reviewDownload")}
                  </button>
                </td>
              </tr>
            {/each}
          </tbody>
        </table>
      </div>
    </div>
  {:else}
    <p role="status">{catalog.examples.length ? t.noMatches : message("next.references.emptyExamples")}</p>
  {/if}
</section>

<style>
  section {
    margin-block: var(--section-gap);
  }
  h2 {
    margin: 0 0 var(--section-heading-gap);
  }
  .test-genome,
  .example-controls {
    display: grid;
    gap: var(--sp-3);
  }
  .test-genome p {
    margin: 0;
  }
  .removal-note {
    font-size: var(--fs-sm);
  }
  .transfer-fields {
    align-items: end;
  }
  .transfer-fields label {
    display: grid;
    gap: var(--sp-1);
    max-inline-size: 100%;
  }
  .replace {
    display: flex;
    align-items: baseline;
    gap: var(--sp-2);
  }
  .replace input {
    margin-inline: 0;
    accent-color: var(--c-primary);
  }
  .example-controls {
    margin-block-end: var(--section-heading-gap);
  }
  .example-table :global(.data-table :is(th, td)) {
    vertical-align: top;
  }
  .example-table .example-action {
    text-align: end;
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
