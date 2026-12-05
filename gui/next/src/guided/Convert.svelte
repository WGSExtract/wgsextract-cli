<script lang="ts">
  import { untrack } from "svelte";
  import Segmented from "../components/Segmented.svelte";
  import type { Person } from "../library.ts";
  import { text } from "../strings.ts";
  import { fileIssue } from "../routes/library/model.ts";
  import {
    acceptsAlignment,
    alignmentKind,
    conversionChoices,
    conversions,
    convertRequest,
    outputParent,
    validPath,
    validPercent,
    type Conversion,
  } from "./convert.ts";
  import ConvertRun from "./ConvertRun.svelte";
  import ConversionVerification from "./ConversionVerification.svelte";
  import {
    conversionJobParams,
    isActive,
    makeJobId,
    runKey,
    type ConvertSubmission,
    type JobStatus,
  } from "./convert-jobs.ts";
  import { isWholeAlignmentConversion, keepFollowUpVisible, type FollowUp } from "./verification.ts";
  import { verificationText } from "./verification-copy.ts";
  import { jobLink } from "./operations.ts";
  import { outputName, resultFor, useSavedResults } from "./saved-results.svelte.ts";
  import { estimatedBytes, estimatedTime, usePreflight } from "./preflight.svelte.ts";
  import SourceField from "./SourceField.svelte";
  import "./guided.css";

  let {
    person,
    fileId,
    submissions,
    trackConversion,
    followUps,
    installed,
    historyRevision,
  }: {
    fileId?: string;
    installed: boolean;
    historyRevision: string;
    person?: Person;
    submissions: Map<string, ConvertSubmission>;
    trackConversion: (key: string, id: string, status?: JobStatus) => void;
    followUps: Map<string, FollowUp>;
  } = $props();
  const fieldId = $props.id();
  const sourceFiles = $derived(
    (person?.files ?? [])
      .filter((file) => file.status === "ready" && file.path && validPath(file.path) && acceptsAlignment(file.path))
      .sort((a, b) => Number(Boolean(fileIssue(a))) - Number(Boolean(fileIssue(b))))
  );
  const sourcePerson = $derived(person && { ...person, files: sourceFiles });
  let source = $state("");
  const assignedFile = $derived(sourceFiles.find((file) => file.path === source));
  const input = $derived(person ? (assignedFile?.path ?? "") : source);
  const kind = $derived(alignmentKind(input));

  let selected = $state<Conversion>();
  const choices = $derived(conversionChoices(input));
  const choice = $derived(choices.find((item) => item.op === selected) ?? choices[0]);
  const basic = $derived(choices.filter((item) => !["bam/to-ubam", "extract/bam-subset"].includes(item.op)));
  const advanced = $derived(choices.filter((item) => !basic.includes(item)));
  let referenceOverride = $state<{ input: string; path: string }>();
  const reference = $derived(referenceOverride?.input === input ? referenceOverride.path : "");
  let outdir = $state("");
  let version = $state("");
  const cramVersions = [
    { value: "", label: "Server default" },
    ...["2.1", "3.0", "3.1"].map((value) => ({ value, label: value })),
  ];
  let percent = $state<number | undefined>(10);
  let threadsText = $state("");
  const threads = $derived(threadsText === "" ? undefined : /^\d+$/.test(threadsText) ? Number(threadsText) : NaN);
  const params = $derived(requestFor(choice?.op));
  const heading = $derived(person && kind ? `Convert ${person.name}’s ${kind}` : text.convert);
  const outputHint = $derived(validPath(input) ? outputParent(input) : "");
  const submission = $derived(choice && submissions.get(runKey(input, choice.op)));
  const history = useSavedResults(
    () => (validPath(input) && kind ? [input] : []),
    () => historyRevision,
    () => installed
  );
  const lookup = $derived(history.forSource(input));
  const saved = $derived(choice && resultFor(lookup, choice.op));
  const otherFormats = $derived(
    choices.flatMap((format) => {
      const result = resultFor(lookup, format.op);
      return result && format.op !== choice?.op ? [{ result, label: format.label }] : [];
    })
  );
  const completedId = $derived(
    submission
      ? submission.state === "submitted" && submission.status === "succeeded"
        ? submission.id
        : undefined
      : saved?.id
  );
  let lastCompleted = $state<{ input: string; op: Conversion; id: string }>();
  const heldId = $derived(
    lastCompleted &&
      lastCompleted.input === source &&
      (!choice || choice.op === lastCompleted.op) &&
      keepFollowUpVisible(lastCompleted.id, followUps)
      ? lastCompleted.id
      : undefined
  );
  const followUpLocked = $derived(Boolean(heldId || (completedId && keepFollowUpVisible(completedId, followUps))));
  const verificationId = $derived(
    heldId ?? (choice && isWholeAlignmentConversion(choice.op) ? completedId : undefined)
  );
  let nextId = $state(makeJobId());
  const preflightLocked = $derived(
    followUpLocked ||
      submission?.state === "pending" ||
      submission?.state === "uncertain" ||
      (submission?.state === "submitted" && isActive(submission.status))
  );
  const checks = new Map(
    conversions.map(({ op }) => [
      op,
      usePreflight(
        () => op,
        () => {
          if (!installed && !__WGSE_MOCK_GUIDED__) return;
          if (choice?.op === op ? preflightLocked : !basic.some((item) => item.op === op)) return;
          const request = requestFor(op);
          if (request) return conversionJobParams(op, request, nextId);
        }
      ),
    ])
  );
  const preflight = $derived(choice && checks.get(choice.op));

  function requestFor(op?: Conversion) {
    return convertRequest({ input, op, reference, outdir, version, percent, threads });
  }

  function chooseSource(path: string) {
    source = path;
    selected = undefined;
    referenceOverride = undefined;
    const file = sourceFiles.find((item) => item.path === path);
    if (person && file) location.hash = `convert/${encodeURIComponent(person.id)}/${encodeURIComponent(file.id)}`;
  }

  function toolLink(slug: string) {
    return person && assignedFile
      ? `#tools/${slug}?${new URLSearchParams({ person: person.id, file: assignedFile.id })}`
      : `#tools/${slug}`;
  }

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

<article class="guided guided-task convert">
  <header class="heading">
    <div>
      <h1>{heading}</h1>
      <p>Make a new file from your reads in another format. Converting keeps the original.</p>
      <p class="convert-tool-links">
        <a href={toolLink("convert-format")}>All conversion options</a> ·
        <a href={toolLink("sort-index")}>Sort or index without converting</a>
      </p>
    </div>
  </header>

  <section aria-label="Source file">
    {#if person && !sourceFiles.length}
      <p>There’s no ready BAM or CRAM assigned to this person.</p>
    {/if}
    <SourceField
      person={sourcePerson}
      bind:input={() => input, chooseSource}
      accepts={acceptsAlignment}
      label="From"
      hint="Absolute path to a BAM or CRAM"
      manualHref="#convert"
    />
  </section>

  {#snippet formatRow(item: (typeof choices)[number], group: "main" | "advanced")}
    {@const check = checks.get(item.op)?.current}
    {@const estimate = check?.state === "checked" ? check.estimate : undefined}
    {@const output = estimatedBytes(estimate?.output_bytes)}
    {@const time = estimatedTime(estimate?.wall_time_class)}
    <label class="guided-choice">
      <input
        type="radio"
        name={`${fieldId}-${group}`}
        value={item.op}
        checked={item.op === choice?.op}
        onchange={() => {
          selected = item.op;
        }}
      />
      <span class="choice-copy">
        <strong>{item.op === "bam/sort" ? "BAM" : item.label}</strong><small>{item.detail}</small>
      </span>
      {#if group === "main" || item.op === choice?.op}
        <small class="choice-meta">
          {output === "Unknown" ? "Unknown size" : output}<br />{time === "Unknown" ? "Unknown time" : time}
        </small>
      {:else}
        <small class="choice-meta">Select to estimate</small>
      {/if}
    </label>
  {/snippet}

  {#if choice && validPath(input)}
    <fieldset>
      <legend>Convert to</legend>
      <div class="sheet guided-choices">
        {#each basic as item (item.op)}{@render formatRow(item, "main")}{/each}
      </div>
      <p class="guided-note">Need a VCF? <a href={toolLink("call-variants")}>Call variants</a> instead.</p>
    </fieldset>

    <details class="guided-more">
      <summary>What changes when you convert?</summary>
      <p>
        CRAM stores aligned reads more compactly and requires the exact reference to open. FASTQ keeps sequence and
        quality, not map positions or read groups. It writes matched mates and a separate file for unpaired reads; reads
        marked as paired whose mate is missing are left out.
      </p>
      <p>
        Unaligned BAM keeps read groups but removes alignments. Converting doesn’t change the genome build. To move to
        another build, realign instead.
      </p>
    </details>

    <section aria-labelledby={`${fieldId}-original`}>
      <h2 id={`${fieldId}-original`}>The original {kind} afterwards</h2>
      <div class="sheet sheet-rows convert-original">
        <div class="sheet-row">
          <div class="sheet-row-main">
            <strong>{verificationText.keep}</strong><small>You’ll have both files.</small>
          </div>
          <small>Default</small>
        </div>
        <div class="sheet-row">
          <div class="sheet-row-main">
            {#if isWholeAlignmentConversion(choice.op)}
              <strong>Check the new file before moving the original</strong>
              <small>
                After saving, verify the reads. Only then can you choose to move the original to the recovery folder.
                This doesn’t free space.
              </small>
            {:else}
              <small>{verificationText.ineligible[choice.op]}</small>
            {/if}
          </div>
          {#if isWholeAlignmentConversion(choice.op)}<small>After conversion</small>{/if}
        </div>
      </div>
    </section>

    <details class="guided-more">
      <summary>More options{!basic.includes(choice) ? ` · ${choice.label} selected` : ""}</summary>
      <div class="guided-fields">
        <fieldset>
          <legend class="visually-hidden">Advanced formats</legend>
          <div class="sheet guided-choices">
            {#each advanced as item (item.op)}{@render formatRow(item, "advanced")}{/each}
          </div>
        </fieldset>
        {#if choice.op === "extract/bam-subset"}
          <label>
            Reads to keep (%)
            <input
              type="number"
              min="0.01"
              max="99.99"
              step="any"
              bind:value={percent}
              aria-describedby={`${fieldId}-percent-hint`}
              aria-invalid={!validPercent(percent)}
            />
          </label>
          <small id={`${fieldId}-percent-hint`}>Enter 0.01 to 99.99. The number of reads kept will vary.</small>
        {/if}
        <label>
          Reference
          <input
            type="text"
            value={reference}
            placeholder="Use the server’s reference"
            spellcheck="false"
            aria-invalid={Boolean(reference && !validPath(reference))}
            oninput={(event) => {
              referenceOverride = { input, path: event.currentTarget.value };
            }}
          />
        </label>
        <p class="guided-note">
          An absolute path to the exact reference FASTA or its library folder. Nothing is downloaded by this task.
        </p>
        {#if choice.op === "bam/to-cram"}
          <div class="guided-segment">
            <span>CRAM version</span>
            <Segmented
              label="CRAM version"
              options={cramVersions}
              value={version}
              change={(next: string) => {
                version = next;
              }}
            />
          </div>
        {/if}
        <label>
          Threads
          <input
            type="text"
            inputmode="numeric"
            bind:value={threadsText}
            placeholder="Server default"
            aria-invalid={threads !== undefined && (!Number.isSafeInteger(threads) || threads < 1)}
          />
        </label>
        <label>
          Save under
          <input
            type="text"
            bind:value={outdir}
            placeholder={outputHint}
            spellcheck="false"
            aria-invalid={Boolean(outdir && !validPath(outdir))}
          />
        </label>
        <p class="guided-note">
          Each run gets its own folder under this absolute path. Leave blank for WGSEv6 beside the source.
        </p>
      </div>
    </details>
  {/if}

  {#if choice && validPath(input)}
    <details class="guided-more" open={Boolean(saved)}>
      <summary>Saved conversions</summary>
      <section class="guided-output" aria-labelledby={`${fieldId}-saved`}>
        <h2 id={`${fieldId}-saved`}>Saved conversion · {choice.label}</h2>
        {#if saved}
          <p><a href={jobLink(saved.id)}>View saved result</a></p>
          <ul>
            {#each saved.result?.outputs ?? [] as file (file.path)}<li><bdi>{outputName(file.path)}</bdi></li>{/each}
          </ul>
        {:else if lookup.state === "checking"}
          <p role="status">Looking for a saved conversion…</p>
        {:else if lookup.state === "unavailable"}
          <p>Saved conversions couldn’t be checked.</p>
          {#if installed}<button class="ui-button" type="button" onclick={() => history.retry()}>
              Check saved conversions again
            </button>{/if}
        {:else}
          <p>No saved {choice.label} conversion matches this source.</p>
        {/if}
        {#if otherFormats.length}
          <p>Other saved formats</p>
          <ul>
            {#each otherFormats as { result, label } (result.id)}<li>
                <a href={jobLink(result.id)}>{label} result</a>
              </li>{/each}
          </ul>
        {/if}
      </section>
    </details>
  {/if}
  {#if verificationId}
    {#key verificationId}
      <ConversionVerification conversionId={verificationId} {followUps} />
    {/key}
  {/if}
  {#if choice && validPath(input) && preflight}
    {#key JSON.stringify([input, choice.op])}
      <ConvertRun
        {input}
        op={choice.op}
        format={choice.op === "bam/sort" ? "BAM" : choice.label}
        {params}
        {submissions}
        {trackConversion}
        {followUpLocked}
        {preflight}
        {nextId}
        rotateId={() => {
          nextId = makeJobId();
        }}
      />
    {/key}
  {/if}
</article>

<style>
  .convert-original small {
    display: block;
  }
  .convert-original .sheet-row {
    padding-block: 13px;
  }
  .convert-original .sheet-row:first-child {
    background: var(--guided-selection);
    border-start-start-radius: inherit;
    border-start-end-radius: inherit;
  }
  .convert-tool-links {
    font-size: 13px;
  }
  .guided-fields input[type="text"] {
    flex-grow: 0.6;
  }
  .guided-fields p {
    margin: 0 0 6px;
  }
  .convert input[aria-invalid="true"] {
    border-color: var(--c-warn-border);
  }
</style>
