<script lang="ts">
  import type { Snippet } from "svelte";
  import Status from "../components/Status.svelte";
  import type { CatalogGenome, LocalGenome } from "./api.ts";
  import { namedReference, referenceBuild, usedBy, type NeededReference, type UnmatchedReference } from "./model.ts";
  import { referenceSize, referenceText as t } from "./strings.ts";

  let {
    needed,
    unmatched,
    local,
    action,
  }: {
    needed: NeededReference[];
    unmatched: UnmatchedReference[];
    local: Map<string, LocalGenome>;
    action: Snippet<[CatalogGenome, boolean]>;
  } = $props();
</script>

<section aria-labelledby="needed-references">
  <h2 id="needed-references">{t.needed}</h2>
  {#if needed.length || unmatched.length}
    <ul class="sheet sheet-rows needs-list">
      {#each needed as { file, row, uses } (file)}
        {@const installed = local.get(file)}
        {@const indexed = installed?.faiIndex && (!/\.(?:gz|bgz)$/i.test(file) || installed.gziIndex)}
        {@const state = installed ? (indexed ? "installed" : "unindexed") : (row?.status ?? "unknown")}
        {@const size = installed?.sizeBytes}
        {@const partial = state === "incomplete"}
        {@const missing = state === "missing" || partial}
        <li class="sheet-row">
          <div class="sheet-row-main">
            <strong>{namedReference(row) || file}</strong>
            {#if row}<span class="build">{referenceBuild(row)}</span>{/if}
            {#if uses.length === 1}
              <p>{usedBy(uses, missing)}{size ? ` · ${referenceSize(size)}` : ""}</p>
            {:else}
              <details>
                <summary>{usedBy(uses, missing)}{size ? ` · ${referenceSize(size)}` : ""}</summary>
                <ul aria-label={t.showFiles}>
                  {#each uses as use (use.file.id)}
                    <li>{use.file.name}{use.person ? ` · ${use.person}` : ""}</li>
                  {/each}
                </ul>
              </details>
            {/if}
            {#if missing && uses.some(({ file }) => file.tag.toLowerCase() === "cram")}<p>{t.matchingCram}</p>{/if}
          </div>
          <div class="need-aside">
            <Status tone={state === "installed" ? "ready" : partial || state === "unindexed" ? "needs_fix" : "neutral"}>
              {t.status[state]}
            </Status>
            {#if row && (missing || state === "unknown")}{@render action(row, partial)}{/if}
          </div>
        </li>
      {/each}
      {#each unmatched as { key, person, build, reference, uses } (key)}
        <li class="sheet-row">
          <div class="sheet-row-main">
            <strong>{person ?? t.unassigned}</strong><span class="build">
              {t.buildLabel[build] ?? (build || t.unknownBuild)}
            </span>
            <p>
              {uses.map(({ file }) => file.name).join(" · ")}{reference ? ` · ${t.reportedReference(reference)}` : ""}
            </p>
          </div>
          <div class="need-aside"><Status>{t.exactUnknown}</Status></div>
        </li>
      {/each}
    </ul>
  {:else}
    <p>{t.noReferenceFiles}</p>
  {/if}
</section>

<style>
  section {
    margin-block: var(--section-gap);
  }
  h2 {
    margin: 0 0 var(--section-heading-gap);
  }
  .needs-list {
    list-style: none;
    padding: 0;
    margin: 0;
  }
  .sheet-row-main {
    overflow-wrap: anywhere;
  }
  .sheet-row-main p,
  details {
    color: var(--c-text-2);
    margin: 2px 0 0;
    font-size: var(--fs-sm);
  }
  summary {
    cursor: pointer;
  }
  details ul {
    padding-inline-start: 1.4em;
    margin-block: 4px;
  }
  .build {
    color: var(--c-text-2);
    margin-inline-start: 7px;
    font-size: 13px;
    font-weight: 600;
  }
  .need-aside {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
  }
  @media (max-width: 620px) {
    .needs-list > li {
      flex-direction: column;
      align-items: flex-start;
    }
  }
</style>
