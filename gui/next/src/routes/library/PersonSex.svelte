<script lang="ts">
  import { onDestroy, untrack } from "svelte";
  import { SvelteSet } from "svelte/reactivity";
  import ActionMenu from "../../components/ActionMenu.svelte";
  import SexValue from "../../components/SexValue.svelte";
  import { Info } from "@lucide/svelte";
  import { active } from "../../jobs/api.ts";
  import type { JobsStore } from "../../jobs/store.svelte.ts";
  import { message } from "../../locale.ts";
  import type { Person } from "../../library.ts";
  import { sampleSex, sexSource } from "../../sample-sex.ts";
  import { toolTaskHref } from "../../tasks/routes.ts";
  import { ApiError, lookupJob, newJobId, start, type ToolJob } from "../../tools/api.ts";
  import {
    activeSexDetectJob,
    bestSexDetectionSource,
    hasAttemptedAutoSexDetect,
    markAutoSexDetectAttempted,
    needsAutoSexDetection,
    observedSexFromJobResult,
    SAMPLE_DETECT_SEX_OP,
    sexDetectAttemptKey,
    sexDetectParams,
  } from "./person-sex-detect.ts";

  interface ActiveRun {
    token: number;
    personId: string;
    jobId: string;
    manual: boolean;
  }

  let {
    person,
    editable,
    canDetect = false,
    jobs,
    refreshLibrary,
    onSubmitted,
  }: {
    person: Person;
    editable: boolean;
    canDetect?: boolean;
    jobs?: JobsStore;
    refreshLibrary?: () => void;
    onSubmitted?: (id: string) => void;
  } = $props();

  const instanceId = $props.id();
  const sourceTooltipId = `${instanceId}-sex-source`;
  const fact = $derived(sampleSex(person));
  const sexValue = $derived(fact?.value ?? "Unknown");
  const sexKnown = $derived(Boolean(fact && fact.value && fact.value !== "Unknown"));
  const sourceText = $derived(sexSource(fact));
  const reported = $derived(person.files.filter((file) => file.observed_sex));
  const choices = $derived(
    person.files.filter(
      (file) => file.path && file.status !== "being_made" && file.status !== "online_only" && file.tag !== "FASTQ"
    )
  );
  const correctionHref = $derived(
    toolTaskHref("sample-facts", {
      person,
      file: choices.length === 1 ? choices[0] : undefined,
      op: "library/facts/set",
    })
  );
  const candidate = $derived(canDetect ? bestSexDetectionSource(person) : undefined);
  const runningStoreJob = $derived(
    candidate?.path && jobs ? activeSexDetectJob(jobs.jobs.values(), candidate.path) : undefined
  );

  let runSeq = 0;
  let activeRun = $state<ActiveRun | null>(null);
  let statusMessage = $state("");
  let errorMessage = $state("");
  let sourceWrap = $state<HTMLSpanElement>();
  let sourceTrigger = $state<HTMLButtonElement>();
  let sourceTooltip = $state<HTMLSpanElement>();
  let sourceHovered = $state(false);
  let sourceTooltipHovered = $state(false);
  let sourceFocused = $state(false);
  let sourcePinned = $state(false);
  let sourceDismissed = $state(false);
  let sourcePointerDown = false;
  let sourceLeaveTimer: ReturnType<typeof setTimeout> | null = null;
  let mounted = true;
  const settledTokens = new SvelteSet<number>();

  const HOVER_LEAVE_GRACE_MS = 150;
  const busy = $derived(Boolean((activeRun && activeRun.personId === person.id) || runningStoreJob));
  const sourceVisible = $derived(
    (sourcePinned || sourceHovered || sourceTooltipHovered || sourceFocused) && !sourceDismissed
  );

  function clearSourceLeaveTimer() {
    if (sourceLeaveTimer !== null) {
      clearTimeout(sourceLeaveTimer);
      sourceLeaveTimer = null;
    }
  }

  function scheduleSourceHoverClose() {
    clearSourceLeaveTimer();
    sourceLeaveTimer = setTimeout(() => {
      sourceLeaveTimer = null;
      if (!sourceTooltipHovered) {
        sourceHovered = false;
        if (!sourcePinned && !sourceFocused) sourceDismissed = false;
      }
    }, HOVER_LEAVE_GRACE_MS);
  }

  function positionSourceTooltip() {
    if (!sourceTrigger || !sourceTooltip) return;
    const rect = sourceTrigger.getBoundingClientRect();
    const barHeight = __WGSE_DEV_BUILD__
      ? Number.parseFloat(getComputedStyle(document.documentElement).getPropertyValue("--dev-build-bar-height")) || 0
      : 0;
    const margin = 8;
    const availableBottom = window.innerHeight - barHeight - margin;
    const maxHeight = Math.max(48, availableBottom - margin);
    sourceTooltip.style.maxBlockSize = `${maxHeight}px`;
    const { offsetWidth, offsetHeight } = sourceTooltip;
    const viewportWidth = document.documentElement.clientWidth;
    const left = Math.max(margin, Math.min(rect.left, viewportWidth - offsetWidth - margin));
    // Anchor flush against the trigger so moving the pointer onto the tooltip never crosses a gap.
    const top = rect.bottom + offsetHeight <= availableBottom ? rect.bottom : rect.top - offsetHeight;
    sourceTooltip.style.left = `${left}px`;
    sourceTooltip.style.top = `${Math.max(margin, Math.min(top, availableBottom - offsetHeight))}px`;
  }

  function toggleSourceTooltip() {
    clearSourceLeaveTimer();
    sourcePointerDown = false;
    if (sourcePinned || sourceFocused) {
      sourcePinned = false;
      sourceHovered = false;
      sourceTooltipHovered = false;
      sourceFocused = false;
      sourceDismissed = true;
    } else {
      sourcePinned = true;
      sourceDismissed = false;
    }
  }

  $effect(() => {
    if (!sourceVisible || !sourceTooltip) return;
    positionSourceTooltip();
    function onKeyDown(event: KeyboardEvent) {
      if (event.key === "Escape") {
        clearSourceLeaveTimer();
        sourcePinned = false;
        sourceFocused = false;
        sourceDismissed = true;
      }
    }
    function onOutsidePointerDown(event: PointerEvent) {
      const target = event.target;
      if (target instanceof Node && sourceWrap && !sourceWrap.contains(target)) {
        clearSourceLeaveTimer();
        sourcePinned = false;
        sourceHovered = false;
        sourceTooltipHovered = false;
        sourceFocused = false;
        sourceDismissed = false;
      }
    }
    window.addEventListener("keydown", onKeyDown);
    window.addEventListener("pointerdown", onOutsidePointerDown, true);
    window.addEventListener("resize", positionSourceTooltip);
    window.addEventListener("scroll", positionSourceTooltip, true);
    return () => {
      clearSourceLeaveTimer();
      window.removeEventListener("keydown", onKeyDown);
      window.removeEventListener("pointerdown", onOutsidePointerDown, true);
      window.removeEventListener("resize", positionSourceTooltip);
      window.removeEventListener("scroll", positionSourceTooltip, true);
    };
  });

  onDestroy(() => {
    clearSourceLeaveTimer();
    mounted = false;
  });

  let lastPersonId = "";
  $effect(() => {
    const id = person.id;
    if (id === lastPersonId) return;
    lastPersonId = id;
    statusMessage = "";
    errorMessage = "";
  });

  async function inspectManualOutcome(run: ActiveRun, inlineResult?: ToolJob["result"]) {
    let result = inlineResult;
    if (!result) {
      try {
        const detail = await lookupJob(run.jobId, AbortSignal.timeout(15_000));
        result = detail.result;
      } catch {
        return;
      }
    }
    const observed = observedSexFromJobResult(result);
    if (mounted && person.id === run.personId && run.token === runSeq && observed === "Unknown") {
      statusMessage = message("next.ui.routes.personSex.determine-inconclusive");
    }
  }

  function finishRun(run: ActiveRun, status: string, inlineResult?: ToolJob["result"], failureMessage?: string) {
    if (settledTokens.has(run.token)) return;
    settledTokens.add(run.token);
    if (activeRun?.token === run.token) activeRun = null;
    if (status === "succeeded") {
      refreshLibrary?.();
      if (run.manual) {
        void inspectManualOutcome(run, inlineResult);
      }
      return;
    }
    if (mounted && run.manual && person.id === run.personId && run.token === runSeq) {
      errorMessage = failureMessage || message("next.ui.routes.personSex.determine-failed");
    }
  }

  $effect(() => {
    const run = activeRun;
    if (!run || !jobs) return;
    void jobs.updated;
    const job = jobs.jobs.get(run.jobId);
    if (!job || active(job)) return;
    untrack(() => {
      finishRun(run, job.status, job.result, job.error?.message);
    });
  });

  async function runDetect(manual: boolean) {
    const file = candidate;
    const personId = person.id;
    const personName = person.name;
    if (!canDetect || !file?.path) return;
    if (busy) return;

    markAutoSexDetectAttempted(sexDetectAttemptKey(personId, file));
    statusMessage = "";
    errorMessage = "";

    const token = ++runSeq;
    const jobId = newJobId();
    const run: ActiveRun = { token, personId, jobId, manual };
    activeRun = run;

    try {
      const receipt = await start(SAMPLE_DETECT_SEX_OP, sexDetectParams(file), jobId, AbortSignal.timeout(30_000), {
        surface: "person",
        people: [personName],
      });
      const id = receipt?.id || jobId;
      const submittedRun: ActiveRun = { token, personId, jobId: id, manual };
      if (mounted && person.id === personId && activeRun?.token === token) {
        activeRun = submittedRun;
      }
      onSubmitted?.(id);
      if (jobs) {
        await jobs.refresh();
        const settled = jobs.jobs.get(id);
        if (settled && !active(settled)) {
          finishRun(submittedRun, settled.status, settled.result, settled.error?.message);
        }
      } else {
        const detail = await lookupJob(id, AbortSignal.timeout(15_000));
        finishRun(submittedRun, detail.status, detail.result, detail.error?.message);
      }
    } catch (reason) {
      if (activeRun?.token === token) activeRun = null;
      if (mounted && manual && person.id === personId && token === runSeq) {
        errorMessage =
          reason instanceof ApiError && reason.message
            ? reason.message
            : message("next.ui.routes.personSex.determine-failed");
      }
    }
  }

  $effect(() => {
    if (!canDetect || !candidate || !needsAutoSexDetection(person)) return;
    if (!jobs || jobs.loading || jobs.disconnected || jobs.updated === undefined) return;
    if (busy) return;
    const key = sexDetectAttemptKey(person.id, candidate);
    if (hasAttemptedAutoSexDetect(key)) return;
    untrack(() => {
      void runDetect(false);
    });
  });
</script>

<div class="person-sex">
  <div class="person-sex-row">
    <p class="person-sex-fact">
      <strong>{message("next.ui.routes.personSex.sample-sex")}</strong>
      <span class="person-sex-value"><SexValue value={sexValue} /></span>
      <span
        class="person-sex-source-wrap"
        role="presentation"
        bind:this={sourceWrap}
        onpointerenter={(event) => {
          if (event.pointerType === "touch") return;
          clearSourceLeaveTimer();
          sourceHovered = true;
          sourceDismissed = false;
        }}
        onpointerleave={(event) => {
          if (event.pointerType === "touch") return;
          scheduleSourceHoverClose();
        }}
      >
        <button
          type="button"
          class="person-sex-info"
          aria-label={message("next.ui.routes.personSex.sex-evidence-source")}
          aria-expanded={sourceVisible}
          aria-describedby={sourceVisible ? sourceTooltipId : undefined}
          bind:this={sourceTrigger}
          onpointerdown={() => {
            sourcePointerDown = true;
          }}
          onfocus={() => {
            if (!sourcePointerDown) {
              sourceFocused = true;
              sourceDismissed = false;
            }
            sourcePointerDown = false;
          }}
          onblur={() => {
            sourceFocused = false;
            sourcePinned = false;
            if (!sourceHovered && !sourceTooltipHovered) sourceDismissed = false;
            sourcePointerDown = false;
          }}
          onclick={toggleSourceTooltip}
        >
          <Info size={16} aria-hidden="true" />
        </button>
        {#if sourceVisible}
          <span
            class="person-sex-tooltip"
            role="tooltip"
            id={sourceTooltipId}
            bind:this={sourceTooltip}
            onpointerenter={(event) => {
              if (event.pointerType === "touch") return;
              clearSourceLeaveTimer();
              sourceTooltipHovered = true;
            }}
            onpointerleave={(event) => {
              if (event.pointerType === "touch") return;
              sourceTooltipHovered = false;
              scheduleSourceHoverClose();
            }}
          >
            {sourceText}
          </span>
        {/if}
      </span>
      {#if busy}
        <span class="person-sex-status" role="status">
          {message("next.ui.routes.personSex.determining-sample-sex")}
        </span>
      {/if}
    </p>
    {#if candidate || (editable && choices.length)}
      <div class="person-sex-actions">
        {#key person.id}
          <ActionMenu
            label={message("next.ui.routes.personSex.adjust-sample-sex")}
            disabled={busy && !(editable && choices.length)}
          >
            {#snippet children(close: () => void)}
              {#if candidate}
                <button
                  type="button"
                  role="menuitem"
                  disabled={busy}
                  onclick={() => {
                    close();
                    void runDetect(true);
                  }}
                >
                  {message(
                    sexKnown
                      ? "next.ui.routes.personSex.redetermine-sample-sex"
                      : "next.ui.routes.personSex.determine-sample-sex"
                  )}
                </button>
              {/if}
              {#if editable && choices.length}
                <a role="menuitem" href={correctionHref} onclick={close}>
                  {message("next.ui.routes.personSex.correct-sample-sex")}
                </a>
              {/if}
            {/snippet}
          </ActionMenu>
        {/key}
      </div>
    {/if}
  </div>
  {#if statusMessage}
    <p class="person-sex-note" role="status">{statusMessage}</p>
  {/if}
  {#if errorMessage}
    <p class="person-sex-error" role="alert">{errorMessage}</p>
  {/if}
  {#if reported.length}
    <details class="person-sex-details">
      <summary>{message("next.ui.routes.personSex.sex-evidence-by-file")}</summary>
      <ul>
        {#each reported as file (file.id)}
          <li>
            <bdi>{file.name}</bdi>: <SexValue value={file.observed_sex?.value} /> ({sexSource(file.observed_sex)}
            {#if file.observed_sex && file.observed_sex.value !== "Unknown"}; {`${file.observed_sex.confidence} ${message(
                "next.ui.routes.personSex.confidence"
              )}`}{/if}).
            {#if file.sex_evidence?.declared}
              {message("next.ui.routes.personSex.declared")} <SexValue value={file.sex_evidence.value} />.{/if}
          </li>
        {/each}
      </ul>
    </details>
  {/if}
</div>

<style>
  .person-sex {
    margin-block-start: var(--sp-2, 8px);
    font-size: var(--fs-sm, 13px);
  }
  .person-sex-row {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px 10px;
  }
  .person-sex-fact {
    display: inline-flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 5px;
    margin: 0;
    line-height: 1.45;
    max-width: none;
    text-wrap: pretty;
  }
  .person-sex-source-wrap {
    position: relative;
    display: inline-flex;
    align-items: center;
  }
  .person-sex-info {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    padding: 2px;
    border: 0;
    border-radius: var(--r-pill, 999px);
    background: transparent;
    color: var(--c-text-2, var(--muted, #5c6370));
    cursor: pointer;
    line-height: 1;
  }
  .person-sex-info:hover,
  .person-sex-info:focus-visible {
    color: var(--c-text);
    background: var(--c-surface-2);
  }
  .person-sex-tooltip {
    position: fixed;
    z-index: 30;
    box-sizing: border-box;
    width: max-content;
    max-width: min(34ch, calc(100vw - 16px));
    padding: 6px 10px;
    border: 1px solid var(--c-border-strong);
    border-radius: var(--v2-r);
    background: var(--c-surface);
    color: var(--c-text);
    box-shadow: var(--shadow-2);
    font-size: var(--fs-xs, 12px);
    font-weight: 400;
    line-height: 1.4;
    overflow-wrap: anywhere;
    overflow-y: auto;
  }
  @media (max-width: 800px), (pointer: coarse) {
    .person-sex-info {
      min-inline-size: var(--touch-target);
      min-block-size: var(--touch-target);
    }
  }
  .person-sex-actions {
    display: inline-flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px;
    flex: 0 1 auto;
    max-inline-size: 100%;
  }
  .person-sex-status,
  .person-sex-note {
    color: var(--c-text-2, var(--muted, #5c6370));
  }
  .person-sex-note,
  .person-sex-error {
    margin: 4px 0 0;
  }
  .person-sex-error {
    color: var(--c-danger, var(--danger, #b42318));
  }
  .person-sex-details {
    margin: 6px 0 0;
  }
  .person-sex-details > summary {
    cursor: pointer;
    color: var(--c-text-2, var(--muted, #5c6370));
    inline-size: fit-content;
  }
  ul {
    margin: 4px 0 0;
    padding-inline-start: 1.35em;
  }
  li {
    overflow-wrap: anywhere;
  }
</style>
