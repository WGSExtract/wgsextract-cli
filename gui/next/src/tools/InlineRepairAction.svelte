<script lang="ts">
  import { onDestroy, onMount, untrack } from "svelte";
  import type { JobsApi } from "../jobs/api.ts";
  import { plainFailure } from "../jobs/failure-advice.ts";
  import { jobHref } from "../jobs/format.ts";
  import type { SubmissionOrigin } from "../jobs/origin.ts";
  import { message } from "../locale.ts";
  import type { RepairHint } from "../repair.ts";
  import { text } from "../strings.ts";
  import { ApiError, estimate, newJobId } from "./api.ts";
  import {
    activeRepair,
    forgetActiveRepair,
    inflightRepair,
    inlineRepairLabel,
    isInPlaceRepair,
    repairKey,
    submitRepairOnce,
    waitForRepairJob,
    type RepairStartOutcome,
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
  let busy = $state(restored?.state === "submitting");
  let activeJobId = $state(restored && restored.state !== "submitting" ? restored.id : "");
  let completedJobId = $state("");
  let activeKey = restored ? untrack(() => key) : "";
  let watching = $state(false);
  let notice = $state(
    restored?.state === "uncertain"
      ? untrack(() => repair.op === "reads/index" || repair.op === "vcf/index")
        ? text.indexUncertain
        : message("next.library.repair.runUncertain")
      : ""
  );
  let noticeKind = $state<"status" | "alert">(restored?.state === "uncertain" ? "alert" : "status");

  const label = $derived(inlineRepairLabel(repair, code));
  const isIndex = $derived(repair.op === "reads/index" || repair.op === "vcf/index");
  const displayedJobId = $derived(activeJobId || completedJobId);
  const isActive = $derived(busy || watching || Boolean(activeJobId));

  $effect(() => {
    if (!onInteractionChange || !isActive) return;
    const reportInteraction = onInteractionChange;
    reportInteraction(true);
    return () => reportInteraction(false);
  });

  function setWatching(next: boolean) {
    if (watching === next) return;
    watching = next;
    onPendingChange?.(next);
  }

  function showRefusedError(error: unknown) {
    noticeKind = "alert";
    notice =
      error instanceof ApiError && (error.code === "workspace_busy" || error.message === "workspaceMoveInProgress")
        ? text.indexWorkspaceBusy
        : error instanceof ApiError
          ? plainFailure(error, undefined, message("next.library.repair.runFailed"))
          : message("next.library.repair.runFailed");
  }

  async function watchRepair(id: string, forKey: string) {
    setWatching(true);
    try {
      const outcome = await waitForRepairJob(id, scope.signal, api, 600, {
        onTransientError: () => {
          noticeKind = "alert";
          notice = isIndex ? text.indexUncertain : message("next.library.repair.runUncertain");
        },
        onRecovered: () => {
          noticeKind = "status";
          notice = "";
        },
      });
      if (scope.signal.aborted) return;
      // Retire shared active state and release focus-refresh suppression on every terminal outcome.
      forgetActiveRepair(forKey, id);
      setWatching(false);
      activeJobId = "";
      activeKey = "";
      if (outcome === "succeeded") {
        // Only in-place repairs can safely re-run or recheck the original input path.
        // Copy-producing repairs (reads/sort, vcf/sort, vcf/compress) retain their completed link.
        if (inPlace && onRepaired) {
          completedJobId = "";
          onRepaired();
        } else {
          completedJobId = id;
          noticeKind = "status";
          notice = message("next.ui.tools.toolRunStrip.done");
        }
      } else {
        completedJobId = id;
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

  async function attachToSubmission(promise: Promise<RepairStartOutcome>, requestKey: string) {
    const outcome = await promise;
    if (scope.signal.aborted) return;
    if (outcome.kind === "refused") {
      activeJobId = "";
      activeKey = "";
      showRefusedError(outcome.error);
      return;
    }
    activeJobId = outcome.id;
    activeKey = requestKey;
    if (outcome.kind === "uncertain") {
      noticeKind = "alert";
      notice = isIndex ? text.indexUncertain : message("next.library.repair.runUncertain");
      return;
    }
    onSubmitted?.(outcome.id);
    await watchRepair(outcome.id, requestKey);
  }

  onMount(() => {
    const current = activeRepair(activeKey || key);
    if (!current) {
      busy = false;
      activeJobId = "";
      return;
    }
    const forKey = activeKey || key;
    if (current.state === "submitting") {
      const inflight = inflightRepair(forKey);
      if (inflight) {
        busy = true;
        void attachToSubmission(inflight, forKey).finally(() => {
          busy = false;
        });
      } else {
        busy = false;
      }
    } else if (current.state === "running") {
      activeJobId = current.id;
      void watchRepair(current.id, forKey);
    }
  });

  onDestroy(() => {
    scope.abort();
    if (watching) onPendingChange?.(false);
  });

  async function runRepair() {
    if (disabled || busy || activeJobId) return;
    const requestKey = key;
    const inflight = inflightRepair(requestKey);
    if (inflight) {
      busy = true;
      try {
        await attachToSubmission(inflight, requestKey);
      } finally {
        busy = false;
      }
      return;
    }
    const existing = activeRepair(requestKey);
    if (existing) {
      activeJobId = existing.id;
      activeKey = requestKey;
      if (existing.state === "uncertain") {
        noticeKind = "alert";
        notice = isIndex ? text.indexUncertain : message("next.library.repair.runUncertain");
      } else if (existing.state === "running") {
        void watchRepair(existing.id, requestKey);
      }
      return;
    }
    busy = true;
    completedJobId = "";
    notice = "";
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
          showRefusedError(error);
          return;
        }
      }

      // Re-check shared reservations after async estimate so a concurrent launch cannot POST twice.
      const concurrentInflight = inflightRepair(requestKey);
      if (concurrentInflight) {
        await attachToSubmission(concurrentInflight, requestKey);
        return;
      }
      const concurrentActive = activeRepair(requestKey);
      if (concurrentActive) {
        activeJobId = concurrentActive.id;
        activeKey = requestKey;
        if (concurrentActive.state === "uncertain") {
          noticeKind = "alert";
          notice = isIndex ? text.indexUncertain : message("next.library.repair.runUncertain");
        } else if (concurrentActive.state === "running") {
          await watchRepair(concurrentActive.id, requestKey);
        }
        return;
      }

      const submission = submitRepairOnce(requestKey, repair, id, origin);
      await attachToSubmission(submission, requestKey);
    } finally {
      busy = false;
    }
  }
</script>

{#if displayedJobId}
  <span class="inline-repair-status" role={noticeKind}>
    {notice || (isIndex ? text.indexSubmitted : message("next.library.repair.runQueued"))}
  </span>
  <a class="ui-button" data-size="small" href={jobHref(displayedJobId)}>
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
