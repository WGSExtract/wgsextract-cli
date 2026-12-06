<script lang="ts">
  import { message } from "../locale.ts";
  import { untrack } from "svelte";
  import { ChevronRight, ScanLine } from "@lucide/svelte";
  import Segmented from "../components/Segmented.svelte";
  import type { Person } from "../library.ts";
  import { yDnaEligibility } from "../sample-sex.ts";
  import { fileIssue, personHref, referenceHref, referenceIssue } from "../routes/library/model.ts";
  import { ancestrySource, isVcf, lineageOptions } from "./ancestry.ts";
  import { runResult, runKey, type AncestryRun } from "./ancestry-jobs.ts";
  import { acceptsAlignment } from "./convert.ts";
  import AncestryLineage from "./AncestryLineage.svelte";
  import AncestryEvidence from "./AncestryEvidence.svelte";
  import AncestryProportions from "./AncestryProportions.svelte";
  import SourceField from "./SourceField.svelte";
  import { localPath, type Parameters } from "./operations.ts";
  import { resultFor, useSavedResults } from "./saved-results.svelte.ts";
  import "./guided.css";
  import "./ancestry.css";

  let {
    person,
    fileId,
    runs,
    installed,
    historyRevision,
  }: {
    person?: Person;
    fileId?: string;
    runs: Map<string, AncestryRun>;
    installed: boolean;
    historyRevision: string;
  } = $props();
  const accepts = (path: string) => Boolean(ancestrySource(path));
  let input = $state("");
  let reference = $state("");
  let build = $state<"" | "hg19" | "hg38" | "t2t">("");
  const source = $derived(ancestrySource(input));
  const bcf = $derived(/\.bcf$/i.test(input.trim()));
  const selectableFiles = $derived(
    person?.files
      .filter((file) => file.status === "ready" && file.path && localPath(file.path) && accepts(file.path))
      .sort((a, b) => Number(Boolean(fileIssue(a))) - Number(Boolean(fileIssue(b)))) ?? []
  );
  const sourcePerson = $derived(person && { ...person, files: selectableFiles });
  const params = $derived.by<Parameters | undefined>(() => {
    if (!localPath(input) || !source || (reference.trim() && !localPath(reference))) return;
    if (person && !selectableFiles.some((file) => file.path === input)) return;
    const value: Parameters = { input: input.trim(), download: false };
    if (reference.trim()) value.ref = reference.trim();
    return value;
  });
  const ancestryParams = $derived(params && source === "kit" && build ? { ...params, build } : params);
  const ancestryRun = $derived(runs.get(runKey("ancestry/admixture", ancestryParams)));
  const completed = $derived(
    [ancestryRun, ...lineageOptions.map((line) => runs.get(runKey(line.op, params)))]
      .map((run) => (run?.state === "submitted" && run.job?.status === "succeeded" ? run.id : ""))
      .join(",")
  );
  const history = useSavedResults(
    () => (localPath(input) && source ? [input.trim()] : []),
    () => `${historyRevision}:${completed}`,
    () => installed
  );
  const lookup = $derived(history.forSource(input.trim()));
  const genome = $derived(
    selectableFiles.find((file) => file.path && ancestrySource(file.path) === "genome") ??
      person?.files.find((file) => file.path && file.status === "needs_fix" && ancestrySource(file.path) === "genome")
  );
  const genomeIssue = $derived(genome && fileIssue(genome));
  const assignment = $derived(selectableFiles.find((file) => file.path === input));
  const yBlocked = $derived(yDnaEligibility("lineage/y", assignment).blocked);
  const saved = $derived(resultFor(lookup, "ancestry/admixture"));
  const result = $derived(installed ? saved?.result : runResult(ancestryRun));
  const metrics = $derived(result?.metrics);
  const genomeRepair = $derived.by(() => {
    if (!person || !genome || !genomeIssue) return;
    const alignment = acceptsAlignment(genome.path ?? "");
    const op =
      genome.readiness?.coordinate_sorted === false
        ? alignment
          ? "reads/sort"
          : "vcf/sort"
        : genome.readiness?.index === "missing"
          ? alignment
            ? "reads/index"
            : "vcf/index"
          : undefined;
    if (op) return `#tools/sort-index?${new URLSearchParams({ op, person: person.id, file: genome.id })}`;
    if (genome.ref && referenceIssue(genome)) return referenceHref(genome.ref);
    return personHref(person.id);
  });

  function setInput(path: string) {
    if (path === input) return;
    input = path;
    reference = "";
    build = "";
  }

  function chooseInput(path: string) {
    setInput(path);
    const file = selectableFiles.find((item) => item.path === path);
    if (person && file) location.hash = `ancestry/${encodeURIComponent(person.id)}/${encodeURIComponent(file.id)}`;
  }

  $effect(() => {
    const files = selectableFiles;
    untrack(() => {
      if (person && !files.some((file) => file.path === input)) {
        setInput((fileId ? files.find((file) => encodeURIComponent(file.id) === fileId) : files[0])?.path ?? "");
      }
    });
  });

  function toolLink(slug: string) {
    if (!person || !assignment) return `#tools/${slug}`;
    return `#tools/${slug}?${new URLSearchParams({ person: person.id, file: assignment.id })}`;
  }
</script>

<article class="guided guided-ancestry">
  <header class="heading">
    <div>
      <h1>
        {person
          ? message("next.ui.guided.ancestry.ancestry-and-lineage-for-value1", { value1: person.name })
          : message("next.ui.guided.ancestry.ancestry-and-lineage")}
      </h1>
      <p>
        {source === "kit"
          ? message("next.ui.guided.ancestry.see-how-the-dna-in-this")
          : message("next.ui.guided.ancestry.find-direct-paternal-and-maternal-lines")}
      </p>
    </div>
  </header>
  <section
    class="guided-section sheet sheet-pad guided-source-card"
    aria-label={message("next.ui.guided.ancestry.source-file")}
  >
    {#if person && !selectableFiles.length}<p>{message("next.ui.guided.ancestry.no-ready-genome-or-dna-test")}</p>{/if}
    <SourceField
      person={sourcePerson}
      bind:input={() => input, chooseInput}
      {accepts}
      hint={message("next.ui.guided.ancestry.absolute-path-to-a-bam-cram")}
      manualHref="#ancestry"
    />
    {#if bcf || isVcf(input)}<p class="guided-note">
        {message("next.ui.guided.ancestry.use-a-single-sample-variant-file")}
      </p>{/if}
  </section>
  {#if source === "kit"}
    <aside class="notice ancestry-kit">
      <ScanLine size={17} aria-hidden="true" />
      <div>
        <strong>{message("next.ui.guided.ancestry.from-a-kit-so-less-exact")}</strong>
        <span>
          {message("next.ui.guided.ancestry.a-kit-reads-fewer-sites-use")}
          {#if genomeIssue}<bdi>{genome?.name}</bdi>: {genomeIssue}.{/if}
        </span>
      </div>
      {#if genomeRepair}
        <a class="ui-button" data-size="small" href={genomeRepair}>
          {message("next.ui.guided.ancestry.fix-the-genome")}
        </a>
      {:else if genome?.path && selectableFiles.includes(genome)}
        <button type="button" class="ui-button" data-size="small" onclick={() => chooseInput(genome?.path ?? "")}>
          {message("next.ui.guided.ancestry.use")}
          {genome.tag}
          {message("next.ui.guided.ancestry.for")}
          {yBlocked ? message("next.ui.guided.ancestry.mtdna-lineage") : message("next.ui.guided.ancestry.lineage")}
        </button>
      {/if}
    </aside>
  {/if}
  {#if localPath(input) && source && installed}
    {#if lookup.state === "checking"}<p class="guided-note" role="status">
        {message("next.ui.guided.ancestry.looking-for-saved-results-for-this")}
      </p>
    {:else if lookup.state === "unavailable"}
      <p class="guided-note">
        {message("next.ui.guided.ancestry.saved-results-couldn-t-be-checked")}
        <button class="ui-button" type="button" onclick={() => history.retry()}>
          {message("next.ui.guided.ancestry.check-again")}
        </button>
      </p>
    {/if}
  {/if}

  {#key input}
    <AncestryLineage {input} {installed} {lookup} {params} {runs} {yBlocked} {person} file={assignment} />
    <AncestryProportions
      kit={source === "kit"}
      {lookup}
      {saved}
      {metrics}
      details={result?.details}
      params={ancestryParams}
      {runs}
    />
  {/key}
  <details class="guided-more guided-section">
    <summary>{message("next.ui.guided.ancestry.more-options")}</summary>
    <div class="guided-fields">
      <label>
        {message("next.ui.guided.ancestry.reference-fasta")}
        <input
          type="text"
          bind:value={reference}
          placeholder={message("next.ui.guided.ancestry.automatic-unless-specified")}
          spellcheck="false"
        />
      </label>
      {#if source === "kit"}
        <div class="guided-segment">
          <span>{message("next.ui.guided.ancestry.kit-reference-build")}</span>
          <Segmented
            label={message("next.ui.guided.ancestry.kit-reference-build")}
            options={[
              { value: "", label: "Detect from file" },
              { value: "hg19", label: "GRCh37 (hg19)" },
              { value: "hg38", label: "GRCh38 (hg38)" },
              { value: "t2t", label: "CHM13 (T2T)" },
            ] as const}
            value={build}
            change={(value: typeof build) => {
              build = value;
            }}
          />
        </div>
      {/if}
      <p class="guided-note">
        {message("next.ui.guided.ancestry.each-job-saves-to-a-new")}
      </p>
    </div>
  </details>
  <section class="guided-section" aria-labelledby="guided-ancestry-more">
    <h2 id="guided-ancestry-more">
      {person
        ? message("next.ui.guided.ancestry.more-you-can-run-for-value1", { value1: person.name })
        : message("next.ui.guided.ancestry.more-you-can-run")}
    </h2>
    <div class="sheet ancestry-next">
      {#if acceptsAlignment(input)}
        {#if yBlocked}
          <p class="ancestry-unavailable">
            <span>
              <strong>{message("next.ui.guided.ancestry.y-str-markers-unavailable")}</strong><small>{yBlocked}</small>
            </span>
          </p>
        {:else}
          <a href={toolLink("y-str")}>
            <span>
              <strong>{message("next.ui.guided.ancestry.y-str-markers")}</strong><small>
                {message("next.ui.guided.ancestry.call-repeat-counts-from-aligned-reads")}
              </small>
            </span><ChevronRight size={16} aria-hidden="true" />
          </a>
        {/if}
        <a href={toolLink("relatedness")}>
          <span>
            <strong>{message("next.ui.guided.ancestry.relatedness")}</strong><small>
              {message("next.ui.guided.ancestry.compare-this-alignment-with-other-local")}
            </small>
          </span><ChevronRight size={16} aria-hidden="true" />
        </a>
      {/if}
      <a href="#learn/ancestry">
        <span>
          <strong>{message("next.ui.guided.ancestry.lineage-ancestry-and-relatives")}</strong><small>
            {message("next.ui.guided.ancestry.learn-what-each-result-can-tell")}
          </small>
        </span><ChevronRight size={16} aria-hidden="true" />
      </a>
    </div>
  </section>
  <AncestryEvidence {metrics} kit={source === "kit"} />
</article>
