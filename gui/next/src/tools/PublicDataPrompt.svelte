<script module lang="ts">
  import { SvelteSet } from "svelte/reactivity";

  const launching = new SvelteSet<string>();
</script>

<script lang="ts">
  import { onDestroy, onMount, untrack } from "svelte";
  import UseTypeNotice from "../components/UseTypeNotice.svelte";
  import { desktopLocation } from "../desktop-location.ts";
  import type { JobsApi } from "../jobs/api.ts";
  import type { DownloadConsent as Consent } from "../jobs/consent.ts";
  import DownloadConsent from "../jobs/DownloadConsent.svelte";
  import { jobHref } from "../jobs/format.ts";
  import type { SubmissionOrigin } from "../jobs/origin.ts";
  import { activeLocale, message } from "../locale.ts";
  import { downloadReference, ReferenceRequestError } from "../references/api.ts";
  import { referenceText } from "../references/strings.ts";
  import { disallowedUse } from "../use-type.ts";
  import type { Diagnostic, PublicDownloadTarget } from "./api.ts";
  import { formText } from "./form-text.ts";
  import {
    blocksDownloadAndRun,
    checkPendingDownload,
    forgetUnresolvedDownload,
    isTerminalDownloadStatus,
    rememberUnresolvedDownload,
    selectionFor,
    selectionKey,
    unresolvedDownload,
    waitForDownload,
  } from "./public-data.ts";
  import type { Params } from "./schema.ts";

  let {
    target,
    params,
    origin,
    api,
    disabled = false,
    diagnostics = [],
    onApproving,
    onRecoveryMissing,
    primary = false,
    onStarted,
    onDownloaded,
    onPendingChange,
    onInteractionChange,
  }: {
    target: PublicDownloadTarget;
    params?: Params;
    origin?: SubmissionOrigin;
    api?: JobsApi;
    disabled?: boolean;
    diagnostics?: readonly Diagnostic[];
    onApproving?: () => void;
    onRecoveryMissing?: () => void;
    primary?: boolean;
    onStarted?: (id: string) => void;
    onDownloaded?: () => void;
    onPendingChange?: (pending: boolean) => void;
    onInteractionChange?: (active: boolean) => void;
  } = $props();

  const scope = new AbortController();
  let consent = $state<Consent>();
  let busy = $state(false);
  const key = $derived(selectionKey(selectionFor(target, params)));
  // A recheck or edit recreates this prompt: restore a download it left unresolved.
  const restored = untrack(() => unresolvedDownload(key));
  let downloadingId = $state("");
  let downloadingKey = "";
  let pendingId = $state(restored ?? "");
  let pendingKey = restored ? untrack(() => key) : "";
  let notice = $state("");
  let noticeKind = $state<"status" | "alert">("status");

  function active() {
    return Boolean(pendingId || downloadingId);
  }

  $effect(() => {
    if (!onInteractionChange || !(busy || consent || active())) return;
    const reportInteraction = onInteractionChange;
    reportInteraction(true);
    return () => reportInteraction(false);
  });

  function report(wasActive: boolean) {
    if (wasActive !== active()) onPendingChange?.(!wasActive);
  }

  function setPending(id: string, forKey = key) {
    const wasActive = active();
    if (pendingId) forgetUnresolvedDownload(pendingKey, pendingId);
    pendingId = id;
    pendingKey = id ? forKey : "";
    if (id) rememberUnresolvedDownload(forKey, id);
    report(wasActive);
  }

  function setDownloading(id: string, forKey = key) {
    const wasActive = active();
    if (downloadingId) forgetUnresolvedDownload(downloadingKey, downloadingId);
    downloadingId = id;
    downloadingKey = id ? forKey : "";
    if (id) rememberUnresolvedDownload(forKey, id);
    report(wasActive);
  }

  // An unconfirmed download stays unresolved, so keep its recovery offered.
  function downloadUncertain() {
    const id = downloadingId;
    const idKey = downloadingKey;
    setDownloading("");
    setPending(id, idKey);
  }

  const { useType } = desktopLocation();
  const restriction = $derived(
    target.kind === "resource" ? disallowedUse(target.id, useType(), activeLocale()) : undefined
  );
  const isAnalysis = $derived(target.kind === "analysis");
  const unavailable = $derived(
    disabled || Boolean(restriction) || (isAnalysis && !params) || blocksDownloadAndRun(target, diagnostics)
  );
  const buttonLabel = $derived(
    isAnalysis ? message("next.tools.reviewDownloadAndRun") : message("next.references.reviewDownload")
  );
  const dialogTitle = $derived(
    isAnalysis ? message("next.tools.reviewDownloadAndRunTitle") : referenceText.reviewTitle(target.label)
  );
  const acceptLabel = $derived(isAnalysis ? message("next.tools.allowDownloadAndRun") : referenceText.startDownload);

  onMount(() => {
    if (pendingId) onPendingChange?.(true);
  });

  onDestroy(() => {
    scope.abort();
    if (active()) onPendingChange?.(false);
  });

  async function trackDownload(id: string, forKey: string) {
    if (!api) {
      onDownloaded?.();
      return;
    }
    setDownloading(id, forKey);
    const result = await waitForDownload(api, id, scope.signal);
    if (scope.signal.aborted) return;
    setDownloading("");
    if (result === "succeeded") {
      onDownloaded?.();
    } else {
      noticeKind = "alert";
      notice = message("next.tools.downloadFailed");
    }
  }

  async function requestDownload(approval?: string) {
    if (unavailable || busy || downloadingId || pendingId) return;
    const requestKey = key;
    const unresolved = unresolvedDownload(requestKey);
    if (unresolved) {
      setPending(unresolved, requestKey);
      noticeKind = "alert";
      notice = message("next.tools.downloadUncertain");
      return;
    }
    busy = true;
    notice = "";
    if (approval) {
      if (isAnalysis) onApproving?.();
      rememberUnresolvedDownload(requestKey, approval);
      launching.add(approval);
    }
    try {
      // Unlike a review, an approved POST can start a job after this prompt is gone.
      const outcome = await downloadReference(
        selectionFor(target, params),
        approval,
        approval ? undefined : scope.signal,
        isAnalysis && approval ? origin : undefined
      ).finally(() => {
        if (approval) launching.delete(approval);
      });
      if (approval && (outcome.kind === "installed" || outcome.kind === "review")) {
        forgetUnresolvedDownload(requestKey, approval);
      }
      if (scope.signal.aborted) return;
      if (outcome.kind === "installed") {
        consent = undefined;
        onDownloaded?.();
        return;
      }
      if (outcome.kind === "review") {
        consent = outcome.consent;
        return;
      }
      if (outcome.kind === "uncertain") {
        consent = undefined;
        if (approval) setPending(approval, requestKey);
        noticeKind = "alert";
        notice = message("next.tools.downloadUncertain");
        return;
      }
      consent = undefined;
      if (isAnalysis) {
        onStarted?.(outcome.id);
        if (approval) forgetUnresolvedDownload(requestKey, approval);
        return;
      }
      if (approval) forgetUnresolvedDownload(requestKey, approval);
      await trackDownload(outcome.id, requestKey);
    } catch (error) {
      const refused = error instanceof ReferenceRequestError && error.status < 500 && error.code !== "job_id_in_use";
      if (approval && refused) forgetUnresolvedDownload(requestKey, approval);
      if (scope.signal.aborted) return;
      consent = undefined;
      if (downloadingId) {
        downloadUncertain();
        noticeKind = "alert";
        notice = message("next.tools.downloadUncertain");
        return;
      }
      if (approval && !refused) {
        setPending(approval, requestKey);
        noticeKind = "alert";
        notice = message("next.tools.downloadUncertain");
        return;
      }
      noticeKind = "alert";
      notice =
        error instanceof ReferenceRequestError && error.code === "analysis_download_unavailable"
          ? message("next.tools.downloadUnavailable")
          : error instanceof ReferenceRequestError && error.message
            ? error.message
            : message("next.tools.downloadReviewFailed");
    } finally {
      busy = false;
    }
  }

  async function recoverPending() {
    if (busy || !pendingId) return;
    const id = pendingId;
    const idKey = pendingKey;
    // A lookup can return 404 before the launch reaches the job server.
    const wasLaunching = launching.has(id);
    busy = true;
    notice = "";
    try {
      const result = await checkPendingDownload(id, scope.signal, api);
      if (scope.signal.aborted) return;
      if (result.kind === "missing" && !wasLaunching) {
        setPending("");
        onRecoveryMissing?.();
        return;
      }
      if (result.kind !== "found") {
        noticeKind = "alert";
        notice = formText.couldNotConfirmTheJobCheck;
        return;
      }
      if (isAnalysis) {
        onStarted?.(id);
        setPending("");
        return;
      }
      setPending("");
      if (result.job.status === "succeeded") {
        onDownloaded?.();
        return;
      }
      if (isTerminalDownloadStatus(result.job.status)) {
        noticeKind = "alert";
        notice = message("next.tools.downloadFailed");
        return;
      }
      await trackDownload(id, idKey);
    } catch {
      if (scope.signal.aborted) return;
      if (downloadingId) downloadUncertain();
      noticeKind = "alert";
      notice = formText.couldNotConfirmTheJobCheck;
    } finally {
      busy = false;
    }
  }
</script>

{#if downloadingId}
  <span class="public-data-status" role="status">
    {message("next.tools.downloadingData", { label: target.label })}
  </span>
  <a class="ui-button" data-size="small" href={jobHref(downloadingId)}>
    {message("next.ui.tools.toolRunStrip.view-job")}
  </a>
{:else if pendingId}
  <button type="button" class="ui-button" data-size="small" disabled={busy} onclick={() => void recoverPending()}>
    {formText.findSubmittedJob}
  </button>
{:else}
  <button
    type="button"
    class="ui-button"
    data-size="small"
    data-kind={primary ? "primary" : undefined}
    disabled={unavailable || busy}
    onclick={() => void requestDownload()}
  >
    {buttonLabel}
  </button>
{/if}

{#if restriction}
  <UseTypeNotice restrictions={[restriction]} compact />
{/if}

{#if notice}
  <span class="public-data-notice" role={noticeKind}>{notice}</span>
{/if}

{#if consent}
  <DownloadConsent
    {consent}
    analysis={isAnalysis}
    title={dialogTitle}
    {acceptLabel}
    {busy}
    dismiss={() => {
      consent = undefined;
    }}
    accept={(approval: string) => void requestDownload(approval)}
  />
{/if}

<style>
  .public-data-status,
  .public-data-notice {
    font-size: 13px;
    color: var(--c-text-2);
  }
</style>
