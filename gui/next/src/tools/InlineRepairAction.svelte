<script lang="ts">
  import { onDestroy, onMount, tick, untrack } from "svelte";
  import OnlineOnlyDialog from "../components/OnlineOnlyDialog.svelte";
  import { onlineOnlyName, type JobsApi, type OnlineOnlyApproval } from "../jobs/api.ts";
  import { plainFailure } from "../jobs/failure-advice.ts";
  import { jobHref } from "../jobs/format.ts";
  import type { SubmissionOrigin } from "../jobs/origin.ts";
  import { message } from "../locale.ts";
  import type { RepairHint } from "../repair.ts";
  import { text } from "../strings.ts";
  import { ApiError, estimate, newJobId, type Estimate } from "./api.ts";
  import {
    activeRepair,
    forgetActiveRepair,
    inflightRepair,
    inlineRepairLabel,
    inlineRepairQueuedMessage,
    isInPlaceRepair,
    isOnlineOnlyRefusal,
    isVerifyIndexRepair,
    repairJobError,
    repairKey,
    repairOnlineOnlyFromEstimate,
    submitRepairOnce,
    verifyRepairOutcome,
    waitForRepairJob,
    type RepairOnlineOnly,
    type RepairStartOutcome,
    type VerifyRepairOutcome,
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
    onVerified,
    onCancelled,
    onFailed,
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
    onVerified?: (outcome: VerifyRepairOutcome) => void;
    onCancelled?: () => void;
    onFailed?: (detail?: string) => void;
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
  let jobStatus = $state<"" | "queued" | "running">("");
  let onlineDialog = $state<HTMLDialogElement>();
  let pendingOnlineOnly = $state.raw<RepairOnlineOnly>();
  let notice = $state(
    restored?.state === "uncertain"
      ? untrack(() => repair.op === "reads/index" || repair.op === "vcf/index")
        ? text.indexUncertain
        : message("next.library.repair.runUncertain")
      : ""
  );
  let noticeKind = $state<"status" | "alert">(restored?.state === "uncertain" ? "alert" : "status");

  const label = $derived(inlineRepairLabel(repair, code));
  const fallbackName = $derived(repair.path.split(/[/\\]/).at(-1) || repair.path);
  const isIndex = $derived(repair.op === "reads/index" || repair.op === "vcf/index");
  const isVerify = $derived(isVerifyIndexRepair(repair));
  const displayedJobId = $derived(activeJobId || completedJobId);
  const isActive = $derived(busy || watching || Boolean(activeJobId) || Boolean(pendingOnlineOnly));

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

  async function openOnlineOnly(online: RepairOnlineOnly) {
    pendingOnlineOnly = online;
    await tick();
    if (scope.signal.aborted) {
      pendingOnlineOnly = undefined;
      return;
    }
    if (!onlineDialog?.open) onlineDialog?.showModal();
  }

  async function watchRepair(id: string, forKey: string) {
    setWatching(true);
    let terminalError = "";
    let verifiedOutcome: VerifyRepairOutcome = { refreshed: "unknown" };
    try {
      const outcome = await waitForRepairJob(id, scope.signal, api, 600, {
        onStatus: (status) => {
          if (status === "running" || status === "queued") jobStatus = status;
        },
        onTerminal: (job) => {
          terminalError = repairJobError(job) ?? "";
          if (isVerify) verifiedOutcome = verifyRepairOutcome(job);
        },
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
      jobStatus = "";
      activeJobId = "";
      activeKey = "";
      if (outcome === "succeeded") {
        if (isVerify && onVerified) {
          completedJobId = "";
          onVerified(verifiedOutcome);
        } else if (inPlace && onRepaired) {
          completedJobId = "";
          onRepaired();
        } else {
          completedJobId = id;
          noticeKind = "status";
          notice = message("next.ui.tools.toolRunStrip.done");
        }
      } else if (outcome === "cancelled") {
        completedJobId = "";
        noticeKind = "status";
        notice = isVerify
          ? message("next.library.repair.verifyCancelled")
          : message("next.library.repair.runFinishedFailed");
        onCancelled?.();
      } else {
        const failureText =
          terminalError ||
          message(isVerify ? "next.library.repair.verifyFailed" : "next.library.repair.runFinishedFailed");
        completedJobId = id;
        noticeKind = "alert";
        notice = failureText;
        onFailed?.(failureText);
      }
    } catch {
      if (scope.signal.aborted) return;
      setWatching(false);
      noticeKind = "alert";
      notice = isIndex ? text.indexUncertain : message("next.library.repair.runUncertain");
    }
  }

  async function attachToSubmission(
    promise: Promise<RepairStartOutcome>,
    requestKey: string,
    checkedPlan?: Estimate,
    onlineOnly?: OnlineOnlyApproval
  ) {
    const outcome = await promise;
    if (scope.signal.aborted) return;
    if (outcome.kind === "refused") {
      activeJobId = "";
      activeKey = "";
      if (isOnlineOnlyRefusal(outcome.error)) {
        const disclosed = outcome.error.onlineOnly;
        const online = disclosed
          ? {
              name: onlineOnlyName(outcome.error.message, fallbackName, disclosed.files),
              references: [...disclosed.references],
              digest: disclosed.digest,
              ...(onlineOnly ? { changed: true } : {}),
            }
          : ((checkedPlan && repairOnlineOnlyFromEstimate(checkedPlan, fallbackName, Boolean(onlineOnly))) ?? {
              name: onlineOnlyName(outcome.error.message, fallbackName),
              references: [...(checkedPlan?.online_only_references ?? [])],
              digest: checkedPlan?.online_only_digest,
              ...(onlineOnly ? { changed: true } : {}),
            });
        await openOnlineOnly(online);
        return;
      }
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

  async function runRepair(onlineOnly?: OnlineOnlyApproval) {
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
    jobStatus = "";
    notice = "";
    if (!onlineOnly) pendingOnlineOnly = undefined;
    const id = newJobId();
    const estimateSignal = AbortSignal.any([scope.signal, AbortSignal.timeout(15_000)]);
    let checkedPlan: Estimate | undefined;
    try {
      // Skip redundant preflight when submitting a server-bound online-only approval digest;
      // the server validates the digest and all preflight constraints atomically on start().
      if (!onlineOnly?.digest) {
        try {
          const check = await estimate(repair.op, repair.params, estimateSignal, { id, origin });
          if (scope.signal.aborted) return;
          checkedPlan = check;
          if (typeof check?.ready === "boolean" && !check.ready) {
            const blocking = check.diagnostics.find((item) => item.severity === "error") ?? check.diagnostics[0];
            noticeKind = "alert";
            notice = plainFailure(blocking, undefined, message("next.library.repair.runFailed"));
            return;
          }
          if (!onlineOnly && check) {
            const online = repairOnlineOnlyFromEstimate(check, fallbackName);
            if (online) {
              await openOnlineOnly(online);
              return;
            }
          }
        } catch (error) {
          if (scope.signal.aborted) return;
          if (!(error instanceof ApiError && error.status === 404)) {
            showRefusedError(error);
            return;
          }
        }
      }

      // Re-check shared reservations after async estimate so a concurrent launch cannot POST twice.
      const concurrentInflight = inflightRepair(requestKey);
      if (concurrentInflight) {
        await attachToSubmission(concurrentInflight, requestKey, checkedPlan, onlineOnly);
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

      const submission = submitRepairOnce(requestKey, repair, id, origin, onlineOnly);
      await attachToSubmission(submission, requestKey, checkedPlan, onlineOnly);
    } finally {
      busy = false;
    }
  }
</script>

{#if displayedJobId}
  <span class="inline-repair-status" role={noticeKind}>
    {notice ||
      (jobStatus === "running" ? message("next.ui.tools.toolRunStrip.running") : inlineRepairQueuedMessage(repair))}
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
{#if pendingOnlineOnly}
  <OnlineOnlyDialog
    bind:dialog={onlineDialog}
    name={pendingOnlineOnly.name}
    references={pendingOnlineOnly.references}
    changed={pendingOnlineOnly.changed}
    confirm={() => {
      const approval = { digest: pendingOnlineOnly?.digest };
      pendingOnlineOnly = undefined;
      void runRepair(approval);
    }}
    onClose={() => {
      pendingOnlineOnly = undefined;
    }}
  />
{/if}

<style>
  .inline-repair-status {
    font-size: 13px;
    color: var(--c-text-2);
  }
</style>
