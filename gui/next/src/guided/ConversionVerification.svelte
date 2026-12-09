<script lang="ts">
  import { formatNumber, message } from "../locale.ts";
  import { getProgressClaims } from "../jobs/progress-claims.svelte.ts";
  import { isActive, makeJobId } from "./convert-jobs.ts";
  import { jobLink } from "./operations.ts";
  import {
    followUpKey,
    knownNoMove,
    moveOp,
    permission,
    readEvidence,
    readFollowUp,
    readRecovery,
    submitFollowUp,
    verifyOp,
    visiblePath,
    type FollowUp,
    type FollowUpOp,
  } from "./verification.ts";
  import { followUpError, verificationText as copy } from "./verification-copy.ts";
  import ConfirmSourceMove from "./ConfirmSourceMove.svelte";
  import RecoveryReceipt from "./RecoveryReceipt.svelte";

  let { conversionId, followUps }: { conversionId: string; followUps: Map<string, FollowUp> } = $props();
  const title = $props.id();
  const verifyKey = $derived(followUpKey(verifyOp, conversionId));
  const verification = $derived(followUps.get(verifyKey));
  const verifiedJob = $derived(verification?.state === "finished" ? verification.job : undefined);
  const evidence = $derived(readEvidence(verifiedJob, conversionId));
  const verificationId = $derived(evidence ? verifiedJob?.id : undefined);
  const moveKey = $derived(verificationId ? followUpKey(moveOp, verificationId) : undefined);
  const move = $derived(moveKey ? followUps.get(moveKey) : undefined);
  const movedJob = $derived(move?.state === "finished" ? move.job : undefined);
  const recovery = $derived(
    verificationId && evidence ? readRecovery(movedJob, verificationId, evidence.source.path) : undefined
  );
  const moveRetry = $derived(
    move?.state === "refused" && ["busy", "in_use", "workspace_busy", "job_server_unavailable"].includes(move.code)
  );
  const staleReceipt = $derived(move?.state === "refused" && move.code === "verification_required");
  const unusableConversion = $derived(
    [
      "conversion_required",
      "conversion_changed",
      "conversion_mismatch",
      "index_mismatch",
      "reference_mismatch",
    ].includes((verification?.state === "refused" ? verification.code : verifiedJob?.error) ?? "")
  );
  const activeVerification = $derived(
    verification?.state === "tracking" && !verification.unreadable ? verification.id : undefined
  );
  const activeMove = $derived(move?.state === "tracking" && !move.unreadable ? move.id : undefined);
  type Permission = "checking" | Awaited<ReturnType<typeof permission>>;
  let verifyPermission = $state<Permission>("checking");
  let movePermission = $state<Permission>("checking");
  let permissionRetry = $state(0);
  const canVerify = $derived(
    verifyPermission === "allowed" &&
      !unusableConversion &&
      (!verification ||
        verification.state === "refused" ||
        (verification.state === "finished" && !evidence) ||
        staleReceipt)
  );
  const canMove = $derived(movePermission === "allowed" && Boolean(verificationId) && (!move || moveRetry));

  $effect(() => {
    if (permissionRetry < 0) return;
    const controller = new AbortController();
    verifyPermission = "checking";
    void permission(verifyOp, controller.signal).then((value) => {
      if (!controller.signal.aborted) verifyPermission = value;
    });
    return () => controller.abort();
  });

  $effect(() => {
    if (!verificationId || permissionRetry < 0) return;
    const controller = new AbortController();
    movePermission = "checking";
    void permission(moveOp, controller.signal).then((value) => {
      if (!controller.signal.aborted) movePermission = value;
    });
    return () => controller.abort();
  });

  $effect(() => (activeVerification ? watch(verifyOp, verifyKey, activeVerification) : undefined));
  $effect(() => (activeMove && moveKey ? watch(moveOp, moveKey, activeMove) : undefined));
  const progressClaims = getProgressClaims();
  $effect(() => {
    const ids = [verification, move].flatMap((task) =>
      task && (task.state === "submitting" || (task.state === "tracking" && !task.unreadable)) ? [task.id] : []
    );
    const releases = ids.map((id) => progressClaims.claim(id));
    return () => {
      for (const release of releases) release();
    };
  });

  function watch(op: FollowUpOp, key: string, id: string) {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function read() {
      try {
        const job = await readFollowUp(id, op, controller.signal);
        if (controller.signal.aborted) return;
        if (isActive(job.status)) {
          followUps.set(key, { state: "tracking", id, job });
          timer = setTimeout(() => {
            void read();
          }, 1_000);
        } else {
          followUps.set(key, { state: "finished", job });
        }
      } catch {
        if (controller.signal.aborted) return;
        const current = followUps.get(key);
        if (current?.state === "tracking") followUps.set(key, { ...current, unreadable: true });
      }
    }
    void read();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }

  async function submit(op: FollowUpOp, key: string, parent: string) {
    const id = makeJobId();
    followUps.set(key, { state: "submitting", id });
    followUps.set(key, await submitFollowUp(op, parent, id));
  }

  function verify() {
    if (canVerify) void submit(verifyOp, verifyKey, conversionId);
  }

  function moveOriginal() {
    if (canMove && verificationId && moveKey) void submit(moveOp, moveKey, verificationId);
  }

  function refresh(key: string) {
    const current = followUps.get(key);
    if (current?.state === "tracking") followUps.set(key, { ...current, unreadable: false });
  }
</script>

{#snippet pending(task: FollowUp | undefined, op: FollowUpOp, key: string)}
  {#if task?.state === "tracking" || task?.state === "submitting"}
    <div class="job-update">
      {#if task.state === "tracking" && task.unreadable}
        <p role="alert">{op === moveOp ? copy.unknownMove : copy.unknownVerification}</p>
        <button type="button" class="guided-button" onclick={() => refresh(key)}>
          {message("next.ui.guided.conversionVerification.check-status")}
        </button>
      {:else}
        {@const job = task.state === "tracking" ? task.job : undefined}
        {@const label =
          (job?.stage && Object.hasOwn(copy.stages, job.stage) && copy.stages[job.stage]) ||
          (job?.status === "queued"
            ? "Waiting to start…"
            : op === moveOp
              ? "Checking before moving…"
              : "Verifying conversion…")}
        <p role="status">{label}</p>
        <progress
          aria-label={op === moveOp
            ? message("next.ui.guided.conversionVerification.source-move-progress")
            : message("next.ui.guided.conversionVerification.conversion-verification-progress")}
          max="1"
          value={job?.fraction}
        ></progress>
      {/if}
      <a class="ui-button" data-size="small" href={jobLink(task.id)}>
        {op === moveOp
          ? message("next.ui.guided.conversionVerification.view-move-job")
          : message("next.ui.guided.conversionVerification.view-verification-job")}
      </a>
    </div>
  {:else if task?.state === "finished"}
    <a class="ui-button" data-size="small" href={jobLink(task.job.id)}>
      {op === moveOp
        ? message("next.ui.guided.conversionVerification.view-move-job")
        : message("next.ui.guided.conversionVerification.view-verification-job")}
    </a>
  {/if}
{/snippet}

<section class="guided-output" aria-labelledby={title}>
  <h2 id={title}>{copy.heading}</h2>
  <p>
    {message("next.ui.guided.conversionVerification.only-a-lossless-conversion-verified-by")}
  </p>
  <div class="sheet evidence">
    {#if canVerify}
      <button type="button" class="guided-button" onclick={verify}>{verification ? copy.retry : copy.verify}</button>
    {:else if !verification}
      {#if verifyPermission === "checking"}<p role="status">{copy.checking}</p>
      {:else if verifyPermission === "error"}
        <p role="alert">{copy.permissionError}</p>
        <button
          type="button"
          class="guided-button"
          onclick={() => {
            permissionRetry += 1;
          }}
        >
          {message("next.ui.guided.conversionVerification.try-again")}
        </button>
      {:else}<p>{copy.unavailable}</p>{/if}
    {/if}
    {@render pending(verification, verifyOp, verifyKey)}
    {#if verification?.state === "refused" || (verifiedJob && verifiedJob.status !== "succeeded")}
      <p role="alert">
        {followUpError(verifyOp, verification?.state === "refused" ? verification.code : verifiedJob?.error)}
      </p>
    {:else if verifiedJob && !evidence}
      <p role="alert">{copy.noReceipt}</p>
    {/if}

    {#if evidence}
      <p role="status"><strong>{copy.verified}</strong></p>
      <dl>
        <dt>{message("next.ui.guided.conversionVerification.file-identity")}</dt>
        <dd>
          {message("next.ui.guided.conversionVerification.original-and-converted-files-matched-their")}
          <details>
            <summary>{message("next.ui.guided.conversionVerification.show-paths-and-sha")}</summary>
            <ul>
              {#each [evidence.source, evidence.output] as file (file.path)}
                <li><code><bdi>{visiblePath(file.path)}</bdi></code><br /><code>{file.sha256}</code></li>
              {/each}
            </ul>
          </details>
        </dd>
        <dt>{message("next.ui.guided.conversionVerification.reference-md5")}</dt>
        <dd>
          {message("next.ui.guided.conversionVerification.contig-md5s-in-both-headers-matched")}
          <code>
            <bdi>{visiblePath(evidence.reference)}</bdi>
          </code>.
        </dd>
        <dt>{message("next.ui.guided.conversionVerification.record-counts")}</dt>
        <dd>
          {formatNumber(evidence.records)}
          {message("next.ui.guided.conversionVerification.matching-alignment-records-with-the-same")}
          {#if evidence.flagCounts.length}
            <details>
              <summary>{message("next.ui.guided.conversionVerification.show-counts-by-sam-flag")}</summary>
              <ul>
                {#each evidence.flagCounts as [flag, amount] (flag)}
                  <li>{flag}: {formatNumber(amount)}</li>
                {/each}
              </ul>
            </details>
          {/if}
        </dd>
        <dt>{message("next.ui.guided.conversionVerification.index")}</dt>
        <dd>
          {message("next.ui.guided.conversionVerification.the-converted-index-matched-a-freshly")}
          <code><bdi>{visiblePath(evidence.index.path)}</bdi></code>.
        </dd>
      </dl>

      <div class="guided-divider move-result">
        {#if canMove}
          <ConfirmSourceMove source={evidence.source.path} confirm={moveOriginal} />
        {:else if !move && movePermission === "disabled"}
          <p>{copy.optIn}</p>
        {:else if !move && movePermission === "error"}
          <p role="alert">{copy.permissionError}</p>
          <button
            type="button"
            class="guided-button"
            onclick={() => {
              permissionRetry += 1;
            }}
          >
            {message("next.ui.guided.conversionVerification.try-again")}
          </button>
        {:else if !move && movePermission === "checking"}
          <p role="status">
            {message("next.ui.guided.conversionVerification.checking-whether-this-server-allows-the")}
          </p>
        {:else if !move}
          <p>{copy.moveUnavailable}</p>
        {/if}
        {#if moveKey}{@render pending(move, moveOp, moveKey)}{/if}
        {#if move?.state === "refused"}
          <p role="alert">{followUpError(moveOp, move.code)}</p>
        {:else if movedJob && recovery}
          <RecoveryReceipt source={evidence.source.path} {recovery} succeeded={movedJob.status === "succeeded"} />
        {:else if movedJob}
          <p role="alert">
            {knownNoMove(movedJob) && movedJob.error === "source_removal_failed"
              ? copy.notMoved
              : followUpError(moveOp, movedJob.error)}
          </p>
        {/if}
      </div>
    {/if}
  </div>
</section>

<style>
  .evidence {
    padding: 10px 12px 0;
  }
  .evidence > :not(.move-result):last-child {
    margin-bottom: 10px;
  }
  dl {
    display: grid;
    grid-template-columns: max-content minmax(0, 1fr);
    gap: 6px 12px;
    margin: 10px 0;
    font-size: 13px;
  }
  dt {
    font-weight: 650;
  }
  dd {
    margin: 0;
  }
  details {
    margin-top: 3px;
  }
  summary {
    cursor: pointer;
  }
  code {
    white-space: break-spaces;
    overflow-wrap: anywhere;
  }
  .move-result {
    margin-inline: -12px;
  }
  .job-update {
    margin-block: 4px;
    display: grid;
    gap: 4px;
    justify-items: start;
  }
  progress {
    width: min(100%, 20rem);
    accent-color: var(--c-primary);
  }
  @media (max-width: 480px) {
    dl {
      display: block;
    }
    dd {
      margin-block-end: 6px;
    }
  }
</style>
