<script lang="ts">
  import { onDestroy } from "svelte";
  import type { JobsApi } from "../jobs/api.ts";
  import { plainFailure } from "../jobs/failure-advice.ts";
  import { jobHref } from "../jobs/format.ts";
  import type { SubmissionOrigin } from "../jobs/origin.ts";
  import { message } from "../locale.ts";
  import type { RepairHint } from "../repair.ts";
  import { text } from "../strings.ts";
  import { ApiError, estimate, lookupJob, newJobId, start } from "./api.ts";
  import { inlineRepairLabel, waitForRepairJob } from "./inline-repair.ts";

  let {
    repair,
    code,
    api,
    origin = { surface: "tools" },
    disabled = false,
    primary = false,
    onSubmitted,
    onRepaired,
  }: {
    repair: RepairHint;
    code?: string;
    api?: JobsApi;
    origin?: SubmissionOrigin;
    disabled?: boolean;
    primary?: boolean;
    onSubmitted?: (id: string) => void;
    onRepaired?: () => void;
  } = $props();

  const scope = new AbortController();
  let busy = $state(false);
  let jobId = $state("");
  let uncertain = $state(false);
  let notice = $state("");
  let noticeKind = $state<"status" | "alert">("status");

  const label = $derived(inlineRepairLabel(repair, code));
  const isIndex = $derived(repair.op === "reads/index" || repair.op === "vcf/index");

  onDestroy(() => {
    scope.abort();
  });

  async function runRepair() {
    if (disabled || busy || jobId) return;
    busy = true;
    notice = "";
    uncertain = false;
    const id = newJobId();
    const signal = AbortSignal.any([scope.signal, AbortSignal.timeout(15_000)]);
    try {
      try {
        const check = await estimate(repair.op, repair.params, signal, { id, origin });
        if (scope.signal.aborted) return;
        if (typeof check?.ready === "boolean" && !check.ready) {
          const blocking = check.diagnostics.find((item) => item.severity === "error") ?? check.diagnostics[0];
          noticeKind = "alert";
          notice = plainFailure(blocking, undefined, message("next.library.repair.runFailed"));
          return;
        }
      } catch (error) {
        if (scope.signal.aborted) return;
        if (!(error instanceof ApiError && error.status === 404)) {
          noticeKind = "alert";
          notice =
            error instanceof ApiError
              ? plainFailure(error, undefined, message("next.library.repair.runFailed"))
              : message("next.library.repair.runFailed");
          return;
        }
      }

      let startedId = id;
      try {
        const receipt = await start(repair.op, repair.params, id, AbortSignal.timeout(30_000), origin);
        startedId = receipt?.id || id;
      } catch (error) {
        if (scope.signal.aborted) return;
        if (error instanceof ApiError && error.status < 500 && error.code !== "job_id_in_use") {
          noticeKind = "alert";
          notice =
            error.code === "workspace_busy" || error.message === "workspaceMoveInProgress"
              ? text.indexWorkspaceBusy
              : plainFailure(error, undefined, message("next.library.repair.runFailed"));
          return;
        }
        const found = await lookupJob(id, signal).catch(() => undefined);
        if (scope.signal.aborted) return;
        uncertain = found?.op !== repair.op;
        startedId = id;
      }

      if (scope.signal.aborted) return;
      jobId = startedId;
      if (uncertain) {
        noticeKind = "alert";
        notice = isIndex ? text.indexUncertain : message("next.library.repair.runUncertain");
        return;
      }
      onSubmitted?.(startedId);
      if (!onRepaired) return;
      try {
        const outcome = await waitForRepairJob(startedId, scope.signal, api);
        if (scope.signal.aborted) return;
        if (outcome === "succeeded") {
          jobId = "";
          onRepaired();
        } else {
          noticeKind = "alert";
          notice = message("next.library.repair.runFinishedFailed");
        }
      } catch {
        if (scope.signal.aborted) return;
        noticeKind = "alert";
        notice = isIndex ? text.indexUncertain : message("next.library.repair.runUncertain");
      }
    } finally {
      busy = false;
    }
  }
</script>

{#if jobId}
  <span class="inline-repair-status" role={noticeKind}>
    {notice || (isIndex ? text.indexSubmitted : message("next.library.repair.runQueued"))}
  </span>
  <a class="ui-button" data-size="small" href={jobHref(jobId)}>
    {message("next.context.viewJob")}
  </a>
{:else}
  <button
    type="button"
    class="ui-button"
    data-size="small"
    data-kind={primary ? "primary" : undefined}
    disabled={disabled || busy}
    onclick={() => void runRepair()}
  >
    {busy ? text.indexChecking : label}
  </button>
  {#if notice}
    <span class="inline-repair-status" role={noticeKind}>{notice}</span>
  {/if}
{/if}

<style>
  .inline-repair-status {
    font-size: 13px;
    color: var(--c-text-2);
  }
</style>
