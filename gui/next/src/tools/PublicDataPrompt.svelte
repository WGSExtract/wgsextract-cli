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
  import { selectionFor, waitForDownload } from "./public-data.ts";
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
  }: {
    target: PublicDownloadTarget;
    params?: Params;
    origin?: SubmissionOrigin;
    api?: JobsApi;
    disabled?: boolean;
    primary?: boolean;
    onStarted?: (id: string) => void;
    onDownloaded?: () => void;
  } = $props();

  const scope = new AbortController();
  let consent = $state<Consent>();
  let busy = $state(false);
  let downloadingId = $state("");
  let notice = $state("");
  let noticeKind = $state<"status" | "alert">("status");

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
  });

  async function requestDownload(approval?: string) {
    if (busy || downloadingId) return;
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
        noticeKind = "alert";
        notice = message("next.tools.downloadUncertain");
        return;
      }
      consent = undefined;
      if (isAnalysis) {
        onStarted?.(outcome.id);
        return;
      }
      downloadingId = outcome.id;
      if (!api) {
        onDownloaded?.();
        return;
      }
      const result = await waitForDownload(api, outcome.id, scope.signal);
      if (scope.signal.aborted) return;
      downloadingId = "";
      if (result === "succeeded") {
        onDownloaded?.();
      } else {
        noticeKind = "alert";
        notice = message("next.tools.downloadFailed");
      }
    } catch (error) {
      if (scope.signal.aborted) return;
      downloadingId = "";
      consent = undefined;
      noticeKind = "alert";
      notice =
        error instanceof ReferenceRequestError && error.message
          ? error.message
          : message("next.tools.downloadReviewFailed");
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
