<script lang="ts">
  import type { Conversion, ConversionParameters } from "./convert.ts";
  import { message } from "../locale.ts";
  import {
    isActive,
    readConversionStatus,
    runKey,
    statusText,
    submitConversion,
    type ConvertSubmission,
    type JobStatus,
  } from "./convert-jobs.ts";
  import { jobLink, offersOperation, RequestError } from "./operations.ts";
  import Preflight from "./Preflight.svelte";
  import EstimateSummary from "./EstimateSummary.svelte";
  import type { Preflight as EstimateCheck } from "./preflight.svelte.ts";

  let {
    input,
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
    op: Conversion;
    params?: ConversionParameters;
    submissions: Map<string, ConvertSubmission>;
    trackConversion: (key: string, id: string, status?: JobStatus) => void;
    followUpLocked: boolean;
    format: string;
    preflight: EstimateCheck;
    nextId: string;
    rotateId: () => void;
  } = $props();
  let available = $state<"checking" | "ready" | "missing" | "error">();
  let check = $state(0);
  let checkingSubmission = $state(false);
  let canRetry = $state(false);
  let recoveryMessage = $state("");
  const key = $derived(runKey(input, op));
  const submission = $derived(submissions.get(key));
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
    canRetry = false;
    recoveryMessage = "";
    submissions.set(requestKey, { state: "pending" });
    try {
      const submittedId = await submitConversion(op, values, id);
      trackConversion(requestKey, submittedId);
    } catch (cause) {
      const rejected =
        !retrying &&
        cause instanceof RequestError &&
        cause.code !== "job_id_in_use" &&
        (cause.status < 500 || (cause.status === 503 && cause.code === "stopping"));
      submissions.set(
        requestKey,
        rejected ? { state: "rejected", code: cause.code } : { state: "uncertain", id, params: values }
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

  function retrySubmission() {
    if (canRetry && !checkingSubmission && submission?.state === "uncertain" && available === "ready") {
      void submit(submission.id, submission.params, true);
    }
  }

  async function checkSubmission() {
    if (checkingSubmission || submission?.state !== "uncertain") return;
    const { id } = submission;
    const requestKey = key;
    checkingSubmission = true;
    canRetry = false;
    recoveryMessage = "";
    try {
      const status = await readConversionStatus(id, AbortSignal.timeout(10_000));
      trackConversion(requestKey, id, status);
    } catch (error) {
      canRetry = error instanceof RequestError && error.status === 404 && error.code === "unknown_job";
      recoveryMessage = canRetry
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
        Couldn’t refresh the job status. <button type="button" onclick={() => trackConversion(key, jobId, jobStatus)}>
          Refresh status
        </button>
      </p>
    {/if}
    {#if submission?.state === "uncertain"}
      <p role="alert">Couldn’t confirm the submission. Check whether the server received it.</p>
      <button type="button" disabled={checkingSubmission} onclick={checkSubmission}>Check submission</button>
      {#if recoveryMessage}<p role="status">{recoveryMessage}</p>{/if}
      {#if canRetry}<button type="button" disabled={available !== "ready"} onclick={retrySubmission}>
          Retry this submission
        </button>{/if}
    {:else if submission?.state === "rejected"}
      {#if submission.code === "path_not_allowed"}
        <p role="alert">The source, reference or output path is outside the server’s allowed folders.</p>
      {:else if submission.code === "workspace_busy"}
        <p role="alert">The workspace is busy. Wait for it to finish changing, then try again.</p>
      {:else if submission.code === "stopping"}
        <p role="alert">The server is stopping. Try again after it restarts.</p>
      {:else if submission.code === "unknown_op"}
        <p role="alert">The server no longer offers this conversion.</p>
      {:else}
        <p role="alert">The server rejected the conversion. Check the source file and options.</p>
      {/if}
    {/if}
  </div>
{/if}
<Preflight check={preflight} {op} part="notices" />
<section class="guided-action sticky-actions" aria-label="Conversion action">
  <div class="guided-action-copy">
    <strong>{message("next.context.conversionFormat", { format })}</strong>
    <small class="guided-destination">
      {params?.outdir
        ? message("next.context.conversionDestination", { folder: params.outdir })
        : message("next.context.conversionDefault")}
    </small>
    {#if !locked}<EstimateSummary check={preflight} />{/if}
    {#if jobId}<small role="status">{statusText(jobStatus)} · <a href={jobLink(jobId)}>View job</a></small>{/if}
    {#if available === "checking"}
      <small role="status">Checking availability…</small>
    {:else if available === "missing"}
      <small role="status">This conversion isn’t available in this preview or on this server.</small>
    {:else if available === "error"}
      <small role="alert">Couldn’t check whether this conversion is available.</small>
      <button
        class="ui-button"
        data-size="small"
        type="button"
        onclick={() => {
          check += 1;
        }}
      >
        Try again
      </button>
    {:else if followUpLocked}
      <small role="status">Finish checking the previous conversion before starting another.</small>
    {:else if !locked && available === "ready"}
      {#if params}<Preflight check={preflight} {op} compact part="summary" />
      {:else}<small>Check the paths and settings in More options.</small>{/if}
    {/if}
  </div>
  <button
    class="ui-button"
    data-kind="primary"
    type="button"
    disabled={!params || locked || available !== "ready" || !preflight.ready}
    onclick={start}
  >
    {submission?.state === "pending" ? "Starting…" : "Convert"}
  </button>
</section>

<style>
  .convert-run p {
    margin: 4px 0 0;
    font-size: 13px;
  }
</style>
