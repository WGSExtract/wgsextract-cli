<script lang="ts">
  import type { Conversion, ConversionId, ConversionParameters } from "./convert.ts";
  import FailureNotice from "../jobs/FailureNotice.svelte";
  import { message } from "../locale.ts";
  import {
    conversionJobParams,
    isActive,
    readConversionStatus,
    runKey,
    statusText,
    submitConversion,
    type ConvertSubmission,
    type TrackConversion,
  } from "./convert-jobs.ts";
  import { jobLink, offersOperation, RequestError } from "./operations.ts";
  import { isScopedConversion } from "./verification.ts";
  import Preflight from "./Preflight.svelte";
  import { usePreflight, type Preflight as EstimateCheck } from "./preflight.svelte.ts";

  let {
    input,
    choiceId,
    op,
    format,
    params,
    submissions,
    trackConversion,
    followUpLocked,
    preflight,
    nextId,
    rotateId,
  }: {
    input: string;
    choiceId: ConversionId;
    op: Conversion;
    params?: ConversionParameters;
    submissions: Map<string, ConvertSubmission>;
    trackConversion: TrackConversion;
    followUpLocked: boolean;
    format: string;
    preflight: EstimateCheck;
    nextId: string;
    rotateId: () => void;
  } = $props();
  let available = $state<"checking" | "ready" | "missing" | "error">();
  let check = $state(0);
  let checkingSubmission = $state(false);
  let retrying = $state(false);
  let retryFor = $state("");
  let recoveryMessage = $state("");
  const key = $derived(runKey(input, choiceId));
  const submission = $derived(submissions.get(key));
  const canRetry = $derived(submission?.state === "uncertain" && retryFor === submission.id);
  const retryPreflight = usePreflight(
    () => op,
    () =>
      canRetry && submission?.state === "uncertain" && available === "ready"
        ? conversionJobParams(op, submission.params, submission.id)
        : undefined,
    () => (submission?.state === "uncertain" ? submission.id : undefined)
  );
  const activePreflight = $derived(canRetry ? retryPreflight : preflight);
  const jobId = $derived(submission?.state === "submitted" ? submission.id : undefined);
  const jobStatus = $derived(submission?.state === "submitted" ? submission.status : undefined);
  const active = $derived(Boolean(jobId) && isActive(jobStatus));
  const locked = $derived(
    followUpLocked || active || submission?.state === "pending" || submission?.state === "uncertain"
  );

  $effect(() => {
    const operation = op;
    if (check < 0) return;
    const controller = new AbortController();
    available = "checking";
    void offersOperation(operation, controller.signal)
      .then((offered) => {
        if (!controller.signal.aborted) available = offered ? "ready" : "missing";
      })
      .catch(() => {
        if (!controller.signal.aborted) available = "error";
      });
    return () => controller.abort();
  });

  async function submit(id: string, values: ConversionParameters, retrying = false) {
    const requestKey = key;
    retryFor = "";
    recoveryMessage = "";
    submissions.set(requestKey, { state: "pending" });
    try {
      const submittedId = await submitConversion(op, values, id);
      trackConversion(requestKey, submittedId, undefined, isScopedConversion(values));
    } catch (cause) {
      const rejected =
        !retrying &&
        cause instanceof RequestError &&
        cause.code !== "job_id_in_use" &&
        (cause.status < 500 ||
          (cause.status === 503 && (cause.code === "stopping" || cause.code === "job_server_restarting")));
      submissions.set(
        requestKey,
        rejected
          ? {
              state: "rejected",
              code: cause.code,
              ...(cause.field ? { field: cause.field } : {}),
              ...(cause.path ? { path: cause.path } : {}),
            }
          : { state: "uncertain", id, params: values }
      );
    }
  }

  function start() {
    if (params && available === "ready" && !locked && preflight.ready) {
      const id = nextId;
      rotateId();
      void submit(id, params);
    }
  }

  async function retrySubmission() {
    if (
      retrying ||
      !canRetry ||
      checkingSubmission ||
      submission?.state !== "uncertain" ||
      available !== "ready" ||
      !retryPreflight.ready
    )
      return;
    const requestKey = key;
    const attempt = submission;
    retrying = true;
    try {
      if (!(await retryPreflight.verify())) return;
      if (submissions.get(requestKey) !== attempt || available !== "ready") return;
    } finally {
      retrying = false;
    }
    await submit(attempt.id, attempt.params, true);
  }

  async function checkSubmission() {
    if (retrying || checkingSubmission || submission?.state !== "uncertain") return;
    const { id } = submission;
    const requestKey = key;
    checkingSubmission = true;
    retryFor = "";
    recoveryMessage = "";
    try {
      const status = await readConversionStatus(id, AbortSignal.timeout(10_000));
      trackConversion(requestKey, id, status, isScopedConversion(submission.params));
    } catch (error) {
      const missing = error instanceof RequestError && error.status === 404 && error.code === "unknown_job";
      retryFor = missing ? id : "";
      recoveryMessage = missing
        ? "No job was found with this ID. A retry uses the original settings and won’t start a duplicate."
        : "Couldn’t check the submission. Try again.";
    } finally {
      checkingSubmission = false;
    }
  }
</script>

{#if submission?.state === "uncertain" || submission?.state === "rejected" || (submission?.state === "submitted" && submission.statusUnavailable)}
  <div class="convert-run">
    {#if jobId && submission?.state === "submitted" && submission.statusUnavailable}
      <p>
        {message("next.ui.guided.convertRun.couldn-t-refresh-the-job-status")}
        <button type="button" onclick={() => trackConversion(key, jobId, jobStatus, submission.scoped)}>
          {message("next.ui.guided.convertRun.refresh-status")}
        </button>
      </p>
    {/if}
    {#if submission?.state === "uncertain"}
      <p role="alert">{message("next.ui.guided.convertRun.couldn-t-confirm-the-submission-check")}</p>
      <button type="button" disabled={checkingSubmission || retrying} onclick={checkSubmission}>
        {message("next.ui.guided.convertRun.check-submission")}
      </button>
      {#if recoveryMessage}<p role="status">{recoveryMessage}</p>{/if}
      {#if canRetry}<button
          type="button"
          disabled={retrying || available !== "ready" || !retryPreflight.ready}
          onclick={() => void retrySubmission()}
        >
          {message("next.ui.guided.convertRun.retry-this-submission")}
        </button>{/if}
    {:else if submission?.state === "rejected"}
      {#if submission.code === "path_not_allowed"}
        <FailureNotice
          diagnostic={{
            code: "path_not_allowed",
            ...(submission.field && submission.path ? { field: submission.field, path: submission.path } : {}),
            message: message("next.ui.guided.convertRun.the-source-reference-or-output-path"),
          }}
          {op}
          inline
          announce="alert"
          onFolderAllowed={() => activePreflight.recheck()}
        />
      {:else if submission.code === "workspace_busy"}
        <p role="alert">{message("next.ui.guided.convertRun.the-workspace-is-busy-wait-for")}</p>
      {:else if submission.code === "stopping"}
        <p role="alert">{message("next.ui.guided.convertRun.the-server-is-stopping-try-again")}</p>
      {:else if submission.code === "job_server_restarting"}
        <p role="alert">{message("next.verify.errors.wgs-extract-is-applying-your-folder-changes")}</p>
      {:else if submission.code === "unknown_op"}
        <p role="alert">{message("next.ui.guided.convertRun.the-server-no-longer-offers-this")}</p>
      {:else}
        <p role="alert">{message("next.ui.guided.convertRun.the-server-rejected-the-conversion-check")}</p>
      {/if}
    {/if}
  </div>
{/if}
<Preflight check={activePreflight} {op} part="notices" />
<section class="guided-action sticky-actions" aria-label={message("next.ui.guided.convertRun.conversion-action")}>
  <div class="guided-action-copy">
    <div class="guided-action-header">
      <strong>{message("next.context.conversionFormat", { format })}</strong>
      <small class="guided-destination">
        {params?.outdir
          ? message("next.context.conversionDestination", { folder: params.outdir })
          : message("next.context.conversionDefault")}
      </small>
    </div>
    <div class="guided-action-meta">
      {#if jobId}<small role="status">
          {statusText(jobStatus)} · <a href={jobLink(jobId)}>{message("next.ui.guided.convertRun.view-job")}</a>
        </small>{/if}
      {#if available === "checking"}
        <small role="status">{message("next.ui.guided.convertRun.checking-availability")}</small>
      {:else if available === "missing"}
        <small role="status">{message("next.ui.guided.convertRun.this-conversion-isn-t-available-in")}</small>
      {:else if available === "error"}
        <small role="alert">{message("next.ui.guided.convertRun.couldn-t-check-whether-this-conversion")}</small>
        <button
          class="ui-button"
          data-size="small"
          type="button"
          onclick={() => {
            check += 1;
          }}
        >
          {message("next.ui.guided.convertRun.try-again")}
        </button>
      {:else if followUpLocked}
        <small role="status">
          {message("next.ui.guided.convertRun.finish-checking-the-previous-conversion-before")}
        </small>
      {:else if (!locked || canRetry) && available === "ready"}
        {#if canRetry}<Preflight check={activePreflight} {op} compact part="summary" />
        {:else if params}<Preflight check={preflight} {op} compact part="summary" />
        {:else}<small>{message("next.ui.guided.convertRun.check-the-paths-and-settings-in")}</small>{/if}
      {/if}
    </div>
  </div>
  <button
    class="ui-button"
    data-kind="primary"
    type="button"
    disabled={!params || locked || available !== "ready" || !preflight.ready}
    onclick={start}
  >
    {submission?.state === "pending"
      ? message("next.ui.guided.convertRun.starting")
      : message("next.ui.guided.convertRun.convert")}
  </button>
</section>

<style>
  .convert-run p {
    margin: 4px 0 0;
    font-size: 13px;
  }
</style>
