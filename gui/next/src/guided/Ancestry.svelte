<script lang="ts">
  import { message } from "../locale.ts";
  import { untrack } from "svelte";
  import { ChevronRight, ScanLine } from "@lucide/svelte";
  import { findLibrarySourceByPath } from "../components/library-source-picker.ts";
  import Segmented from "../components/Segmented.svelte";
  import type { Person } from "../library.ts";
  import { useLibraryCatalog } from "../library-catalog-context.ts";
  import { inferFileBuild, matchBuildChoice } from "../tools/source-properties.ts";
  import { yDnaEligibility } from "../sample-sex.ts";
  import { fileIssue, personHref, referenceHref, referenceIssue } from "../routes/library/model.ts";
  import { taskText } from "../tasks/text.ts";
  import { taskHref, toolTaskHref } from "../tasks/routes.ts";
  import { navigate } from "../router.ts";
  import { ancestrySource, isVcf, lineageOptions } from "./ancestry.ts";
  import { runResult, runKey, type AncestryRun } from "./ancestry-jobs.ts";
  import { acceptsAlignment } from "./convert.ts";
  import AncestryLineage from "./AncestryLineage.svelte";
  import AncestryEvidence from "./AncestryEvidence.svelte";
  import AncestryProportions from "./AncestryProportions.svelte";
  import type { TaskHeading } from "../tasks/guided-state.ts";
  import type { Draft } from "../tools/schema.ts";
  import AllOptions from "./AllOptions.svelte";
  import GuidedOptionFields from "./GuidedOptionFields.svelte";
  import GuidedRun from "./GuidedRun.svelte";
  import { useGuidedOptions } from "./guided-options.svelte.ts";
  import { ancestryControls } from "./guided-options.ts";
  import SourceField from "./SourceField.svelte";
  import { localPath, request, type Parameters } from "./operations.ts";
  import { resultFor, useSavedResults } from "./saved-results.svelte.ts";
  import "./guided.css";
  import "./ancestry.css";

  let {
    header,
    person,
    fileId,
    runs,
    installed,
    historyRevision,
  }: {
    header: TaskHeading;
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
  let paint = $state<"" | "continental" | "subcontinental">("");
  let buildManual = false;
  let buildAutoFilled = false;
  const catalog = useLibraryCatalog();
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
  const optionGroups = [
    { op: "lineage/y", slug: "y-haplogroup", label: "next.recipe.yAction" },
    { op: "lineage/mt", slug: "mt-haplogroup", label: "next.data.run.lineage-mt-haplogroup.action" },
    {
      op: "ancestry/admixture",
      slug: "ancestry-proportions",
      label: "next.ui.guided.ancestryProportions.estimate-ancestry-proportions",
    },
    { op: "lineage/y-str", slug: "y-str", label: "next.ui.guided.ancestry.y-str-markers" },
  ] as const;
  type Analysis = (typeof optionGroups)[number]["op"];
  let optionsOpen = $state(false);
  let drafts = $state<Partial<Record<Analysis, Record<string, Draft>>>>({});
  const activeGroups = $derived(
    optionGroups.filter(({ op }) => (op === "lineage/y-str" ? acceptsAlignment(input) : true))
  );
  let selectedAnalysis = $state<string>();
  const activeAnalysis = $derived(activeGroups.find(({ op }) => op === selectedAnalysis) ?? activeGroups[0]);
  const optionsByOp = new Map(
    optionGroups.map(({ op, slug }) => [
      op,
      useGuidedOptions({
        op,
        slug,
        enabled: () => optionsOpen && activeAnalysis?.op === op,
        curated: () => ancestryControls(op, source === "kit"),
        drafts: () => drafts[op] ?? {},
      }),
    ])
  );
  const kitParams = $derived(params && source === "kit" && build ? { ...params, build } : params);
  const lineageParams = $derived({
    "lineage/y": optionsByOp.get("lineage/y")?.extend(kitParams),
    "lineage/mt": optionsByOp.get("lineage/mt")?.extend(kitParams),
  });
  const ancestryBaseParams = $derived(
    kitParams && paint
      ? { ...kitParams, paint: source === "kit" && paint === "subcontinental" ? "continental" : paint }
      : kitParams
  );
  $effect(() => {
    if (source === "kit" && paint === "subcontinental") {
      paint = "continental";
    }
  });
  const ancestryParams = $derived(optionsByOp.get("ancestry/admixture")?.extend(ancestryBaseParams));
  const strParams = $derived(optionsByOp.get("lineage/y-str")?.extend(params));
  const ancestryRun = $derived(runs.get(runKey("ancestry/admixture", ancestryParams)));
  const completed = $derived(
    [ancestryRun, ...lineageOptions.map((line) => runs.get(runKey(line.op, lineageParams[line.op])))]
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
  let kitMissingY = $state(false);
  let kitMissingMt = $state(false);
  $effect(() => {
    kitMissingY = false;
    kitMissingMt = false;
    if (source !== "kit" || !localPath(input)) return;
    const kitPath = input.trim();
    const controller = new AbortController();
    void request("/api/file-state", {
      method: "POST",
      body: JSON.stringify({ context: { fieldValues: { kit: kitPath } } }),
      signal: controller.signal,
    })
      .then((res) => {
        if (controller.signal.aborted || !res || typeof res !== "object") return;
        const values = (res as { values?: Record<string, string> }).values;
        kitMissingY = values?.["kit.microarrayMissingY"] === "true";
        kitMissingMt = values?.["kit.microarrayMissingMt"] === "true";
      })
      .catch(() => {
        // Leave buttons enabled if file-state is unavailable (e.g. dev/mock mode).
      });
    return () => controller.abort();
  });
  const yEligibility = $derived(yDnaEligibility("lineage/y", assignment, lineageParams["lineage/y"]?.force === true));
  const yBlocked = $derived(
    yEligibility.blocked ??
      (source === "kit" && kitMissingY ? message("next.ui.guided.ancestryLineage.kit-missing-y") : undefined)
  );
  const mtBlocked = $derived(
    source === "kit" && kitMissingMt ? message("next.ui.guided.ancestryLineage.kit-missing-mt") : undefined
  );
  const strEligibility = $derived(yDnaEligibility("lineage/y-str", assignment, strParams?.force === true));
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
        : genome.readiness?.quick_compress
          ? "vcf/compress"
          : genome.readiness?.index === "missing" || genome.readiness?.index === "stale"
            ? alignment
              ? "reads/index"
              : "vcf/index"
            : undefined;
    if (op) return toolTaskHref("sort-index", { op, person, file: genome });
    if (genome.ref && referenceIssue(genome)) return referenceHref(genome.ref);
    return personHref(person);
  });

  function setInput(path: string) {
    if (path === input) return;
    input = path;
    reference = "";
    if (!buildManual) {
      build = "";
      buildAutoFilled = false;
    }
    drafts = {};
    selectedAnalysis = undefined;
  }

  $effect(() => {
    if (source !== "kit") return;
    const file =
      assignment ?? (input ? findLibrarySourceByPath(catalog.people(), catalog.unassigned(), input)?.file : undefined);
    const inferred = input ? inferFileBuild(file, input) : undefined;
    const matched = inferred ? matchBuildChoice(inferred, ["hg19", "hg38", "t2t"]) : undefined;
    untrack(() => {
      if (buildManual) return;
      if (matched && (!build || buildAutoFilled)) {
        build = matched as "hg19" | "hg38" | "t2t";
        buildAutoFilled = true;
      } else if (!matched && buildAutoFilled) {
        build = "";
        buildAutoFilled = false;
      }
    });
  });

  function chooseInput(path: string) {
    setInput(path);
    const file = selectableFiles.find((item) => item.path === path);
    if (person && file) navigate(taskHref("haplogroups", { person, file }));
  }

  $effect(() => {
    const files = selectableFiles;
    untrack(() => {
      if (person && !files.some((file) => file.path === input)) {
        setInput((fileId ? files.find((file) => file.id === fileId) : files[0])?.path ?? "");
      }
    });
  });

  function toolLink(slug: string) {
    return toolTaskHref(slug, person && assignment ? { person, file: assignment } : undefined);
  }
</script>

<article class="guided guided-task guided-ancestry">
  {@render header(
    person
      ? message("next.ui.guided.ancestry.ancestry-and-lineage-for-value1", { value1: person.name })
      : message("next.ui.guided.ancestry.ancestry-and-lineage"),
    source === "kit"
      ? message("next.ui.guided.ancestry.see-how-the-dna-in-this")
      : message("next.ui.guided.ancestry.find-direct-paternal-and-maternal-lines")
  )}
  <SourceField
    regionLabel={message("next.ui.guided.ancestry.source-file")}
    unavailable={person && !selectableFiles.length
      ? message("next.ui.guided.ancestry.no-ready-genome-or-dna-test")
      : undefined}
    person={sourcePerson}
    bind:input={() => input, chooseInput}
    {accepts}
    hint={message("next.ui.guided.ancestry.absolute-path-to-a-bam-cram")}
    manualHref={taskHref("haplogroups")}
  >
    {#if bcf || isVcf(input)}<p class="guided-note">
        {message("next.ui.guided.ancestry.use-a-single-sample-variant-file")}
      </p>{/if}
  </SourceField>
  {#if source === "kit"}
    <aside class="notice ancestry-kit">
      <ScanLine size={18} aria-hidden="true" />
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

  <AllOptions bind:open={optionsOpen}>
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
              { value: "", label: message("next.ui.guided.ancestry.detect-from-file") },
              { value: "hg19", label: "GRCh37 (hg19)" },
              { value: "hg38", label: "GRCh38 (hg38)" },
              { value: "t2t", label: "CHM13 (T2T)" },
            ] as const}
            value={build}
            change={(value: typeof build) => {
              buildManual = true;
              buildAutoFilled = false;
              build = value;
            }}
          />
        </div>
      {/if}
      <p class="guided-note">
        {message("next.context.conversionDefault")}
      </p>
    </div>
    <div class="guided-fields">
      <label>
        {taskText.chooseTool}
        <select
          value={activeAnalysis?.op}
          onchange={(event) => {
            selectedAnalysis = event.currentTarget.value;
          }}
        >
          {#each activeGroups as { op, label } (op)}
            <option value={op}>{message(label)}</option>
          {/each}
        </select>
      </label>
    </div>
    {#if activeAnalysis}
      {@const { op } = activeAnalysis}
      {@const optionState = optionsByOp.get(op)}
      {#if optionState}
        <GuidedOptionFields
          options={optionState}
          drafts={drafts[op] ?? {}}
          update={(name: string, value: Draft) => {
            drafts[op] = { ...drafts[op], [name]: value };
          }}
        />
        {#if op === "lineage/y-str"}
          {#if strEligibility.blocked || strEligibility.warning}<p class="notice">
              {strEligibility.blocked ?? strEligibility.warning}
            </p>{/if}
          <GuidedRun
            {op}
            params={strEligibility.blocked ? undefined : strParams}
            {runs}
            label={message("next.data.run.lineage-y-str.action")}
          />
        {/if}
      {/if}
    {/if}
  </AllOptions>

  {#key input}
    <AncestryProportions
      kit={source === "kit"}
      alignment={acceptsAlignment(input)}
      {lookup}
      {saved}
      {metrics}
      details={result?.details}
      params={ancestryParams}
      {runs}
      bind:paint
    />
    <AncestryLineage
      {input}
      {installed}
      {lookup}
      paramsByOp={lineageParams}
      {runs}
      {yBlocked}
      {mtBlocked}
      yWarning={yEligibility.warning}
      {person}
      file={assignment}
    />
  {/key}
  <section class="guided-section" aria-labelledby="guided-ancestry-more">
    <h2 id="guided-ancestry-more">
      {person
        ? message("next.ui.guided.ancestry.more-you-can-run-for-value1", { value1: person.name })
        : message("next.ui.guided.ancestry.more-you-can-run")}
    </h2>
    <div class="sheet ancestry-next">
      {#if acceptsAlignment(input)}
        {#if strEligibility.blocked}
          <p class="ancestry-unavailable">
            <span>
              <strong>{message("next.ui.guided.ancestry.y-str-markers-unavailable")}</strong><small>
                {strEligibility.blocked}
              </small>
            </span>
          </p>
        {/if}
        <a href={toolLink("relatedness")}>
          <span>
            <strong>{message("next.ui.guided.ancestry.relatedness")}</strong><small>
              {message("next.ui.guided.ancestry.compare-this-alignment-with-other-local")}
            </small>
          </span><ChevronRight size={16} aria-hidden="true" />
        </a>
      {/if}
      <a href="/next/learn/ancestry">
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
