<script lang="ts">
  import { desktopLocation } from "../../desktop-location.ts";
  import { message } from "../../locale.ts";
  import { ChevronRight, FolderOpen } from "@lucide/svelte";
  import { onDestroy } from "svelte";
  import { SvelteMap, SvelteSet } from "svelte/reactivity";
  import { conversions } from "../../guided/convert.ts";
  import { ancestryRows, lineageOptions, percent } from "../../guided/ancestry.ts";
  import { outputName, type SavedResult } from "../../guided/saved-results.svelte.ts";
  import type { Job, JobsApi } from "../../jobs/api.ts";
  import { jobTitle } from "../../jobs/details.ts";
  import { jobHref, time } from "../../jobs/format.ts";
  import { resultError } from "../../jobs/result-details.ts";
  import { resultHeadline } from "../../jobs/result-headline.ts";
  import { sharedDnaOp } from "../../jobs/shared-dna.ts";
  import { pathKey } from "../../jobs/subjects.ts";
  import type { GenomeFile, Person } from "../../library.ts";
  import YHaplogroup from "../../components/YHaplogroup.svelte";
  import { historicYResultNotice, yResultForceNote } from "../../sample-sex.ts";
  import { text } from "../../strings.ts";
  import ViewerButton from "../access/ViewerButton.svelte";
  import { libraryViewerEntry, viewerFormat, type OpenViewer } from "../access/viewer.ts";
  import { parentPath } from "./read-pairs.ts";
  import { lineageEvidence } from "./model.ts";

  const { localDesktop } = desktopLocation();
  let {
    person,
    outputs,
    jobs,
    saved,
    api,
    openViewer,
  }: {
    person: Person;
    outputs: GenomeFile[];
    jobs: ReadonlyMap<string, Job>;
    saved: { file: GenomeFile; job: SavedResult }[];
    api?: JobsApi;
    openViewer?: OpenViewer;
  } = $props();
  function title(job: Pick<Job, "op" | "recipe_selector">) {
    const format = conversions.find(({ op, to }) => job.op === op && (!to || job.recipe_selector === to));
    return format ? message("next.library.results.conversion", { format: format.label }) : jobTitle(job);
  }
  function summary(job: SavedResult) {
    const { metrics } = job.result ?? {};
    const lineage = lineageOptions.find(({ op }) => op === job.op);
    if (lineage && typeof metrics?.haplogroup === "string" && metrics.haplogroup.trim()) {
      return {
        value: metrics.haplogroup,
        evidence: lineageEvidence(metrics, lineage.key === "mt" ? lineage.score : undefined).join(" · "),
        metrics,
      };
    }
    if (job.op === "ancestry/admixture") {
      const shares = ancestryRows(metrics ?? {}, 7)
        .filter(({ share }) => share > 0)
        .slice(0, 3);
      if (shares.length)
        return {
          value: shares.map(({ label, share }) => `${label} ${percent.format(share)}`).join(" · "),
          evidence: "",
          metrics,
        };
    }
  }
  type ResultRow = {
    key: string;
    id?: string;
    title: string;
    finished?: string;
    files: Set<string>;
    sources: Set<string>;
    paths: Set<string>;
    summary?: ReturnType<typeof summary>;
    historic?: string;
    paternal?: boolean;
    note?: string;
  };
  const comparisons = $derived.by(() => {
    const files = new Map(person.files.flatMap(({ path, name }) => (path ? [[pathKey(path), name]] : [])));
    return [...jobs.values()]
      .filter(({ op, status }) => (op === "ancestry/relate" || op === sharedDnaOp) && status === "succeeded")
      .flatMap((job) => {
        const inputs = job.inputs?.paths ?? [];
        const sources = inputs.flatMap((path) => {
          const name = files.get(pathKey(path));
          return name ? [name] : [];
        });
        return sources.length ? [{ job, sources, count: inputs.length }] : [];
      })
      .sort((a, b) => (b.job.finished ?? b.job.created).localeCompare(a.job.finished ?? a.job.created));
  });
  const rows = $derived.by(() => {
    const records = new SvelteMap<string, ResultRow>();
    for (const { file, job } of saved) {
      const row: ResultRow = records.get(job.id) ?? {
        key: job.id,
        id: job.id,
        title: title(job),
        finished: job.finished,
        files: new Set(),
        sources: new Set(),
        paths: new Set(),
      };
      row.historic ??= historicYResultNotice(job, person, file);
      row.paternal = job.op === "lineage/y";
      row.note ??= yResultForceNote(job);
      row.summary ??= summary(job);
      row.sources.add(file.name);
      for (const { path } of job.result?.outputs ?? []) {
        row.files.add(outputName(path));
        row.paths.add(path);
      }
      records.set(job.id, row);
    }
    for (const file of outputs) {
      const job = file.job ? jobs.get(file.job) : undefined;
      if (comparisons.some(({ job: result }) => job?.id === result.id)) continue;
      const key = job?.id ?? file.id;
      const existing = records.get(key);
      const row = existing ?? {
        key,
        id: job?.id,
        title: job ? title(job) : file.tag,
        finished: job?.finished,
        files: new Set<string>(),
        sources: new Set<string>(),
        paths: new Set<string>(),
      };
      if (!existing && job?.status === "succeeded") {
        const source =
          file.sources_complete && file.source_ids?.length === 1
            ? person.files.find(({ id }) => id === file.source_ids?.[0])
            : undefined;
        row.historic = historicYResultNotice(job, person, source);
        row.note = yResultForceNote(job);
      }
      row.files.add(file.name);
      if (file.path) row.paths.add(file.path);
      for (const input of person.files) if (file.source_ids?.includes(input.id)) row.sources.add(input.name);
      records.set(key, row);
    }
    return [...records.values()].sort((a, b) => (b.finished ?? "").localeCompare(a.finished ?? ""));
  });
  const sharedFolder = $derived.by(() => {
    const folders = new Set(rows.flatMap(({ paths }) => [...paths].map(parentPath)));
    if (folders.size === 1) return rows.find(({ id, paths }) => id && paths.size);
  });
  const openingPeople = new SvelteSet<string>();
  const opening = $derived(openingPeople.has(person.id));
  let problem = $state("");
  let mounted = true;

  onDestroy(() => {
    mounted = false;
  });

  $effect(() => {
    void person.id;
    problem = "";
  });

  async function openFolder() {
    const personId = person.id;
    if (!api || !sharedFolder?.id || openingPeople.has(personId)) return;
    const row = sharedFolder;
    const id = sharedFolder.id;
    const signal = AbortSignal.timeout(15_000);
    openingPeople.add(personId);
    problem = "";
    try {
      const detail = await api.get(id, signal);
      const { files } = await api.outputs(id, signal);
      if (!mounted || person.id !== personId) return;
      const selected = files.find(
        ({ receipt, state, outputIndex }) =>
          receipt &&
          state === "available" &&
          outputIndex !== undefined &&
          row.paths.has(detail.result?.outputs?.[outputIndex]?.path ?? "")
      );
      if (!selected?.receipt) {
        if (mounted && person.id === personId) problem = message("next.library.results.noFileToReveal");
      } else {
        await api.reveal(id, selected.receipt, signal);
      }
    } catch {
      if (mounted && person.id === personId) problem = resultError();
    } finally {
      openingPeople.delete(personId);
    }
  }
</script>

<section class="person-section">
  <div class="person-section-head">
    <h2>{text.madeFrom}</h2>
    {#if localDesktop() && api && sharedFolder?.id}
      <button
        type="button"
        class="ui-button"
        data-kind="quiet"
        data-size="small"
        disabled={opening}
        onclick={openFolder}
      >
        <FolderOpen size={16} aria-hidden="true" />{message("next.ui.routes.personResults.open-folder")}
      </button>
    {/if}
  </div>
  {#if problem}<p role="alert">{problem}</p>{/if}
  {#if comparisons.length}
    <ul class="sheet sheet-rows relatedness-cards">
      {#each comparisons as { job, sources, count } (job.id)}
        <li class="sheet-row">
          <div class="sheet-row-main">
            <strong>{jobTitle(job)}</strong>
            <small>
              {(job.op === sharedDnaOp && resultHeadline(job)) || message("next.relatedness.filesCompared", { count })} ·
              {time(job.finished ?? job.created, true)}
            </small>
            <small>{text.derivedFrom(sources.join(", "))}</small>
          </div>
          <a href={jobHref(job.id)}>
            {text.viewResult}<ChevronRight size={16} aria-hidden="true" />
          </a>
        </li>
      {/each}
    </ul>
  {/if}
  {#if rows.length}
    <!-- svelte-ignore a11y_no_noninteractive_tabindex (Keyboard users can scroll wide result rows.) -->
    <div class="sheet table-scroll" role="region" tabindex="0" aria-label={text.madeFrom}>
      <table class="data-table results">
        <thead>
          <tr>
            <th scope="col">{message("next.ui.routes.personResults.what")}</th><th scope="col">
              {message("next.ui.routes.personResults.result")}
            </th><th scope="col">{message("next.ui.routes.personResults.when")}</th>
          </tr>
        </thead>
        <tbody>
          {#each rows as row (row.key)}
            <tr>
              <th scope="row">{row.title}</th>
              <td>
                {#if row.summary}
                  {#if row.paternal}<YHaplogroup
                      value={row.summary.value}
                      note={row.note}
                      metrics={row.summary.metrics}
                      mode="compact"
                    />
                  {:else}<strong>{row.summary.value}</strong>{/if}
                  {#if row.summary.evidence}<small>{row.summary.evidence}</small>{/if}
                {:else}
                  <span class="filename">{[...row.files].join(", ")}</span>
                  {#if row.note}<small>{row.note}</small>{/if}
                {/if}
                {#if row.historic}<small>{row.historic}</small>{/if}
                {#if row.sources.size}<small>{text.derivedFrom([...row.sources].join(", "))}</small>{/if}
                <div class="result-actions">
                  {#if row.id}<a href={jobHref(row.id)}>
                      {text.viewResult}<ChevronRight size={16} aria-hidden="true" />
                    </a>{/if}
                  {#if openViewer && row.id}
                    {#each outputs.filter((file) => file.job === row.id && viewerFormat(file.name) && file.path && row.paths.has(file.path)) as output (output.id)}
                      {@const outputIndex =
                        jobs.get(row.id)?.result?.outputs?.findIndex(({ path }) => path === output.path) ?? -1}
                      <ViewerButton
                        entry={outputIndex >= 0
                          ? {
                              source: "result",
                              jobId: row.id,
                              outputIndex,
                              name: output.name,
                              context: person.name,
                              file: output,
                            }
                          : libraryViewerEntry(output, person.name)}
                        open={openViewer}
                      />
                    {/each}
                  {/if}
                </div>
              </td>
              <td>{row.finished ? time(row.finished, true) : "—"}</td>
            </tr>
          {/each}
        </tbody>
      </table>
    </div>
  {:else if !comparisons.length}
    <p class="results-empty">{text.noResults}</p>
  {/if}
</section>

<style>
  .results :is(th, td) {
    vertical-align: top;
    overflow-wrap: anywhere;
  }
  .results tbody th {
    min-inline-size: 8.5rem;
    width: 26%;
    color: var(--c-text);
    font-weight: 650;
  }
  .results :is(thead th, tbody td):last-child {
    text-align: end;
    font-variant-numeric: tabular-nums;
    white-space: nowrap;
    color: var(--c-text-2);
  }
  .results td small,
  .relatedness-cards small {
    display: block;
    color: var(--c-text-2);
  }
  .results a,
  .relatedness-cards a {
    display: inline-flex;
    align-items: center;
    gap: 4px;
    color: var(--c-primary);
  }
  .result-actions {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 7px;
  }
  .results-empty {
    margin: 0;
    color: var(--c-text-2);
  }
  .relatedness-cards {
    margin-block: 0 var(--sp-2);
    padding: 0;
    list-style: none;
    overflow-wrap: anywhere;
  }
  @media (max-width: 600px) {
    .results {
      min-inline-size: 27rem;
    }
  }
  @media (max-width: 800px), (pointer: coarse) {
    .results a,
    .relatedness-cards a {
      min-block-size: var(--touch-target);
    }
  }
</style>
