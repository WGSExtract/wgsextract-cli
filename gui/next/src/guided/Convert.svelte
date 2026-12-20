<script lang="ts">
  import HelpButton from "../components/HelpButton.svelte";
  import { message } from "../locale.ts";
  import { untrack } from "svelte";
  import Segmented from "../components/Segmented.svelte";
  import type { Person } from "../library.ts";
  import { text } from "../strings.ts";
  import { fileIssue } from "../routes/library/model.ts";
  import {
    acceptsConversionSource,
    acceptsFastq,
    alignmentKind,
    conversionChoices,
    conversions,
    convertRequest,
    validPath,
    validPercent,
    type ConversionId,
    type ConversionItem,
  } from "./convert.ts";
  import { inactiveFields } from "../tools/recipe-modes.ts";
  import ConvertRun from "./ConvertRun.svelte";
  import ConversionVerification from "./ConversionVerification.svelte";
  import {
    conversionJobParams,
    isActive,
    makeJobId,
    runKey,
    type ConvertSubmission,
    type TrackConversion,
  } from "./convert-jobs.ts";
  import {
    isScopedConversion,
    isWholeAlignmentConversion,
    keepFollowUpVisible,
    type FollowUp,
  } from "./verification.ts";
  import { verificationText } from "./verification-copy.ts";
  import { jobLink } from "./operations.ts";
  import { taskHref, toolTaskHref } from "../tasks/routes.ts";
  import { navigate } from "../router.ts";
  import { outputName, resultFor, useSavedResults } from "./saved-results.svelte.ts";
  import { estimatedBytes, estimatedTime, usePreflight } from "./preflight.svelte.ts";
  import type { TaskHeading } from "../tasks/guided-state.ts";
  import type { Draft } from "../tools/schema.ts";
  import AllOptions from "./AllOptions.svelte";
  import GuidedOptionFields from "./GuidedOptionFields.svelte";
  import { useGuidedOptions } from "./guided-options.svelte.ts";
  import { conversionControls } from "./guided-options.ts";
  import SourceField from "./SourceField.svelte";
  import "./guided.css";

  let {
    header,
    person,
    fileId,
    submissions,
    trackConversion,
    followUps,
    installed,
    historyRevision,
  }: {
    header: TaskHeading;
    fileId?: string;
    installed: boolean;
    historyRevision: string;
    person?: Person;
    submissions: Map<string, ConvertSubmission>;
    trackConversion: TrackConversion;
    followUps: Map<string, FollowUp>;
  } = $props();
  const fieldId = $props.id();
  const sourceFiles = $derived(
    (person?.files ?? [])
      .filter(
        (file) => file.status === "ready" && file.path && validPath(file.path) && acceptsConversionSource(file.path)
      )
      .sort((a, b) => Number(Boolean(fileIssue(a))) - Number(Boolean(fileIssue(b))))
  );
  const sourcePerson = $derived(person && { ...person, files: sourceFiles });
  let source = $state("");
  const assignedFile = $derived(sourceFiles.find((file) => file.path === source));
  const input = $derived(person ? (assignedFile?.path ?? "") : source);
  const kind = $derived(alignmentKind(input));
  const fastq = $derived(acceptsFastq(input));

  let selected = $state<ConversionId>();
  const choices = $derived(conversionChoices(input));
  const choice = $derived(choices.find((item) => item.id === selected) ?? choices[0]);
  const basic = $derived(choices.filter((item) => !["ubam", "subset"].includes(item.id)));
  const advanced = $derived(choices.filter((item) => !basic.includes(item)));
  let referenceOverride = $state<{ input: string; path: string }>();
  const reference = $derived(referenceOverride?.input === input ? referenceOverride.path : "");
  let outdir = $state("");
  let version = $state("");
  const cramVersions = $derived([
    { value: "", label: message("next.ui.guided.convert.server-default") },
    ...["2.1", "3.0", "3.1"].map((value) => ({ value, label: value })),
  ]);
  let percent = $state<number | undefined>(10);
  let threadsText = $state("");
  const threads = $derived(threadsText === "" ? undefined : /^\d+$/.test(threadsText) ? Number(threadsText) : NaN);
  let optionsOpen = $state(false);
  let drafts = $state<Partial<Record<ConversionId, Record<string, Draft>>>>({});
  const optionChoice = $derived(choice ?? conversions[0]);
  const advancedByChoice = new Map(
    conversions.map((item) => [
      item.id,
      useGuidedOptions({
        op: item.op,
        slug: item.op === "reads/sort" ? "sort-index" : item.op === "reads/subset" ? "read-subset" : "convert-format",
        mode: item.to,
        enabled: () => optionsOpen && optionChoice.id === item.id,
        curated: () => conversionControls(item.op, item.to),
        drafts: () => drafts[item.id] ?? {},
        visible: (name) => {
          if (item.to && inactiveFields(item.op, { to: item.to }).includes(name)) return false;
          return item.id !== "ubam" || name !== "r2" || fastq;
        },
      }),
    ])
  );
  const advancedOptions = $derived(advancedByChoice.get(optionChoice.id));
  const params = $derived(requestFor(choice));
  const heading = $derived(
    person && kind ? message("next.guided.convert.personTitle", { person: person.name, kind }) : text.convert
  );
  const submission = $derived(choice && submissions.get(runKey(input, choice.id)));
  const history = useSavedResults(
    () => (validPath(input) && (kind || fastq) ? [input] : []),
    () => historyRevision,
    () => installed
  );
  const lookup = $derived(history.forSource(input));
  const saved = $derived(choice && resultFor(lookup, choice.op, choice.to));
  const otherFormats = $derived(
    choices.flatMap((format) => {
      const result = resultFor(lookup, format.op, format.to);
      return result && format.id !== choice?.id ? [{ result, label: format.label }] : [];
    })
  );
  const completedId = $derived(
    submission
      ? submission.state === "submitted" && submission.status === "succeeded"
        ? submission.id
        : undefined
      : saved?.id
  );
  const scoped = $derived(
    submission?.state === "submitted"
      ? submission.scoped
      : isScopedConversion(saved?.params ?? saved?.result?.provenance?.params)
  );
  let lastCompleted = $state<{ input: string; id: ConversionId; jobId: string }>();
  const heldId = $derived(
    lastCompleted &&
      lastCompleted.input === source &&
      (!choice || choice.id === lastCompleted.id) &&
      keepFollowUpVisible(lastCompleted.jobId, followUps)
      ? lastCompleted.jobId
      : undefined
  );
  const followUpLocked = $derived(Boolean(heldId || (completedId && keepFollowUpVisible(completedId, followUps))));
  const verificationId = $derived(
    heldId ?? (choice && isWholeAlignmentConversion(choice.op, scoped, choice.to) ? completedId : undefined)
  );
  let nextId = $state(makeJobId());
  const preflightLocked = $derived(
    followUpLocked ||
      submission?.state === "pending" ||
      submission?.state === "uncertain" ||
      (submission?.state === "submitted" && isActive(submission.status))
  );
  const checks = new Map(
    conversions.map((item) => [
      item.id,
      usePreflight(
        () => item.op,
        () => {
          if (!installed && !__WGSE_MOCK_GUIDED__) return;
          if (choice?.id === item.id ? preflightLocked : !basic.some((entry) => entry.id === item.id)) return;
          const request = requestFor(item);
          if (request) return conversionJobParams(item.op, request, nextId);
        },
        () => nextId
      ),
    ])
  );
  const preflight = $derived(choice && checks.get(choice.id));

  function requestFor(target?: ConversionItem) {
    const request = convertRequest({ input, choice: target, reference, outdir, version, percent, threads });
    return target ? advancedByChoice.get(target.id)?.extend(request) : undefined;
  }

  function chooseSource(path: string) {
    source = path;
    selected = undefined;
    referenceOverride = undefined;
    if (drafts.ubam) delete drafts.ubam.r2;
    const file = sourceFiles.find((item) => item.path === path);
    if (person && file) navigate(taskHref("convert", { person, file }));
  }

  function toolLink(slug: string) {
    return toolTaskHref(slug, person && assignedFile ? { person, file: assignedFile } : undefined);
  }

  $effect(() => {
    const first = (fileId ? sourceFiles.find((file) => file.id === fileId) : sourceFiles[0])?.path;
    if (first && !untrack(() => source)) source = first;
  });
  $effect(() => {
    if (completedId && choice && isWholeAlignmentConversion(choice.op, scoped, choice.to)) {
      lastCompleted = { input, id: choice.id, jobId: completedId };
    }
  });
</script>

<article class="guided guided-task convert">
  {#snippet actions()}
    <p>
      <a class="ui-button" data-size="small" href={toolLink("sort-index")}>
        {message("next.ui.guided.convert.sort-or-index-without-converting")}
      </a>
    </p>
  {/snippet}
  {@render header(heading, message("next.ui.guided.convert.make-a-new-file-from-your"), actions)}

  <SourceField
    regionLabel={message("next.ui.guided.convert.source-file")}
    unavailable={person && !sourceFiles.length ? message("next.ui.guided.convert.there-s-no-ready-bam-or") : undefined}
    person={sourcePerson}
    bind:input={() => input, chooseSource}
    accepts={acceptsConversionSource}
    label={message("next.ui.guided.convert.from")}
    hint={message("next.ui.guided.convert.absolute-path-to-a-bam-or")}
    manualHref={taskHref("convert")}
  />

  {#snippet formatRow(item: (typeof choices)[number], group: "main" | "advanced")}
    {@const check = checks.get(item.id)?.current}
    {@const estimate = check?.state === "checked" ? check.estimate : undefined}
    {@const parts = [estimatedBytes(estimate?.output_bytes), estimatedTime(estimate?.wall_time_class)].filter(
      (value): value is string => Boolean(value)
    )}
    <label class="guided-choice">
      <input
        type="radio"
        name={`${fieldId}-${group}`}
        value={item.id}
        checked={item.id === choice?.id}
        onchange={() => {
          selected = item.id;
        }}
      />
      <span class="choice-copy">
        <strong>{item.id === "sort" ? message("next.ui.guided.convert.bam") : item.label}</strong><small>
          {item.detail}
        </small>
      </span>
      {#if (group === "main" || item.id === choice?.id) && parts.length}
        <small class="choice-meta">
          {#each parts as part, index (part)}{#if index > 0}<br />{/if}{part}{/each}
        </small>
      {/if}
    </label>
  {/snippet}

  {#if choice && validPath(input)}
    {#if basic.length}<fieldset>
        <legend>{message("next.ui.guided.convert.convert-to")}</legend>
        <div class="sheet guided-choices">
          {#each basic as item (item.id)}{@render formatRow(item, "main")}{/each}
        </div>
        <p class="guided-note">
          {message("next.ui.guided.convert.need-a-vcf")}
          <a href={toolLink("call-variants")}>{message("next.ui.guided.convert.call-variants")}</a>
          {message("next.ui.guided.convert.instead")}
        </p>
      </fieldset>{/if}

    <HelpButton showLabel label={message("next.ui.guided.convert.what-changes-when-you-convert")}>
      <p>
        {message("next.ui.guided.convert.cram-stores-aligned-reads-more-compactly")}
      </p>
      <p>
        {message("next.ui.guided.convert.unaligned-bam-keeps-read-groups-but")}
      </p>
    </HelpButton>

    <section aria-labelledby={`${fieldId}-original`}>
      <h2 id={`${fieldId}-original`}>
        {message("next.ui.guided.convert.the-original")}
        {kind ?? "FASTQ"}
        {message("next.ui.guided.convert.afterwards")}
      </h2>
      <div class="sheet sheet-rows convert-original">
        <div class="sheet-row">
          <div class="sheet-row-main">
            <strong>{verificationText.keep}</strong><small>
              {message("next.ui.guided.convert.you-ll-have-both-files")}
            </small>
          </div>
          <small>{message("next.ui.guided.convert.default")}</small>
        </div>
        <div class="sheet-row">
          <div class="sheet-row-main">
            {#if isWholeAlignmentConversion(choice.op, isScopedConversion(params), choice.to)}
              <strong>{message("next.ui.guided.convert.check-the-new-file-before-moving")}</strong>
              <small>
                {message("next.ui.guided.convert.after-saving-verify-the-reads-only")}
              </small>
            {:else}
              <small>{verificationText.ineligible[isScopedConversion(params) ? "subset" : choice.id]}</small>
            {/if}
          </div>
          {#if isWholeAlignmentConversion(choice.op, isScopedConversion(params), choice.to)}<small>
              {message("next.ui.guided.convert.after-conversion")}
            </small>{/if}
        </div>
      </div>
    </section>
  {/if}

  <AllOptions bind:open={optionsOpen}>
    <div class="guided-fields">
      {#if advanced.length > 1 || (advanced.length && basic.length)}<fieldset>
          <legend>{message("next.ui.guided.convert.advanced-formats")}</legend>
          <div class="sheet guided-choices">
            {#each advanced as item (item.id)}{@render formatRow(item, "advanced")}{/each}
          </div>
        </fieldset>{/if}
      {#if choice?.id === "subset"}
        <label>
          {message("next.ui.guided.convert.reads-to-keep")}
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
        <small id={`${fieldId}-percent-hint`}>{message("next.ui.guided.convert.enter-to-the-number-of-reads")}</small>
      {/if}
      {#if !(optionChoice.id === "ubam" && fastq)}
        <label>
          {message("next.ui.guided.convert.reference")}
          <input
            type="text"
            value={reference}
            placeholder={message("next.ui.guided.convert.use-the-server-s-reference")}
            spellcheck="false"
            aria-invalid={Boolean(reference && !validPath(reference))}
            oninput={(event) => {
              referenceOverride = { input, path: event.currentTarget.value };
            }}
          />
        </label>
        <p class="guided-note">
          {message("next.ui.guided.convert.an-absolute-path-to-the-exact")}
        </p>
      {/if}
      {#if optionChoice.id === "cram"}
        <div class="guided-segment">
          <span>{message("next.ui.guided.convert.cram-version")}</span>
          <Segmented
            label={message("next.ui.guided.convert.cram-version")}
            options={cramVersions}
            value={version}
            change={(next: string) => {
              version = next;
            }}
          />
        </div>
      {/if}
      <label>
        {message("next.ui.guided.convert.threads")}
        <input
          type="text"
          inputmode="numeric"
          bind:value={threadsText}
          placeholder={message("next.ui.guided.convert.server-default")}
          aria-invalid={threads !== undefined && (!Number.isSafeInteger(threads) || threads < 1)}
        />
      </label>
      <label>
        {message("next.ui.guided.convert.save-under")}
        <input
          type="text"
          bind:value={outdir}
          placeholder={message("next.ui.guided.convert.server-default")}
          spellcheck="false"
          aria-invalid={Boolean(outdir && !validPath(outdir))}
        />
      </label>
      <p class="guided-note">
        {message("next.ui.guided.convert.each-run-gets-its-own-folder")}
      </p>
    </div>
    {#if advancedOptions}
      <GuidedOptionFields
        options={advancedOptions}
        drafts={drafts[optionChoice.id] ?? {}}
        disabled={preflightLocked}
        update={(name: string, value: Draft) => {
          drafts[optionChoice.id] = { ...drafts[optionChoice.id], [name]: value };
        }}
      />
    {/if}
  </AllOptions>

  {#if choice && validPath(input)}
    <details class="guided-disclosure" open={Boolean(saved)}>
      <summary>{message("next.ui.guided.convert.saved-conversions")}</summary>
      <section class="guided-output" aria-labelledby={`${fieldId}-saved`}>
        <h2 id={`${fieldId}-saved`}>{message("next.ui.guided.convert.saved-conversion")} {choice.label}</h2>
        {#if saved}
          <p>
            <a class="ui-button" data-size="small" href={jobLink(saved.id)}>
              {message("next.ui.guided.convert.view-saved-result")}
            </a>
          </p>
          <ul>
            {#each saved.result?.outputs ?? [] as file (file.path)}<li><bdi>{outputName(file.path)}</bdi></li>{/each}
          </ul>
        {:else if lookup.state === "checking"}
          <p role="status">{message("next.ui.guided.convert.looking-for-a-saved-conversion")}</p>
        {:else if lookup.state === "unavailable"}
          <p>{message("next.ui.guided.convert.saved-conversions-couldn-t-be-checked")}</p>
          {#if installed}<button class="ui-button" type="button" onclick={() => history.retry()}>
              {message("next.ui.guided.convert.check-saved-conversions-again")}
            </button>{/if}
        {:else}
          <p>
            {message("next.ui.guided.convert.no-saved")}
            {choice.label}
            {message("next.ui.guided.convert.conversion-matches-this-source")}
          </p>
        {/if}
        {#if otherFormats.length}
          <p>{message("next.ui.guided.convert.other-saved-formats")}</p>
          <ul>
            {#each otherFormats as { result, label } (result.id)}<li>
                <a href={jobLink(result.id)}>{label} {message("next.ui.guided.convert.result")}</a>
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
    {#key JSON.stringify([input, choice.id])}
      <ConvertRun
        {input}
        choiceId={choice.id}
        op={choice.op}
        format={choice.id === "sort" ? "BAM" : choice.label}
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
  {:else}
    <section class="guided-action sticky-actions" aria-label={message("next.ui.guided.convertRun.conversion-action")}>
      <div class="guided-action-copy">
        <div class="guided-action-header">
          <strong>{message("next.context.conversionFormat", { format: conversions[0].label })}</strong>
          <small>{message("next.ui.guided.convert.absolute-path-to-a-bam-or")}</small>
        </div>
      </div>
      <button class="ui-button" data-kind="primary" type="button" disabled>
        {message("next.data.run.bam-to-cram.action")}
      </button>
    </section>
  {/if}
</article>

<style>
  :global(.page):has(> .convert) {
    display: flex;
    flex-direction: column;
  }
  .convert {
    flex: 1;
  }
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
