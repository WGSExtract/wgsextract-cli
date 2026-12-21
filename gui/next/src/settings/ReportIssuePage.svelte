<script lang="ts">
  import { onDestroy, onMount, tick } from "svelte";
  import { Camera, ChevronLeft, ChevronRight, Copy, Download, ImagePlus, Trash2, X } from "@lucide/svelte";
  import FailureNotice from "../jobs/FailureNotice.svelte";
  import { bytes as formatBytes } from "../jobs/format.ts";
  import { message } from "../locale.ts";
  import { text } from "../strings.ts";
  import type { DesktopSettings } from "./api.ts";
  import ProblemReport from "./ProblemReport.svelte";
  import {
    captureScreenPng,
    copyScreenshotToClipboard,
    extractClipboardImageFiles,
    isScreenCaptureDismissedError,
    MAX_SCREENSHOT_BYTES,
    MAX_SCREENSHOTS,
    pngDownloadFilename,
    prepareScreenshotEntry,
    revokeAllScreenshotUrls,
    revokeScreenshotUrl,
    SCREENSHOT_FILE_ACCEPT,
    supportsClipboardImageWrite,
    supportsScreenCapture,
    toPngBlob,
    type ReportScreenshot,
    type ScreenshotSource,
    type ScreenshotValidationError,
  } from "./problem-report-screenshots.ts";
  import { settingsText as t } from "./strings.ts";

  let {
    state: settings,
    failed,
    retry,
    initialCapture,
    initialDescription = "",
    initialCaptureError,
    beforeCapture,
    afterCapture,
    onDraftChange,
  }: {
    state?: DesktopSettings;
    failed: boolean;
    retry: () => void;
    initialCapture?: Blob;
    initialDescription?: string;
    initialCaptureError?: string;
    beforeCapture?: () => Promise<void>;
    afterCapture?: () => void;
    onDraftChange?: (dirty: boolean) => void;
  } = $props();

  const canCaptureScreen = supportsScreenCapture();
  const canCopyImage = supportsClipboardImageWrite();
  const maxSizeLabel = $derived(formatBytes(MAX_SCREENSHOT_BYTES));

  let screenshots = $state<ReportScreenshot[]>([]);
  // svelte-ignore state_referenced_locally
  let screenshotError = $state<string | undefined>(initialCaptureError);
  let formDirty = $state(false);
  $effect(() => {
    onDraftChange?.(formDirty || screenshots.length > 0);
  });
  onMount(() => {
    if (initialCapture) void attachBlobs([{ blob: initialCapture }], "capture");
  });
  let capturing = $state(false);
  let copyFeedback = $state<Record<string, "done" | "failed">>({});
  let fileInput: HTMLInputElement | undefined = $state();
  let attachButton: HTMLButtonElement | undefined = $state();
  let screenshotList: HTMLUListElement | undefined = $state();
  let viewer: HTMLDialogElement;
  let viewedId = $state<string>();
  const viewedShot = $derived(screenshots.find((shot) => shot.id === viewedId));
  const viewedIndex = $derived(screenshots.findIndex((shot) => shot.id === viewedId));
  let viewerThumbnail: HTMLButtonElement | undefined;

  async function openScreenshot(shot: ReportScreenshot) {
    viewedId = shot.id;
    viewerThumbnail =
      screenshotList?.querySelector<HTMLButtonElement>(`button[data-screenshot-view="${shot.id}"]`) ?? undefined;
    await tick();
    if (!destroyed) viewer.showModal();
  }

  function closeViewer() {
    viewedId = undefined;
    viewerThumbnail?.focus();
  }

  async function moveScreenshot(offset: number) {
    viewedId = screenshots[viewedIndex + offset]?.id;
    await tick();
    if (viewedIndex === 0 || viewedIndex === screenshots.length - 1) {
      viewer.querySelector<HTMLButtonElement>(".viewer-navigation button:not(:disabled)")?.focus();
    }
  }

  function viewerKeydown(event: KeyboardEvent) {
    if (event.key !== "Tab") return;
    const buttons = [...viewer.querySelectorAll<HTMLButtonElement>("button:not(:disabled)")];
    const first = buttons[0];
    const last = buttons.at(-1);
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last?.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first?.focus();
    }
  }

  let nextIndex = 0;
  let destroyed = false;
  const unmountController = new AbortController();

  onDestroy(() => {
    destroyed = true;
    unmountController.abort();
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

  async function attachBlobs(items: readonly { blob: Blob; name?: string }[], source: ScreenshotSource) {
    screenshotError = undefined;
    let firstError: ScreenshotValidationError | undefined;
    for (const item of items) {
      if (destroyed) return;
      const candidateIndex = nextIndex + 1;
      const result = await prepareScreenshotEntry(
        {
          blob: item.blob,
          name: item.name,
          source,
          index: candidateIndex,
        },
        screenshots.length
      );
      if (destroyed) {
        if (result.ok) revokeScreenshotUrl(result.entry);
        return;
      }
      if (!result.ok) {
        firstError ??= result.error;
        if (result.error === "limit_reached") break;
        continue;
      }
      if (screenshots.length >= MAX_SCREENSHOTS) {
        revokeScreenshotUrl(result.entry);
        firstError ??= "limit_reached";
        break;
      }
      nextIndex = candidateIndex;
      screenshots = [...screenshots, result.entry];
    }
    if (!destroyed && firstError) {
      screenshotError = validationMessage(firstError);
    }
  }

  function onFilesSelected(event: Event & { currentTarget: HTMLInputElement }) {
    const selected = event.currentTarget.files ? [...event.currentTarget.files] : [];
    event.currentTarget.value = "";
    if (selected.length === 0) return;
    void attachBlobs(
      selected.map((file) => ({ blob: file, name: file.name })),
      "file"
    );
  }

  function handlePaste(event: ClipboardEvent) {
    if (!settings || settings.remote) return;
    const files = extractClipboardImageFiles(event.clipboardData);
    if (files.length === 0) return;
    event.preventDefault();
    void attachBlobs(
      files.map((file) => ({ blob: file, name: file.name || undefined })),
      "paste"
    );
  }

  async function captureScreen(replace?: ReportScreenshot) {
    if (capturing || (!replace && screenshots.length >= MAX_SCREENSHOTS)) return;
    capturing = true;
    screenshotError = undefined;
    try {
      await beforeCapture?.();
      const captured = await captureScreenPng({ signal: unmountController.signal });
      if (destroyed) return;
      if (replace) {
        const result = await prepareScreenshotEntry(
          { blob: captured.blob, name: replace.name, source: "capture", index: nextIndex, id: replace.id },
          screenshots.length - 1
        );
        if (destroyed) {
          if (result.ok) revokeScreenshotUrl(result.entry);
          return;
        }
        if (result.ok) {
          if (screenshots.some((shot) => shot.id === replace.id)) {
            screenshots = screenshots.map((shot) => (shot.id === replace.id ? result.entry : shot));
            revokeScreenshotUrl(replace);
          } else revokeScreenshotUrl(result.entry);
        } else screenshotError = validationMessage(result.error);
      } else await attachBlobs([{ blob: captured.blob }], "capture");
    } catch (error) {
      if (!destroyed && !isScreenCaptureDismissedError(error)) {
        screenshotError = t.reportScreenshotCaptureError;
      }
    } finally {
      capturing = false;
      if (!destroyed) afterCapture?.();
    }
  }

  function copyScreenshot(shot: ReportScreenshot) {
    void copyScreenshotToClipboard(shot.blob).then(
      () => {
        if (!destroyed) copyFeedback = { ...copyFeedback, [shot.id]: "done" };
      },
      () => {
        if (!destroyed) copyFeedback = { ...copyFeedback, [shot.id]: "failed" };
      }
    );
  }

  async function saveScreenshotAsPng(shot: ReportScreenshot) {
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
      if (!destroyed) screenshotError = t.reportScreenshotErrorType;
    }
  }

  async function removeScreenshot(id: string) {
    const index = screenshots.findIndex((item) => item.id === id);
    const target = index >= 0 ? screenshots[index] : undefined;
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
    await tick();
    if (destroyed) return;
    if (screenshots.length === 0) {
      attachButton?.focus();
      return;
    }
    const nextIndexToFocus = Math.min(index, screenshots.length - 1);
    const removeButtons = screenshotList?.querySelectorAll<HTMLButtonElement>("button[data-screenshot-remove]");
    removeButtons?.[nextIndexToFocus]?.focus();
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
        <ProblemReport
          {settings}
          {initialDescription}
          onDraftChange={(value: boolean) => {
            formDirty = value;
          }}
        />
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
            bind:this={attachButton}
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
          <ul class="screenshot-list" bind:this={screenshotList}>
            {#each screenshots as shot (shot.id)}
              <li class="screenshot-card">
                <button
                  class="screenshot-thumb-wrap"
                  type="button"
                  data-screenshot-view={shot.id}
                  aria-label={message("next.settings.reportScreenshotView", { name: shot.name })}
                  aria-haspopup="dialog"
                  onclick={() => void openScreenshot(shot)}
                >
                  <img class="screenshot-thumb" src={shot.objectUrl} alt={t.reportScreenshotPreviewAlt(shot.name)} />
                </button>
                <div class="screenshot-meta">
                  <button
                    class="screenshot-name"
                    type="button"
                    aria-haspopup="dialog"
                    onclick={() => void openScreenshot(shot)}
                  >
                    {shot.name}
                  </button>
                  <span class="screenshot-details">
                    {#if shot.width && shot.height}{shot.width} × {shot.height} ·
                    {/if}{formatBytes(shot.sizeBytes)}
                  </span>
                  <div class="utility-actions screenshot-actions">
                    {#if canCaptureScreen && shot.source === "capture"}
                      <button
                        class="utility-button"
                        type="button"
                        disabled={capturing}
                        onclick={() => void captureScreen(shot)}
                      >
                        <Camera size={16} aria-hidden="true" />{message("next.settings.reportScreenshotRetake")}
                      </button>
                    {/if}
                    {#if canCopyImage}
                      <button class="utility-button" type="button" onclick={() => copyScreenshot(shot)}>
                        <Copy size={16} aria-hidden="true" />
                        {t.reportScreenshotCopy}
                      </button>
                    {/if}
                    {#if shot.mimeType === "image/png"}
                      <a class="utility-button" href={shot.objectUrl} download={pngDownloadFilename(shot.name)}>
                        <Download size={16} aria-hidden="true" />
                        {t.reportScreenshotSave}
                      </a>
                    {:else}
                      <button class="utility-button" type="button" onclick={() => void saveScreenshotAsPng(shot)}>
                        <Download size={16} aria-hidden="true" />
                        {t.reportScreenshotSave}
                      </button>
                    {/if}
                    <button
                      class="utility-button"
                      type="button"
                      data-screenshot-remove
                      aria-label={t.reportScreenshotRemoveLabel(shot.name)}
                      onclick={() => void removeScreenshot(shot.id)}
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

<dialog
  bind:this={viewer}
  class="screenshot-viewer"
  aria-label={viewedShot?.name}
  onclose={closeViewer}
  onkeydown={viewerKeydown}
>
  {#if viewedShot}
    <header class="viewer-heading">
      <h2>{viewedShot.name}</h2>
      <button class="ui-button" type="button" aria-label={text.close} onclick={() => viewer.close()}>
        <X size={16} aria-hidden="true" />
      </button>
    </header>
    <img class="viewer-image" src={viewedShot.objectUrl} alt={t.reportScreenshotPreviewAlt(viewedShot.name)} />
    {#if screenshots.length > 1}
      <div class="viewer-navigation">
        <button class="ui-button" type="button" disabled={viewedIndex <= 0} onclick={() => void moveScreenshot(-1)}>
          <ChevronLeft size={18} aria-hidden="true" />{message("next.settings.reportScreenshotPrevious")}
        </button>
        <span aria-live="polite">{viewedIndex + 1} / {screenshots.length}</span>
        <button
          class="ui-button"
          type="button"
          disabled={viewedIndex >= screenshots.length - 1}
          onclick={() => void moveScreenshot(1)}
        >
          {message("next.settings.reportScreenshotNext")}<ChevronRight size={18} aria-hidden="true" />
        </button>
      </div>
    {/if}
  {/if}
</dialog>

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
  .screenshot-viewer {
    width: min(1200px, calc(100vw - 32px));
    max-width: calc(100vw - 32px);
    max-height: calc(100dvh - 32px);
    padding: var(--sp-4);
    border: 1px solid var(--c-border);
    border-radius: var(--v2-r-lg);
    background: var(--c-surface);
    color: var(--c-text);
  }
  .screenshot-viewer[open] {
    display: flex;
    flex-direction: column;
    gap: var(--sp-3);
  }
  .screenshot-viewer::backdrop {
    background: rgb(0 0 0 / 65%);
  }
  .viewer-heading,
  .viewer-navigation {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: var(--sp-3);
    flex-shrink: 0;
  }
  .viewer-navigation span {
    white-space: nowrap;
  }
  .viewer-heading h2 {
    margin: 0;
    font-size: var(--fs-lg);
    overflow-wrap: anywhere;
    min-width: 0;
  }
  .viewer-image {
    display: block;
    width: 100%;
    min-height: 0;
    object-fit: contain;
    flex: 1 1 auto;
  }
  .screenshot-thumb-wrap {
    display: flex;
    align-items: center;
    justify-content: center;
    overflow: hidden;
    aspect-ratio: 16 / 10;
    width: 100%;
    padding: 0;
    cursor: pointer;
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
    padding: 0;
    border: 0;
    background: none;
    color: var(--c-text);
    text-align: start;
    font: inherit;
    font-weight: 600;
    cursor: pointer;
    justify-self: start;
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
