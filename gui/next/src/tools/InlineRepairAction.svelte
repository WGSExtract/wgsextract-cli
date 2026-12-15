<script lang="ts">
  import { onDestroy, onMount, untrack } from "svelte";
  import type { JobsApi } from "../jobs/api.ts";
  import { plainFailure } from "../jobs/failure-advice.ts";
  import { jobHref } from "../jobs/format.ts";
  import type { SubmissionOrigin } from "../jobs/origin.ts";
  import { message } from "../locale.ts";
  import type { RepairHint } from "../repair.ts";
  import { text } from "../strings.ts";
  import { ApiError, estimate, lookupJob, newJobId, start } from "./api.ts";
  import {
    activeRepair,
    forgetActiveRepair,
    inlineRepairLabel,
    isInPlaceRepair,
    rememberActiveRepair,
    repairKey,
    waitForRepairJob,
  } from "./inline-repair.ts";

  let {
    repair,
    code,
    api,
    origin = { surface: "tools" },
    disabled = false,
    primary = false,
    onSubmitted,
    onRepaired,
    onPendingChange,
    onInteractionChange,
  }: {
    repair: RepairHint;
    code?: string;
    api?: JobsApi;
    origin?: SubmissionOrigin;
    disabled?: boolean;
    primary?: boolean;
    onSubmitted?: (id: string) => void;
    onRepaired?: () => void;
    onPendingChange?: (pending: boolean) => void;
    onInteractionChange?: (active: boolean) => void;
  } = $props();

  const scope = new AbortController();
  const key = $derived(repairKey(repair));
  const inPlace = $derived(isInPlaceRepair(repair));
  const restored = untrack(() => activeRepair(key));
  let busy = $state(false);
  let jobId = $state(restored?.id ?? "");
  let activeKey = restored ? untrack(() => key) : "";
  let uncertain = $state(restored?.uncertain ?? false);
  let watching = $state(false);
  let notice = $state(
    restored?.uncertain
      ? untrack(() => repair.op === "reads/index" || repair.op === "vcf/index")
        ? text.indexUncertain
        : message("next.library.repair.runUncertain")
      : ""
  );
  let noticeKind = $state<"status" | "alert">(restored?.uncertain ? "alert" : "status");

  const label = $derived(inlineRepairLabel(repair, code));
  const isIndex = $derived(repair.op === "reads/index" || repair.op === "vcf/index");

  $effect(() => {
    if (!onInteractionChange || !(busy || watching || Boolean(jobId))) return;
    const reportInteraction = onInteractionChange;
    reportInteraction(true);
    return () => reportInteraction(false);
  });

  function setWatching(next: boolean) {
    if (watching === next) return;
    watching = next;
    onPendingChange?.(next);
  }

  async function watchInPlaceRepair(id: string, forKey: string) {
    if (!inPlace || !onRepaired) return;
    setWatching(true);
    try {
      const outcome = await waitForRepairJob(id, scope.signal, api);
      if (scope.signal.aborted) return;
      forgetActiveRepair(forKey, id);
      setWatching(false);
      if (outcome === "succeeded") {
        jobId = "";
        activeKey = "";
        onRepaired();
      } else {
        noticeKind = "alert";
        notice = message("next.library.repair.runFinishedFailed");
      }
    } catch {
      if (scope.signal.aborted) return;
      setWatching(false);
      noticeKind = "alert";
      notice = isIndex ? text.indexUncertain : message("next.library.repair.runUncertain");
    }
  }

  onMount(() => {
    if (jobId && !uncertain && inPlace && onRepaired) {
      void watchInPlaceRepair(jobId, activeKey);
    }
  });

  onDestroy(() => {
    scope.abort();
    if (watching) onPendingChange?.(false);
  });

  async function runRepair() {
    if (disabled || busy || jobId) return;
    const requestKey = key;
    const existing = activeRepair(requestKey);
    if (existing) {
      jobId = existing.id;
      activeKey = requestKey;
      uncertain = existing.uncertain;
      if (existing.uncertain) {
        noticeKind = "alert";
        notice = isIndex ? text.indexUncertain : message("next.library.repair.runUncertain");
      } else if (inPlace && onRepaired) {
        void watchInPlaceRepair(existing.id, requestKey);
      }
      return;
    }
    busy = true;
    notice = "";
    uncertain = false;
    const id = newJobId();
    const estimateSignal = AbortSignal.any([scope.signal, AbortSignal.timeout(15_000)]);
    try {
      try {
        const check = await estimate(repair.op, repair.params, estimateSignal, { id, origin });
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
        // Use a fresh timeout for receipt lookup, independent of the earlier estimate signal.
        const lookupSignal = AbortSignal.any([scope.signal, AbortSignal.timeout(10_000)]);
        const found = await lookupJob(id, lookupSignal).catch(() => undefined);
        if (scope.signal.aborted) return;
        uncertain = found?.op !== repair.op;
        startedId = id;
      }

      if (scope.signal.aborted) return;
      rememberActiveRepair(requestKey, startedId, uncertain);
      jobId = startedId;
      activeKey = requestKey;
      if (uncertain) {
        noticeKind = "alert";
        notice = isIndex ? text.indexUncertain : message("next.library.repair.runUncertain");
        return;
      }
      onSubmitted?.(startedId);
      // Only in-place repairs can safely re-run or recheck the original input path.
      // Copy-producing repairs (reads/sort, vcf/sort, vcf/compress) retain the job link.
      if (inPlace && onRepaired) {
        await watchInPlaceRepair(startedId, requestKey);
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
