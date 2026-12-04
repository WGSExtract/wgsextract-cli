<script lang="ts">
  import { untrack } from "svelte";
  import { ChevronRight } from "@lucide/svelte";
  import type { Person } from "../library.ts";
  import { text } from "../strings.ts";
  import { ancestryRows, ancestrySource, isVcf, lineageOptions, percent, reportedTree, supportsLineage } from "./ancestry.ts";
  import { runResult, runKey, type AncestryRun } from "./ancestry-jobs.ts";
  import { acceptsAlignment } from "./convert.ts";
  import AncestryBar from "./AncestryBar.svelte";
  import GuidedRun from "./GuidedRun.svelte";
  import SourceField from "./SourceField.svelte";
  import { jobLink, localPath, type Parameters } from "./operations.ts";
  import { resultFor, useSavedResults } from "./saved-results.svelte.ts";
  import "./guided.css";
  import "./ancestry.css";

  let { person, fileId, runs, installed, historyRevision }: {
    person?: Person; fileId?: string; runs: Map<string, AncestryRun>; installed: boolean; historyRevision: string;
  } = $props();
  const accepts = (path: string) => Boolean(ancestrySource(path));
  let input = $state("");
  let reference = $state("");
  let build = $state("");
  let level = $state<7 | 12>(7);
  const source = $derived(ancestrySource(input));
  const bcf = $derived(/\.bcf$/i.test(input.trim()));
  const selectableFiles = $derived(person?.files.filter((file) =>
    file.status === "ready" && file.path && localPath(file.path) && accepts(file.path)) ?? []);
  const params = $derived.by<Parameters | undefined>(() => {
    if (!localPath(input) || !source || (reference.trim() && !localPath(reference))) return;
    if (person && !selectableFiles.some((file) => file.path === input)) return;
    const value: Parameters = { input: input.trim(), download: false };
    if (reference.trim()) value.ref = reference.trim();
    return value;
  });
  const ancestryParams = $derived(params && source === "kit" && build ? { ...params, build } : params);
  const ancestryRun = $derived(runs.get(runKey("qc/ancestry", ancestryParams)));
  const completed = $derived([ancestryRun, ...lineageOptions.map((line) => runs.get(runKey(line.op, params)))]
    .map((run) => run?.state === "submitted" && run.job?.status === "succeeded" ? run.id : "").join(","));
  const history = useSavedResults(() => localPath(input) && source ? [input.trim()] : [],
    () => `${historyRevision}:${completed}`, () => installed);
  const lookup = $derived(history.forSource(input.trim()));
  const genome = $derived(selectableFiles.find((file) => file.path && ancestrySource(file.path) === "genome"));
  const assignment = $derived(selectableFiles.find((file) => file.path === input));
  const saved = $derived(resultFor(lookup, "qc/ancestry"));
  const metrics = $derived(installed ? saved?.result?.metrics : runResult(ancestryRun)?.metrics);
  const hasRegional = $derived(ancestryRows(metrics ?? {}, 12).length > 0);
  const rows = $derived(ancestryRows(metrics ?? {}, hasRegional ? level : 7));
  const sites = $derived(metrics?.ancestry_sites);
  const panel = $derived(metrics?.ancestry_reference_version);

  function setInput(path: string) {
    if (path === input) return;
    input = path;
    reference = "";
    build = "";
    level = 7;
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
  <header>
    <h1>{person ? `Ancestry and lineage for ${person.name}` : "Ancestry and lineage"}</h1>
    <p>Find direct paternal and maternal lines, and see how the genome compares with reference populations.</p>
  </header>
  <section class="guided-section" aria-label="Source file">
    <SourceField {person} bind:input={() => input, chooseInput} {accepts} assignedOnly={Boolean(person)}
      hint="Absolute path to a BAM, CRAM, VCF, BCF or DNA-test file" />
    {#if person}
      {#if !selectableFiles.length}<p>No ready genome or DNA-test file is assigned to this person.</p>{/if}
      <a href="#ancestry">{text.useDifferentFile}</a>
    {/if}
    {#if bcf || isVcf(input)}
      <p class="guided-note">Use a single-sample variant file here. For a multi-sample file, select the sample and a separate output folder in All tools.</p>
    {/if}
    <p class="guided-note">Each job saves to a new run folder under WGSEv6 beside the source. Use All tools to choose another location.</p>
    <details class="guided-more">
      <summary>More options</summary>
      <div class="guided-fields">
        <label>Reference FASTA <input type="text" bind:value={reference} placeholder="Automatic unless specified" spellcheck="false"></label>
        {#if source === "kit"}
          <label>Kit reference build <select bind:value={build}>
            <option value="">Detect from file</option><option value="hg19">GRCh37 (hg19)</option>
            <option value="hg38">GRCh38 (hg38)</option><option value="t2t">CHM13 (T2T)</option>
          </select></label>
        {/if}
      </div>
    </details>
  </section>
  {#if source === "kit"}
    <aside class="notice"><div><strong>From a kit, so less exact than from a genome</strong>
      <span>A kit reads fewer sites. This guide estimates proportions from a kit, not paternal or maternal haplogroups.</span>
      {#if genome?.path}
        <button type="button" class="guided-button" onclick={() => chooseInput(genome?.path ?? "")}>Use {genome.tag} for lineage</button>
      {/if}
    </div></aside>
  {/if}
  {#if localPath(input) && source && installed}
    {#if lookup.state === "checking"}<p class="guided-note" role="status">Looking for saved results for this source…</p>
    {:else if lookup.state === "unavailable"}
      <p class="guided-note">Saved results couldn’t be checked. <button class="guided-button" type="button" onclick={history.retry}>Check again</button></p>
    {/if}
  {/if}

    <section class="guided-section" aria-labelledby="guided-lineage">
      <h2 id="guided-lineage">Lineage</h2>
      <div class="sheet guided-lines">
        {#each lineageOptions as line (line.key)}
          {@const supported = supportsLineage(input, line.key)}
          {@const savedLine = supported ? resultFor(lookup, line.op) : undefined}
          {@const result = !supported ? undefined : installed ? savedLine?.result : runResult(runs.get(runKey(line.op, params)))}
          {@const haplogroup = result?.metrics?.haplogroup}
          {@const score = result?.metrics?.[line.score]}
          {@const marker = result?.metrics?.haplogroup_marker}
          {@const tree = reportedTree(result?.details)}
          <div>
            <h3>{line.title} <small>{line.description}</small></h3>
            {#if typeof haplogroup === "string"}
              <p class="guided-haplogroup">{haplogroup}</p>
              {#if result?.metrics?.synthetic_preview === true}<p>Synthetic preview result</p>{/if}
              {#if typeof score === "number" || typeof score === "string"}<p>Quality score: {score}</p>{/if}
              {#if typeof marker === "string" && marker}<p>Reported marker: <code>{marker}</code></p>{/if}
              {#if tree}<p>Tree: {tree}</p>{/if}
            {:else if source === "kit"}
              <p>Not available from this DNA-test file.</p>
            {:else if !source}
              <p>Choose a source to see lineage results.</p>
            {:else if !supported}
              <p>Use a BAM, CRAM or VCF to find this haplogroup.</p>
            {:else if lookup.state === "ready"}
              <p>No saved lineage result matches this source.</p>
            {:else}
              <p>No lineage result loaded for this source.</p>
            {/if}
            {#if savedLine}<a href={jobLink(savedLine.id)}>View saved lineage result</a>{/if}
            {#if supported}
              <GuidedRun op={line.op} {params} {runs} label={`Find ${line.key === "y" ? "Y-DNA" : "mtDNA"} haplogroup`} />
            {/if}
          </div>
        {/each}
      </div>
      <details class="guided-more">
        <summary>What’s a haplogroup?</summary>
        <p>A haplogroup is a branch of the human lineage tree defined by shared variants. It follows a single line of ancestors. Sharing a branch does not mean two people are closely related.</p>
      </details>
    </section>

    <section class="guided-section" aria-labelledby="guided-proportions">
      <div class="guided-flex">
        <h2 id="guided-proportions">Ancestry proportions</h2>
        {#if hasRegional}
          <div role="group" aria-label="Level of detail">
            <button type="button" aria-pressed={level === 7} onclick={() => { level = 7; }}>Continental</button>
            <button type="button" aria-pressed={level === 12} onclick={() => { level = 12; }}>Regional</button>
          </div>
        {/if}
      </div>
      <p><strong>Not an ethnicity.</strong> These are shares of reference populations. Many people carry several components.</p>
      {#if metrics?.synthetic_preview === true}<p>Synthetic preview result</p>{/if}
      {#if rows.length}
        <div class="sheet">
          <div class="ancestry-chart-pad"><AncestryBar {rows} /></div>
          <!-- svelte-ignore a11y_no_noninteractive_tabindex (Keyboard users can scroll a wide proportions table.) -->
          <div class="table-scroll" tabindex="0" role="region" aria-label="Ancestry proportions table">
            <table class="data-table guided-proportions">
              <thead><tr><th>Component</th><th>Share</th><th>95% interval</th></tr></thead>
              <tbody>{#each rows as row (row.label)}
                <tr><th scope="row">{row.label}</th><td>{percent.format(row.share)}</td><td>{row.interval.map((value) => percent.format(value)).join("–") || "Not reported"}</td></tr>
              {/each}</tbody>
            </table>
          </div>
        </div>
      {:else}
        <p>{metrics ? "No proportions reported at this level." : lookup.state === "ready"
          ? "No saved ancestry result matches this source." : "No ancestry result loaded for this source."}</p>
      {/if}
      {#if typeof sites === "number" || typeof panel === "string" || typeof panel === "number"}
        <p class="guided-note">
          {#if typeof sites === "number"}{sites.toLocaleString()} sites used.{/if}
          {#if typeof panel === "string" || typeof panel === "number"} Reference panel version: {panel}.{/if}
        </p>
      {/if}
      {#if saved}<a href={jobLink(saved.id)}>View saved ancestry result</a>{/if}
      <GuidedRun op="qc/ancestry" params={ancestryParams} {runs} label="Estimate ancestry proportions" />
    </section>
  <section class="guided-section" aria-labelledby="guided-ancestry-more">
    <h2 id="guided-ancestry-more">{person ? `More you can run for ${person.name}` : "More you can run"}</h2>
    <div class="sheet ancestry-next">
      {#if acceptsAlignment(input)}
        <a href={toolLink("y-str")}><span><strong>Y-STR markers</strong><small>Call repeat counts from aligned reads on the Y chromosome.</small></span><ChevronRight size={16} aria-hidden="true" /></a>
        <a href={toolLink("relatedness")}><span><strong>Relatedness</strong><small>Compare this alignment with other local samples.</small></span><ChevronRight size={16} aria-hidden="true" /></a>
      {/if}
      <a href="#learn/ancestry"><span><strong>Lineage, ancestry and relatives</strong><small>Learn what each result can tell you.</small></span><ChevronRight size={16} aria-hidden="true" /></a>
    </div>
  </section>
</article>
