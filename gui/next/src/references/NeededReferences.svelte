<script lang="ts">
  import type { Snippet } from "svelte";
  import type { CatalogGenome, LocalGenome } from "./api.ts";
  import { namedReference, referenceBuild, usedBy, type NeededReference } from "./model.ts";
  import { referenceSize, referenceText as t } from "./strings.ts";

  let { needed, local, downloadsActive, action }: {
    needed: NeededReference[]; local: Map<string, LocalGenome>; downloadsActive: boolean;
    action: Snippet<[CatalogGenome, boolean]>;
  } = $props();
</script>

<section aria-labelledby="needed-references">
  <h2 id="needed-references">{t.needed}</h2>
  {#if needed.length}
    <ul class="sheet needs-list">
      {#each needed as { file, row, uses } (file)}
        {@const installed = local.get(file)}
        {@const indexed = installed?.faiIndex && (!/\.(?:gz|bgz)$/i.test(file) || installed.gziIndex)}
        {@const state = installed ? (indexed ? "installed" : "unindexed") : row?.status ?? "unknown"}
        {@const size = installed?.sizeBytes}
        {@const partial = state === "incomplete"}
        {@const missing = state === "missing" || partial}
        <li>
          <div class="need-main">
            <strong>{namedReference(row) || file}</strong>
            {#if row}<span class="build">{referenceBuild(row)}</span>{/if}
            {#if uses.length === 1}
              <p>{usedBy(uses, missing)}{#if size} · {referenceSize(size)}{/if}</p>
            {:else}
              <details>
                <summary>{usedBy(uses, missing)}{#if size} · {referenceSize(size)}{/if}</summary>
                <ul aria-label={t.showFiles}>
                  {#each uses as use (use.file.id)}
                    <li>{use.file.name}{#if use.person} · {use.person}{/if}</li>
                  {/each}
                </ul>
              </details>
            {/if}
            {#if missing && uses.some(({ file }) => file.tag.toLowerCase() === "cram")}<p>{t.matchingCram}</p>{/if}
          </div>
          <div class="need-aside">
            <span class="status">
              <span class="pip" data-status={state === "installed" ? "ready" : partial || state === "unindexed" ? "needs_fix" : "unknown"}></span>
              {partial && !downloadsActive ? t.interrupted : t.status[state]}
            </span>
            {#if row && (missing || state === "unknown")}{@render action(row, partial)}{/if}
          </div>
        </li>
      {/each}
    </ul>
  {:else}
    <p>{t.noKnownReferences}</p>
  {/if}
</section>

<style>
  section { margin-block: 24px; }
  h2 { font-size: 15px; margin: 0 0 8px; }
  .needs-list { list-style: none; padding: 0; margin: 0; }
  .needs-list > li { display: flex; align-items: center; justify-content: space-between; gap: 8px 18px; padding: 10px 12px; }
  .needs-list > li + li { border-top: 1px solid var(--c-border); }
  .need-main { min-width: 0; overflow-wrap: anywhere; }
  .need-main p, details { color: var(--c-text-2); margin: 3px 0 0; font-size: 13px; }
  summary { cursor: pointer; }
  details ul { padding-inline-start: 1.4em; margin-block: 4px; }
  .build { color: var(--c-text-2); margin-inline-start: 7px; font-size: 13px; font-weight: 600; }
  .need-aside { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
  @media (max-width: 620px) {
    .needs-list > li { flex-direction: column; align-items: flex-start; }
  }
</style>
