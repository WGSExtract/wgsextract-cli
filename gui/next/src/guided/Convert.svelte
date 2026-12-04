<script lang="ts">
  import { untrack } from "svelte";
  import Segmented from "../components/Segmented.svelte";
  import type { Person } from "../library.ts";
  import { text } from "../strings.ts";
  import {
    acceptsAlignment, alignmentKind, conversionChoices, convertRequest, outputParent,
    validPath, validPercent, type Conversion,
  } from "./convert.ts";
  import ConvertRun from "./ConvertRun.svelte";
  import ConversionVerification from "./ConversionVerification.svelte";
  import { runKey, type ConvertSubmission, type JobStatus } from "./convert-jobs.ts";
  import { isWholeAlignmentConversion, keepFollowUpVisible, type FollowUp } from "./verification.ts";
  import { verificationText } from "./verification-copy.ts";
  import { jobLink } from "./operations.ts";
  import { outputName, resultFor, useSavedResults } from "./saved-results.svelte.ts";
  import "./guided.css";

  let { person, fileId, submissions, trackConversion, followUps, installed, historyRevision }: {
    fileId?: string; installed: boolean; historyRevision: string;
    person?: Person; submissions: Map<string, ConvertSubmission>;
    trackConversion: (key: string, id: string, status?: JobStatus) => void;
    followUps: Map<string, FollowUp>;
  } = $props();
  const fieldId = $props.id();
  const sourceFiles = $derived((person?.files ?? []).filter((file) =>
    file.status === "ready" && file.path && validPath(file.path) && acceptsAlignment(file.path)));
  let source = $state("");
  const assignedFile = $derived(sourceFiles.find((file) => file.path === source));
  const input = $derived(person ? assignedFile?.path ?? "" : source);
  const kind = $derived(alignmentKind(input));

  let selected = $state<Conversion>();
  const choices = $derived(conversionChoices(input));
  const choice = $derived(choices.find((item) => item.op === selected) ?? choices[0]);
  let referenceOverride = $state<{ input: string; path: string }>();
  const reference = $derived(referenceOverride?.input === input ? referenceOverride.path : "");
  let outdir = $state("");
  let version = $state("");
  const cramVersions = [
    { value: "", label: "Server default" }, ...["2.1", "3.0", "3.1"].map((value) => ({ value, label: value })),
  ];
  let percent = $state<number | undefined>(10);
  let threadsText = $state("");
  const threads = $derived(threadsText === "" ? undefined : /^\d+$/.test(threadsText) ? Number(threadsText) : NaN);
  const params = $derived(convertRequest({ input, op: choice?.op, reference, outdir, version, percent, threads }));
  const heading = $derived(person && kind ? `Convert ${person.name}’s ${kind}` : text.convert);
  const outputHint = $derived(validPath(input) ? outputParent(input) : "");
  const submission = $derived(choice && submissions.get(runKey(input, choice.op)));
  const history = useSavedResults(() => validPath(input) && kind ? [input] : [], () => historyRevision, () => installed);
  const lookup = $derived(history.forSource(input));
  const saved = $derived(choice && resultFor(lookup, choice.op));
  const otherFormats = $derived(choices.flatMap((format) => {
    const result = resultFor(lookup, format.op);
    return result && format.op !== choice?.op ? [{ result, label: format.label }] : [];
  }));
  const completedId = $derived(submission
    ? submission.state === "submitted" && submission.status === "succeeded" ? submission.id : undefined
    : saved?.id);
  let lastCompleted = $state<{ input: string; op: Conversion; id: string }>();
  const heldId = $derived(lastCompleted && lastCompleted.input === source && (!choice || choice.op === lastCompleted.op)
    && keepFollowUpVisible(lastCompleted.id, followUps) ? lastCompleted.id : undefined);
  const followUpLocked = $derived(Boolean(heldId || (completedId && keepFollowUpVisible(completedId, followUps))));
  const verificationId = $derived(heldId ?? (choice && isWholeAlignmentConversion(choice.op) ? completedId : undefined));

  $effect(() => {
    const first = (fileId ? sourceFiles.find((file) => encodeURIComponent(file.id) === fileId) : sourceFiles[0])?.path;
    if (first && !untrack(() => source)) source = first;
  });
  $effect(() => {
    if (completedId && choice && isWholeAlignmentConversion(choice.op)) {
      lastCompleted = { input, op: choice.op, id: completedId };
    }
  });
</script>

<article class="guided convert">
  <header>
    <h1>{heading}</h1>
    <p>Make a new file from your reads in another format, or keep a subset in a separate file. Converting does not move the original.</p>
  </header>

  <section class="convert-source" aria-label="Source file">
    {#if person && !sourceFiles.length}
      <p>There’s no ready BAM or CRAM assigned to this person.</p>
    {:else if person}
      <label class="convert-path">From
        <select value={input} onchange={(event) => {
          source = event.currentTarget.value;
          referenceOverride = undefined;
          const file = sourceFiles.find((item) => item.path === source);
          if (file) location.hash = `convert/${encodeURIComponent(person.id)}/${encodeURIComponent(file.id)}`;
        }}>
          {#if !assignedFile}<option value="" disabled>Choose an assigned file</option>{/if}
          {#each sourceFiles as file (file.id)}
            <option value={file.path}>{file.tag} · {file.name}</option>
          {/each}
        </select>
      </label>
      {#if assignedFile?.build || assignedFile?.ref}
        <p class="guided-note">{[assignedFile.build, assignedFile.ref].filter(Boolean).join(" · ")}</p>
      {/if}
    {:else}
      <label class="convert-path">From
        <input type="text" bind:value={source} placeholder="/path/to/sample.bam" spellcheck="false" autocomplete="off"
          aria-describedby={`${fieldId}-source-hint`} aria-invalid={Boolean(input && (!kind || !validPath(input)))}
          oninput={() => { referenceOverride = undefined; }}>
      </label>
      <p class="guided-note" id={`${fieldId}-source-hint`}>Enter the absolute path to a local BAM or CRAM.</p>
    {/if}
    {#if person}<a class="back" href="#convert">Use a different file</a>{/if}
  </section>

  {#if choice && validPath(input)}
    <fieldset>
      <legend>Convert to</legend>
      <div class="sheet guided-choices">
        {#each choices as item (item.op)}
          <label class="guided-choice">
            <input type="radio" name="conversion" value={item.op} checked={item.op === choice.op} onchange={() => { selected = item.op; }}>
            <strong>{item.label}</strong><small>{item.detail}</small>
          </label>
        {/each}
      </div>
    </fieldset>

    {#if choice.op === "extract/bam-subset"}
      <div class="convert-subset">
        <label>Reads to keep (%)
          <input type="number" min="0.01" max="99.99" step="any" bind:value={percent}
            aria-describedby={`${fieldId}-percent-hint`} aria-invalid={!validPercent(percent)}>
        </label>
        <small id={`${fieldId}-percent-hint`}>Enter 0.01 to 99.99. The number of reads kept will vary.</small>
      </div>
    {/if}

    <details class="guided-more">
      <summary>What changes when you convert?</summary>
      <p>CRAM stores aligned reads more compactly and requires the exact reference to open. FASTQ keeps sequence and quality, not map positions or read groups. It writes matched mates and a separate file for unpaired reads; reads marked as paired whose mate is missing are left out.</p>
      <p>Unaligned BAM keeps read groups but removes alignments. Converting doesn’t change the genome build. To move to another build, realign instead.</p>
    </details>

    <section aria-labelledby={`${fieldId}-original`}>
      <h2 id={`${fieldId}-original`}>The original {kind} afterwards</h2>
      <div class="sheet convert-original">
        <strong>{verificationText.keep}</strong>
        <p>{verificationText.ineligible[choice.op] ?? verificationText.keepBoth}</p>
      </div>
    </section>

    <details class="guided-more">
      <summary>More options</summary>
      <div class="guided-fields">
        <label>Reference
          <input type="text" value={reference} placeholder="Use the server’s reference"
            spellcheck="false" aria-invalid={Boolean(reference && !validPath(reference))}
            oninput={(event) => { referenceOverride = { input, path: event.currentTarget.value }; }}>
        </label>
        <p class="guided-note">An absolute path to the exact reference FASTA or its library folder. Nothing is downloaded by this task.</p>
        {#if choice.op === "bam/to-cram"}
          <div class="guided-segment">
            <span>CRAM version</span>
            <Segmented label="CRAM version" options={cramVersions} value={version} change={(next) => { version = next; }} />
          </div>
        {/if}
        <label>Threads
          <input type="text" inputmode="numeric" bind:value={threadsText} placeholder="Server default"
            aria-invalid={threads !== undefined && (!Number.isSafeInteger(threads) || threads < 1)}>
        </label>
        <label>Save under
          <input type="text" bind:value={outdir} placeholder={outputHint} spellcheck="false"
            aria-invalid={Boolean(outdir && !validPath(outdir))}>
        </label>
        <p class="guided-note">Each run gets its own folder under this absolute path. Leave blank for WGSEv6 beside the source.</p>
      </div>
    </details>
  {/if}

  {#if choice && validPath(input)}
    {#key JSON.stringify([input, choice.op])}
      <ConvertRun {input} op={choice.op} {params} {submissions} {trackConversion} {followUpLocked} />
    {/key}
    <section class="guided-output" aria-labelledby={`${fieldId}-saved`}>
      <h2 id={`${fieldId}-saved`}>Saved conversion · {choice.label}</h2>
      {#if saved}
        <p><a href={jobLink(saved.id)}>View saved result</a></p>
        <ul>{#each saved.result?.outputs ?? [] as file (file.path)}<li><bdi>{outputName(file.path)}</bdi></li>{/each}</ul>
      {:else if lookup.state === "checking"}
        <p role="status">Looking for a saved conversion…</p>
      {:else if lookup.state === "unavailable"}
        <p>Saved conversions couldn’t be checked.</p>
        {#if installed}<button class="guided-button" type="button" onclick={history.retry}>Check saved conversions again</button>{/if}
      {:else}
        <p>No saved {choice.label} conversion matches this source.</p>
      {/if}
      {#if otherFormats.length}
        <p>Other saved formats</p>
        <ul>{#each otherFormats as { result, label } (result.id)}<li><a href={jobLink(result.id)}>{label} result</a></li>{/each}</ul>
      {/if}
    </section>
  {/if}
  {#if verificationId}
    {#key verificationId}
      <ConversionVerification conversionId={verificationId} {followUps} />
    {/key}
  {/if}
</article>

<style>
  .convert { display: grid; gap: 14px; max-width: 760px; margin-inline: auto; }
  header p { margin: 6px 0 0; }
  .convert-source { border-top: 1px solid var(--c-border); padding-top: 10px; }
  .convert-source p { margin-block: 4px; }
  .convert-source .back { margin: 6px 0 0; }
  .convert-path, .convert-subset label { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 14px; }
  .convert-subset small { display: block; margin-top: 4px; }
  .guided-choice { min-height: 43px; }
  .guided-choice:has(input:checked) { background: var(--c-surface-2); }
  .convert-original { padding: 8px 12px; }
  .convert-original p { margin: 2px 0 0; font-size: 13px; }
  .guided-fields input[type="text"] { flex-grow: 0.6; }
  .guided-fields p { margin: 0 0 6px; }
  .convert input[aria-invalid="true"] { border-color: var(--c-warn-border); }
</style>
