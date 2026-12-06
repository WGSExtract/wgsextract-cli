<script lang="ts">
  import { tick } from "svelte";
  import { message } from "../locale.ts";
  import { desktop, type DesktopSettings } from "./api.ts";
  import { parityText } from "./parity-text.ts";
  import { settingsText as t } from "./strings.ts";
  let { settings }: { settings: DesktopSettings } = $props();
  type Draft = { id: string; title: string; description: string | null; diagnostics: string; shortened: boolean };
  const labels = $derived(parityText(settings.parityLabels));
  const consentId = $props.id();
  let lastFailed = $state(false);
  let title = $state("");
  let description = $state("");
  let logLines = $state<number>();
  let linkLimit = $state<number>();
  let draft = $state<Draft>();
  let preview = $derived(
    draft ? [`# ${draft.title}`, draft.description, draft.diagnostics].filter(Boolean).join("\n\n") : ""
  );
  let busy = $state(false);
  let previewError = $state(false);
  let copy = $state<"done" | "failed">();
  let consent = $state(false);
  let opening = $state(false);
  let opened = $state(false);
  let openError = $state(false);
  let openButton: HTMLButtonElement | undefined = $state();
  let previewButton: HTMLButtonElement | undefined = $state();
  let previewField: HTMLTextAreaElement | undefined = $state();
  let confirmBox: HTMLDivElement | undefined = $state();

  function clear() {
    draft = undefined;
    consent = opened = openError = previewError = false;
    copy = undefined;
  }

  async function prepare(event: SubmitEvent) {
    event.preventDefault();
    if (busy || opening) return;
    clear();
    busy = true;
    try {
      draft = await desktop<Draft>(
        "next/problem-report/preview",
        {
          lastFailed,
          title,
          description,
          "log-lines": logLines,
          "max-url-length": linkLimit,
        },
        undefined,
        settings.workspaceRevision
      );
      await tick();
      if (previewField) {
        previewField.focus();
        previewField.scrollTop = 0;
      }
    } catch {
      previewError = true;
    } finally {
      busy = false;
    }
  }

  async function closePreview() {
    clear();
    await tick();
    previewButton?.focus();
  }

  async function copyPreview() {
    try {
      await navigator.clipboard.writeText(preview);
      copy = "done";
    } catch {
      copy = "failed";
    }
  }

  async function ask() {
    consent = true;
    openError = false;
    await tick();
    confirmBox?.focus();
  }

  async function cancel() {
    consent = false;
    await tick();
    openButton?.focus();
  }

  async function openDraft() {
    if (!draft || !consent || opening) return;
    opening = true;
    try {
      await desktop(
        "next/problem-report/open",
        { id: draft.id, confirmed: true },
        undefined,
        settings.workspaceRevision
      );
      consent = false;
      opened = true;
    } catch {
      openError = true;
    } finally {
      opening = false;
    }
  }
</script>

<details class="utility-disclosure">
  <summary>{t.report}</summary>
  {#if settings.remote}
    <p>{message("next.settings.problemReportOnDesktop")}</p>
  {:else}
    <form onsubmit={prepare} oninput={clear}>
      <p class="utility-caption">{labels.reportHelp}</p>
      <fieldset class="utility-advanced" disabled={busy || opening}>
        <label class="utility-field" for="report-source">
          <span>{labels.reportSource}</span>
          <select id="report-source" bind:value={lastFailed}>
            <option value={false}>{labels.reportLatest}</option>
            <option value={true}>{labels.reportFailed}</option>
          </select>
        </label>
        <details class="report-options">
          <summary>{labels.reportOptions}</summary>
          <label class="utility-field" for="report-title">
            <span>{labels.reportTitle}</span>
            <input id="report-title" bind:value={title} maxlength="250" />
          </label>
          <label class="utility-field" for="report-description">
            <span>{labels.reportDescription}</span>
            <textarea id="report-description" bind:value={description} maxlength="5000" rows="2"></textarea>
          </label>
          <label class="utility-field" for="report-log-lines">
            <span>{labels.reportLogLines}</span>
            <input id="report-log-lines" type="number" min="0" max="500" placeholder="40" bind:value={logLines} />
          </label>
          <label class="utility-field" for="report-link-limit">
            <span>{labels.reportLinkLimit}</span>
            <input
              id="report-link-limit"
              type="number"
              min="1000"
              max="8000"
              placeholder="8000"
              bind:value={linkLimit}
            />
          </label>
        </details>
      </fieldset>
      <button bind:this={previewButton} class="utility-button" type="submit" disabled={busy || opening}>
        {draft ? t.refreshReport : t.previewReport}
      </button>
    </form>
    {#if busy}<p role="status">{labels.reportBusy}</p>{/if}
    {#if previewError}<p role="alert">{labels.reportUnavailable}</p>{/if}
    {#if draft}
      <div class="report-preview">
        <label for="report-preview">{t.reportPreview}</label>
        {#if draft.shortened}<small>{labels.reportShortened}</small>{/if}
        <textarea id="report-preview" bind:this={previewField} readonly rows="7" value={preview}></textarea>
        <div class="utility-actions">
          <button class="utility-button" type="button" disabled={opening} onclick={copyPreview}>{t.copyReport}</button>
          <button
            bind:this={openButton}
            class="utility-button"
            type="button"
            disabled={consent || opened}
            onclick={ask}
          >
            {labels.reportOpen}
          </button>
          <button class="utility-button" type="button" disabled={opening} onclick={closePreview}>
            {t.closePreview}
          </button>
        </div>
        {#if copy === "done"}<p role="status">{t.copiedReport}</p>{/if}
        {#if copy === "failed"}<p role="alert">{t.copyFailed}</p>{/if}
        {#if consent}
          <div class="workspace-confirm" role="group" aria-labelledby={consentId} tabindex="-1" bind:this={confirmBox}>
            <strong id={consentId}>{labels.reportConsent}</strong>
            <p>{labels.reportConsentHelp}</p>
            <div class="utility-actions">
              <button type="button" class="primary" disabled={opening} onclick={openDraft}>
                {labels.reportConfirm}
              </button>
              <button type="button" class="utility-button" disabled={opening} onclick={cancel}>{t.cancel}</button>
            </div>
          </div>
        {/if}
        {#if opened}<p role="status">{labels.reportOpened}</p>{/if}
        {#if openError}<p role="alert">{labels.reportOpenError}</p>{/if}
      </div>
    {/if}
  {/if}
</details>
