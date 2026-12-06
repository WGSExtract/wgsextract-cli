<script lang="ts">
  import { viewerRowTables } from "../../../app/shared/viewer-rows.js";
  import { outputName } from "../guided/saved-results.svelte.ts";
  import { viewerLabels, type OpenViewer } from "../routes/access/viewer.ts";
  import type { Job } from "./api.ts";

  let { job, open }: { job: Job; open: OpenViewer } = $props();
  let strings = $state<Record<string, string>>();
  const maximumRows = 200;
  const tables = $derived(
    viewerRowTables({ raw: job.result ?? {} })
      .filter(({ track }) => track)
      .map((table) => ({ ...table, rows: table.rows.filter(({ locus }) => locus) }))
      .filter(({ rows }) => rows.length)
  );

  $effect(() => {
    if (!tables.length || strings) return;
    const controller = new AbortController();
    void viewerLabels(controller.signal)
      .then((labels) => {
        if (!controller.signal.aborted) strings = labels.strings;
      })
      .catch(() => {});
    return () => controller.abort();
  });
</script>

{#if strings}{#each tables as table (table.kind)}
    <section class="job-section">
      <h2>{strings[table.kind === "findings" ? "rowsFindings" : "rowsMtVariants"]}</h2>
      <ul class="sheet sheet-rows job-list">
        {#each table.rows.slice(0, maximumRows) as row, index (index)}
          <li class="sheet-row">
            <span class="sheet-row-main">{row.cells.filter(Boolean).join(" · ")}</span>
            <button
              class="job-button"
              type="button"
              onclick={(event) =>
                open(
                  {
                    source: "job-input",
                    jobId: job.id,
                    name: outputName(table.track),
                    locus: row.locus,
                    build: row.build,
                  },
                  event.currentTarget
                )}
            >
              {strings.nextViewAt?.replace("%{locus}", row.locus)}
            </button>
          </li>
        {/each}
      </ul>
      {#if table.rows.length > maximumRows}
        <p>
          {strings.rowsTruncated
            ?.replace("%{count}", String(maximumRows))
            .replace("%{total}", String(table.rows.length))}
        </p>
      {/if}
    </section>
  {/each}{/if}
