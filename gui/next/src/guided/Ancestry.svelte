<script lang="ts">
  import { untrack } from "svelte";
  import type { Person } from "../library.ts";
  import { text } from "../strings.ts";
  import { ancestryRows, ancestrySource, isVcf, percent } from "./ancestry.ts";
  import { jobMetrics, runKey, type AncestryRun } from "./ancestry-jobs.ts";
  import GuidedRun from "./GuidedRun.svelte";
  import SourceField from "./SourceField.svelte";
  import { localPath, type Parameters } from "./operations.ts";
  import "./guided.css";
  import "./ancestry.css";

  let { person, runs }: { person?: Person; runs: Map<string, AncestryRun> } = $props();
  const lines = [
    { key: "y", op: "lineage/y-haplogroup", title: "Paternal line", description: "Y-DNA, father to son", score: "qc_score" },
    { key: "mt", op: "lineage/mt-haplogroup", title: "Maternal line", description: "mtDNA, mother to children", score: "haplogroup_quality" },
  ];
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
  const metrics = $derived(jobMetrics(runs.get(runKey("qc/ancestry", ancestryParams))));
  const hasRegional = $derived(source === "genome" && ancestryRows(metrics ?? {}, 12).length > 0);
  const rows = $derived(ancestryRows(metrics ?? {}, hasRegional ? level : 7));

  function setInput(path: string) {
    if (path === input) return;
    input = path;
    reference = "";
    build = "";
    level = 7;
  }

  $effect(() => {
    const files = selectableFiles;
    untrack(() => {
      if (person && !files.some((file) => file.path === input)) setInput(files[0]?.path ?? "");
    });
  });
</script>

<article class="guided guided-ancestry">
  <header>
    {#if person}<a class="back" href={`#person/${encodeURIComponent(person.id)}`}>{person.name}</a>{/if}
    <h1>{person ? `Ancestry and lineage for ${person.name}` : "Ancestry and lineage"}</h1>
    <p>Find direct paternal and maternal lines, and see how the genome compares with reference populations.</p>
  </header>
  <section class="guided-section" aria-label="Source file">
    <SourceField {person} bind:input={() => input, setInput} {accepts} assignedOnly={Boolean(person)}
      hint="Absolute path to a BAM, CRAM, VCF or DNA-test file" />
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
      <span>A kit reads fewer sites. The lineage tools on this server need a BAM, CRAM or VCF.</span></div></aside>
  {/if}

    <section class="guided-section" aria-labelledby="guided-lineage">
      <h2 id="guided-lineage">Lineage</h2>
      <div class="sheet guided-lines">
        {#each lines as line (line.key)}
          {@const supported = source !== "kit" && !(bcf && line.key === "mt")}
          {@const result = supported ? jobMetrics(runs.get(runKey(line.op, params))) : undefined}
          {@const haplogroup = result?.haplogroup}
          {@const score = result?.[line.score]}
          <div>
            <h3>{line.title} <small>{line.description}</small></h3>
            {#if typeof haplogroup === "string"}
              <p class="guided-haplogroup">{haplogroup}</p>
              {#if result?.synthetic_preview === true}<p>Synthetic preview result</p>{/if}
              {#if typeof score === "number"}<p>Quality score: {score}</p>{/if}
            {:else if source === "kit"}
              <p>Not available from this DNA-test file.</p>
            {:else if !supported}
              <p>Use a BAM, CRAM or VCF to find this haplogroup.</p>
            {:else}
              <p>No lineage result loaded for this source.</p>
            {/if}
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
          <div class="ancestry-chart" aria-hidden="true">
            {#each rows as row (row.label)}
              {#if row.share > 0}<span style:flex-grow={row.share}></span>{/if}
            {/each}
          </div>
          <table class="guided-proportions">
            <thead><tr><th>Component</th><th>Share</th><th>95% interval</th></tr></thead>
            <tbody>{#each rows as row (row.label)}
              <tr><th scope="row">{row.label}</th><td>{percent.format(row.share)}</td><td>{row.interval.map((value) => percent.format(value)).join("–") || "Not reported"}</td></tr>
            {/each}</tbody>
          </table>
        </div>
      {:else}
        <p>{metrics ? "No proportions reported at this level." : "No ancestry result loaded for this source."}</p>
      {/if}
      <GuidedRun op="qc/ancestry" params={ancestryParams} {runs} label="Estimate ancestry proportions" />
    </section>
</article>
