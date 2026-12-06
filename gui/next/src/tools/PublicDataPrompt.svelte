<script lang="ts">
  import { onDestroy } from "svelte";
  import type { JobsApi } from "../jobs/api.ts";
  import type { DownloadConsent as Consent } from "../jobs/consent.ts";
  import DownloadConsent from "../jobs/DownloadConsent.svelte";
  import { jobHref } from "../jobs/format.ts";
  import type { SubmissionOrigin } from "../jobs/origin.ts";
  import { message } from "../locale.ts";
  import { downloadReference, ReferenceRequestError } from "../references/api.ts";
  import { referenceText } from "../references/strings.ts";
  import type { PublicDownloadTarget } from "./api.ts";
  import { formText } from "./form-text.ts";
  import { checkPendingDownload, isTerminalDownloadStatus, selectionFor, waitForDownload } from "./public-data.ts";
  import type { Params } from "./schema.ts";

  let {
    target,
    params,
    origin,
    api,
    disabled = false,
    primary = false,
    onStarted,
    onDownloaded,
    onPendingChange,
  }: {
    target: PublicDownloadTarget;
    params?: Params;
    origin?: SubmissionOrigin;
    api?: JobsApi;
    disabled?: boolean;
    primary?: boolean;
    onStarted?: (id: string) => void;
    onDownloaded?: () => void;
    onPendingChange?: (pending: boolean) => void;
  } = $props();

  const scope = new AbortController();
  let consent = $state<Consent>();
  let busy = $state(false);
  let downloadingId = $state("");
  let pendingId = $state("");
  let notice = $state("");
  let noticeKind = $state<"status" | "alert">("status");

  function setPending(id: string) {
    const wasPending = Boolean(pendingId);
    const isPending = Boolean(id);
    pendingId = id;
    if (wasPending !== isPending) onPendingChange?.(isPending);
  }

  const isAnalysis = $derived(target.kind === "analysis");
  const buttonLabel = $derived(
    isAnalysis ? message("next.tools.reviewDownloadAndRun") : message("next.references.reviewDownload")
  );
  const dialogTitle = $derived(
    isAnalysis ? message("next.tools.reviewDownloadAndRunTitle") : referenceText.reviewTitle(target.label)
  );
  const acceptLabel = $derived(isAnalysis ? message("next.tools.allowDownloadAndRun") : referenceText.startDownload);

  onDestroy(() => {
    scope.abort();
    if (pendingId) onPendingChange?.(false);
  });

  async function trackDownload(id: string) {
    downloadingId = id;
    if (!api) {
      downloadingId = "";
      onDownloaded?.();
      return;
    }
    const result = await waitForDownload(api, id, scope.signal);
    if (scope.signal.aborted) return;
    downloadingId = "";
    if (result === "succeeded") {
      onDownloaded?.();
    } else {
      noticeKind = "alert";
      notice = message("next.tools.downloadFailed");
    }
  }

  async function requestDownload(approval?: string) {
    if (busy || downloadingId || pendingId) return;
    if (isAnalysis && !params) return;
    busy = true;
    notice = "";
    try {
      const selection = selectionFor(target, params);
      const outcome = await downloadReference(
        selection,
        approval,
        scope.signal,
        isAnalysis && approval ? origin : undefined
      );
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
        if (approval) setPending(approval);
        noticeKind = "alert";
        notice = message("next.tools.downloadUncertain");
        return;
      }
      consent = undefined;
      if (isAnalysis) {
        onStarted?.(outcome.id);
        return;
      }
      await trackDownload(outcome.id);
    } catch (error) {
      if (scope.signal.aborted) return;
      consent = undefined;
      if (downloadingId) {
        const activeId = downloadingId;
        downloadingId = "";
        setPending(activeId);
        noticeKind = "alert";
        notice = message("next.tools.downloadUncertain");
        return;
      }
      if (approval && !(error instanceof ReferenceRequestError && error.status < 500)) {
        setPending(approval);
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
    busy = true;
    notice = "";
    try {
      const result = await checkPendingDownload(id, scope.signal, api);
      if (scope.signal.aborted) return;
      if (result.kind === "missing") {
        setPending("");
        return;
      }
      if (result.kind === "uncertain") {
        noticeKind = "alert";
        notice = formText.couldNotConfirmTheJobCheck;
        return;
      }
      setPending("");
      if (isAnalysis) {
        onStarted?.(id);
        return;
      }
      if (result.job.status === "succeeded") {
        onDownloaded?.();
        return;
      }
      if (isTerminalDownloadStatus(result.job.status)) {
        noticeKind = "alert";
        notice = message("next.tools.downloadFailed");
        return;
      }
      await trackDownload(id);
    } catch {
      if (scope.signal.aborted) return;
      if (downloadingId) {
        const activeId = downloadingId;
        downloadingId = "";
        setPending(activeId);
      }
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
    disabled={disabled || busy || (isAnalysis && !params)}
    onclick={() => void requestDownload()}
  >
    {buttonLabel}
  </button>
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
