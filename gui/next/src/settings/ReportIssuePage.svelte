<script lang="ts">
  import { onDestroy } from "svelte";
  import { Camera, Copy, Download, ImagePlus, Trash2 } from "@lucide/svelte";
  import FailureNotice from "../jobs/FailureNotice.svelte";
  import { bytes as formatBytes } from "../jobs/format.ts";
  import { message } from "../locale.ts";
  import { text } from "../strings.ts";
  import type { DesktopSettings } from "./api.ts";
  import ProblemReport from "./ProblemReport.svelte";
  import {
    captureScreenPng,
    copyScreenshotToClipboard,
    createScreenshotEntry,
    extractClipboardImageFiles,
    isScreenCaptureDismissedError,
    MAX_SCREENSHOT_BYTES,
    MAX_SCREENSHOTS,
    pngDownloadFilename,
    readImageDimensions,
    revokeAllScreenshotUrls,
    revokeScreenshotUrl,
    SCREENSHOT_FILE_ACCEPT,
    supportsClipboardImageWrite,
    supportsScreenCapture,
    toPngBlob,
    validateScreenshotBlob,
    type ReportScreenshot,
    type ScreenshotSource,
    type ScreenshotValidationError,
  } from "./problem-report-screenshots.ts";
  import { settingsText as t } from "./strings.ts";

  let {
    state: settings,
    failed,
    retry,
  }: {
    state?: DesktopSettings;
    failed: boolean;
    retry: () => void;
  } = $props();

  const canCaptureScreen = supportsScreenCapture();
  const canCopyImage = supportsClipboardImageWrite();
  const maxSizeLabel = $derived(formatBytes(MAX_SCREENSHOT_BYTES));

  let screenshots = $state<ReportScreenshot[]>([]);
  let screenshotError = $state<string>();
  let capturing = $state(false);
  let copyFeedback = $state<Record<string, "done" | "failed">>({});
  let fileInput: HTMLInputElement | undefined = $state();
  let nextIndex = 0;
  let destroyed = false;

  onDestroy(() => {
    destroyed = true;
    revokeAllScreenshotUrls(screenshots);
  });

  function validationMessage(error: ScreenshotValidationError): string {
    switch (error) {
      case "unsupported_type":
        return t.reportScreenshotErrorType;
      case "too_large":
        return t.reportScreenshotErrorSize(maxSizeLabel);
      case "empty_file":
        return t.reportScreenshotErrorEmpty;
      case "limit_reached":
        return t.reportScreenshotErrorLimit(MAX_SCREENSHOTS);
    }
  }

  function populateDimensions(shot: ReportScreenshot) {
    if (shot.width && shot.height) return;
    void readImageDimensions(shot.objectUrl).then((dims) => {
      if (destroyed || !dims) return;
      screenshots = screenshots.map((item) =>
        item.id === shot.id ? { ...item, width: dims.width, height: dims.height } : item
      );
    });
  }

  function attachBlobs(
    items: readonly { blob: Blob; name?: string; width?: number; height?: number }[],
    source: ScreenshotSource
  ) {
    screenshotError = undefined;
    let firstError: ScreenshotValidationError | undefined;
    for (const item of items) {
      const error = validateScreenshotBlob(item.blob, screenshots.length);
      if (error) {
        firstError ??= error;
        if (error === "limit_reached") break;
        continue;
      }
      nextIndex += 1;
      const entry = createScreenshotEntry({
        blob: item.blob,
        name: item.name,
        source,
        index: nextIndex,
        width: item.width,
        height: item.height,
      });
      screenshots = [...screenshots, entry];
      populateDimensions(entry);
    }
    if (firstError) {
      screenshotError = validationMessage(firstError);
    }
  }

  function onFilesSelected(event: Event & { currentTarget: HTMLInputElement }) {
    const selected = event.currentTarget.files ? [...event.currentTarget.files] : [];
    event.currentTarget.value = "";
    if (selected.length === 0) return;
    attachBlobs(
      selected.map((file) => ({ blob: file, name: file.name })),
      "file"
    );
  }

  function handlePaste(event: ClipboardEvent) {
    if (!settings || settings.remote) return;
    const files = extractClipboardImageFiles(event.clipboardData);
    if (files.length === 0) return;
    event.preventDefault();
    attachBlobs(
      files.map((file) => ({ blob: file, name: file.name || undefined })),
      "paste"
    );
  }

  async function captureScreen() {
    if (capturing || screenshots.length >= MAX_SCREENSHOTS) return;
    capturing = true;
    screenshotError = undefined;
    try {
      const captured = await captureScreenPng();
      if (destroyed) return;
      attachBlobs([{ blob: captured.blob, width: captured.width, height: captured.height }], "capture");
    } catch (error) {
      if (!destroyed && !isScreenCaptureDismissedError(error)) {
        screenshotError = t.reportScreenshotCaptureError;
      }
    } finally {
      capturing = false;
    }
  }

  async function copyScreenshot(shot: ReportScreenshot) {
    try {
      await copyScreenshotToClipboard(shot.blob);
      if (!destroyed) copyFeedback = { ...copyFeedback, [shot.id]: "done" };
    } catch {
      if (!destroyed) copyFeedback = { ...copyFeedback, [shot.id]: "failed" };
    }
  }

  async function saveScreenshotAsPng(event: MouseEvent, shot: ReportScreenshot) {
    if (shot.mimeType === "image/png") return;
    event.preventDefault();
    try {
      const pngBlob = await toPngBlob(shot.blob);
      if (destroyed) return;
      const tempUrl = URL.createObjectURL(pngBlob);
      const link = document.createElement("a");
      link.href = tempUrl;
      link.download = pngDownloadFilename(shot.name);
      document.body.append(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(tempUrl), 0);
    } catch {
      screenshotError = t.reportScreenshotErrorType;
    }
  }

  function removeScreenshot(id: string) {
    const target = screenshots.find((item) => item.id === id);
    if (!target) return;
    revokeScreenshotUrl(target);
    screenshots = screenshots.filter((item) => item.id !== id);
    if (Object.hasOwn(copyFeedback, id)) {
      const nextFeedback = { ...copyFeedback };
      delete nextFeedback[id];
      copyFeedback = nextFeedback;
    }
    if (screenshots.length < MAX_SCREENSHOTS && screenshotError === t.reportScreenshotErrorLimit(MAX_SCREENSHOTS)) {
      screenshotError = undefined;
    }
  }
</script>

<svelte:window onpaste={handlePaste} />

{#if failed}
  <FailureNotice fallback={t.loadError} announce="alert">
    {#snippet actions()}<button class="ui-button" type="button" onclick={retry}>{text.retry}</button>{/snippet}
  </FailureNotice>
{:else if !settings}
  <p role="status">{t.loading}</p>
{:else if settings.remote}
  <div class="utility-page report-issue-page">
    <div class="heading">
      <div>
        <h1>{text.reportIssue}</h1>
        <p>{message("next.settings.problemReportOnDesktop")}</p>
      </div>
    </div>
  </div>
{:else}
  <div class="utility-page report-issue-page">
    <div class="heading">
      <div>
        <h1>{text.reportIssue}</h1>
        <p>{t.reportPageIntro}</p>
      </div>
    </div>

    <section class="utility-section" aria-labelledby="report-problem-title">
      <h2 id="report-problem-title">{t.report}</h2>
      <div class="settings-rows">
        <ProblemReport {settings} />
      </div>
    </section>

    <section class="utility-section" aria-labelledby="report-screenshots-title">
      <h2 id="report-screenshots-title">{t.reportScreenshots}</h2>
      <div class="report-screenshots-body">
        <p class="report-privacy-notice">{t.reportScreenshotsPrivacy}</p>
        <div class="utility-actions">
          {#if canCaptureScreen}
            <button
              class="utility-button"
              type="button"
              disabled={capturing || screenshots.length >= MAX_SCREENSHOTS}
              onclick={() => void captureScreen()}
            >
              <Camera size={16} aria-hidden="true" />
              {capturing ? t.reportCapturingScreen : t.reportCaptureScreen}
            </button>
          {/if}
          <button
            class="utility-button"
            type="button"
            disabled={screenshots.length >= MAX_SCREENSHOTS}
            onclick={() => fileInput?.click()}
          >
            <ImagePlus size={16} aria-hidden="true" />
            {t.reportAttachImage}
          </button>
          <input
            bind:this={fileInput}
            class="visually-hidden"
            tabindex="-1"
            type="file"
            accept={SCREENSHOT_FILE_ACCEPT}
            multiple
            aria-label={t.reportAttachImage}
            onchange={onFilesSelected}
          />
        </div>
        <p class="utility-caption">{t.reportPasteHint(MAX_SCREENSHOTS, maxSizeLabel)}</p>
        {#if screenshotError}
          <p class="report-screenshot-error" role="alert">{screenshotError}</p>
        {/if}

        {#if screenshots.length > 0}
          <ul class="screenshot-list">
            {#each screenshots as shot (shot.id)}
              <li class="screenshot-card">
                <div class="screenshot-thumb-wrap">
                  <img class="screenshot-thumb" src={shot.objectUrl} alt={t.reportScreenshotPreviewAlt(shot.name)} />
                </div>
                <div class="screenshot-meta">
                  <strong class="screenshot-name">{shot.name}</strong>
                  <span class="screenshot-details">
                    {#if shot.width && shot.height}{shot.width} × {shot.height} ·
                    {/if}{formatBytes(shot.sizeBytes)}
                  </span>
                  <div class="utility-actions screenshot-actions">
                    {#if canCopyImage}
                      <button class="utility-button" type="button" onclick={() => void copyScreenshot(shot)}>
                        <Copy size={16} aria-hidden="true" />
                        {t.reportScreenshotCopy}
                      </button>
                    {/if}
                    <a
                      class="utility-button"
                      href={shot.objectUrl}
                      download={pngDownloadFilename(shot.name)}
                      onclick={(event) => void saveScreenshotAsPng(event, shot)}
                    >
                      <Download size={16} aria-hidden="true" />
                      {t.reportScreenshotSave}
                    </a>
                    <button
                      class="utility-button"
                      type="button"
                      aria-label={t.reportScreenshotRemoveLabel(shot.name)}
                      onclick={() => removeScreenshot(shot.id)}
                    >
                      <Trash2 size={16} aria-hidden="true" />
                      {t.reportScreenshotRemove}
                    </button>
                  </div>
                  {#if copyFeedback[shot.id] === "done"}
                    <p class="screenshot-status" role="status">{t.reportScreenshotCopied}</p>
                  {:else if copyFeedback[shot.id] === "failed"}
                    <p class="report-screenshot-error" role="alert">{t.reportScreenshotCopyFailed}</p>
                  {/if}
                </div>
              </li>
            {/each}
          </ul>
        {/if}
      </div>
    </section>
  </div>
{/if}

<style>
  .report-issue-page p {
    max-width: none;
    max-inline-size: none;
  }
  .report-screenshots-body {
    display: grid;
    gap: var(--sp-3);
    padding-block-start: var(--sp-3);
    border-block-start: 1px solid var(--c-border);
  }
  .report-privacy-notice {
    margin: 0;
    padding: var(--sp-3);
    border: 1px solid var(--c-border);
    border-radius: var(--v2-r);
    background: var(--c-surface);
    color: var(--c-text);
    font-size: var(--fs-sm);
  }
  .report-screenshot-error {
    margin: 0;
    color: var(--c-danger);
    font-size: var(--fs-sm);
  }
  .screenshot-status {
    margin: 0;
    color: var(--c-success);
    font-size: var(--fs-sm);
  }
  .screenshot-list {
    display: grid;
    gap: var(--sp-3);
    list-style: none;
    margin: 0;
    padding: 0;
  }
  .screenshot-card {
    display: grid;
    grid-template-columns: 160px minmax(0, 1fr);
    gap: var(--sp-4);
    align-items: start;
    padding: var(--sp-3);
    border: 1px solid var(--c-border);
    border-radius: var(--v2-r-lg);
    background: var(--c-surface);
  }
  .screenshot-thumb-wrap {
    display: flex;
    align-items: center;
    justify-content: center;
    overflow: hidden;
    aspect-ratio: 16 / 10;
    border: 1px solid var(--c-border);
    border-radius: var(--v2-r);
    background: var(--c-surface-2);
  }
  .screenshot-thumb {
    display: block;
    max-width: 100%;
    max-height: 100%;
    object-fit: contain;
  }
  .screenshot-meta {
    display: grid;
    gap: var(--sp-2);
    min-width: 0;
  }
  .screenshot-name {
    overflow-wrap: anywhere;
  }
  .screenshot-details {
    color: var(--c-text-2);
    font-size: var(--fs-xs);
    font-variant-numeric: tabular-nums;
  }
  .screenshot-actions {
    gap: var(--sp-2);
  }
  @media (max-width: 600px) {
    .screenshot-card {
      grid-template-columns: minmax(0, 1fr);
    }
  }
</style>
