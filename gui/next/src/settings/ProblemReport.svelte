<script lang="ts">
  import { tick } from "svelte";
  import { desktopLocation } from "../desktop-location.ts";
  import { message } from "../locale.ts";
  import { desktop, type DesktopSettings } from "./api.ts";
  import { parityText } from "./parity-text.ts";
  import {
    classifyProblemReportOpenError,
    openProblemReportDraftInBrowserTab,
    PROBLEM_REPORT_NEW_ISSUE_URL,
    shouldOpenDraftInBrowserTab,
    validatedProblemReportDraftUrl,
    type ProblemReportOpenFailure,
  } from "./problem-report-open.ts";
  import { settingsText as t } from "./strings.ts";

  let {
    settings,
    initialDescription = "",
    onDraftChange,
  }: {
    settings: DesktopSettings;
    initialDescription?: string;
    onDraftChange?: (dirty: boolean) => void;
  } = $props();
  type Draft = {
    id: string;
    title: string;
    description: string | null;
    diagnostics: string;
    shortened: boolean;
    privacy_warnings?: string[];
  };

  const { localDesktop, remote } = desktopLocation();
  const labels = $derived(parityText(settings.parityLabels));
  const consentId = $props.id();
  let lastFailed = $state(false);
  let title = $state("");
  // Initial route context is ordinary editable text, never an extra payload field.
  // svelte-ignore state_referenced_locally
  let description = $state(initialDescription);
  let logLines = $state<number>();
  let linkLimit = $state<number>();
  let draft = $state<Draft>();
  let privacyNotice = $derived((draft?.privacy_warnings ?? []).map((warning) => `> ${warning}`).join("\n"));
  let preview = $derived(
    draft
      ? [
          privacyNotice,
          `# ${draft.title}`,
          draft.description,
          privacyNotice && draft.diagnostics.startsWith(`${privacyNotice}\n\n`)
            ? draft.diagnostics.slice(privacyNotice.length + 2)
            : draft.diagnostics,
        ]
          .filter(Boolean)
          .join("\n\n")
      : ""
  );
  let busy = $state(false);
  let previewError = $state(false);
  let copy = $state<"done" | "failed">();
  let consent = $state(false);
  let opening = $state(false);
  let opened = $state(false);
  let openedDraftUrl = $state<string>();
  let openedUnconfirmed = $state(false);
  let openFailure = $state<ProblemReportOpenFailure>();
  let openButton: HTMLButtonElement | undefined = $state();
  let previewButton: HTMLButtonElement | undefined = $state();
  let previewField: HTMLTextAreaElement | undefined = $state();
  let confirmBox: HTMLDivElement | undefined = $state();

  $effect(() => {
    onDraftChange?.(
      Boolean(
        !opened &&
        (title.trim() ||
          description.trim() !== initialDescription.trim() ||
          lastFailed ||
          logLines !== undefined ||
          linkLimit !== undefined ||
          draft)
      )
    );
  });

  function clear() {
    draft = undefined;
    consent = opened = openedUnconfirmed = previewError = false;
    openedDraftUrl = undefined;
    openFailure = undefined;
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
    openFailure = undefined;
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
    openFailure = undefined;
    openedDraftUrl = undefined;
    openedUnconfirmed = false;
    const openInBrowserTab = shouldOpenDraftInBrowserTab({ localDesktop: localDesktop(), remote: remote() });
    try {
      const result = await desktop<{ ok?: boolean; url?: string }>(
        "next/problem-report/open",
        {
          id: draft.id,
          confirmed: true,
          ...(openInBrowserTab ? { returnUrl: true } : {}),
        },
        undefined,
        settings.workspaceRevision
      );
      if (openInBrowserTab) {
        const targetUrl = validatedProblemReportDraftUrl(result?.url);
        if (!targetUrl) {
          consent = false;
          openFailure = { kind: "unknown", fallbackUrl: PROBLEM_REPORT_NEW_ISSUE_URL };
          return;
        }
        const confirmed = openProblemReportDraftInBrowserTab(targetUrl);
        openedDraftUrl = targetUrl;
        openedUnconfirmed = !confirmed;
      }
      consent = false;
      opened = true;
    } catch (err) {
      consent = false;
      openFailure = classifyProblemReportOpenError(err);
    } finally {
      opening = false;
    }
  }
</script>

<div id="report-issue" class="problem-report">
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
        <label class="utility-field" for="report-title">
          <span>{labels.reportTitle}</span>
          <input id="report-title" bind:value={title} maxlength="250" />
        </label>
        <label class="utility-field report-description-field" for="report-description">
          <span>{labels.reportDescription}</span>
          <textarea id="report-description" bind:value={description} maxlength="5000" rows="3"></textarea>
        </label>
        <details class="report-options">
          <summary>{labels.reportOptions}</summary>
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
      <div class="utility-actions">
        <button bind:this={previewButton} class="primary" type="submit" disabled={busy || opening}>
          {draft ? t.refreshReport : t.previewReport}
        </button>
      </div>
    </form>
    {#if busy}<p role="status">{labels.reportBusy}</p>{/if}
    {#if previewError}
      <p role="alert">
        {labels.reportUnavailable}
        <a class="v2-link" href="/next/setup">{t.setupLink}</a>
      </p>
    {/if}
    {#if draft}
      <div class="report-preview">
        {#each draft.privacy_warnings ?? [] as warning (warning)}<p role="alert"><strong>{warning}</strong></p>{/each}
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
        {#if opened}
          <p role="status">
            {openedUnconfirmed ? t.reportOpenNewTabFallback : labels.reportOpened}
            {#if openedDraftUrl}
              <a class="v2-link" href={openedDraftUrl} target="_blank" rel="noopener noreferrer">
                {t.reportOpenDraftLink}
              </a>
            {/if}
          </p>
        {/if}
        {#if openFailure}
          <div class="report-open-recovery" role="alert">
            <p>
              {#if openFailure.kind === "network"}
                {t.reportOpenNetworkBlocked}
              {:else if openFailure.kind === "expired"}
                {t.reportOpenExpired}
              {:else if openFailure.kind === "host"}
                {t.reportOpenHostFailed}
              {:else}
                {openFailure.detail || t.reportOpenFallback}
              {/if}
            </p>
            <div class="utility-actions">
              <button class="utility-button" type="button" onclick={copyPreview}>{t.copyReportText}</button>
              {#if openFailure.kind === "network"}
                <a class="ui-button" data-size="small" href="/next/settings/network">{t.reportOpenNetworkLink}</a>
              {:else}
                <a
                  class="ui-button"
                  data-size="small"
                  href={openFailure.fallbackUrl}
                  target="_blank"
                  rel="noopener noreferrer"
                >
                  {t.reportOpenNewIssueLink}
                </a>
              {/if}
            </div>
          </div>
        {/if}
      </div>
    {/if}
  {/if}
</div>

<style>
  .problem-report p {
    max-width: none;
    max-inline-size: none;
  }
  .report-description-field {
    align-items: start;
  }
  .report-description-field #report-description {
    margin: 0;
  }
  .report-options > summary {
    cursor: pointer;
    font-weight: 600;
  }
  .report-open-recovery {
    display: grid;
    gap: var(--sp-2);
    padding: var(--sp-3);
    margin-top: var(--sp-3);
    border: 1px solid var(--c-border);
    border-radius: var(--v2-r);
    background: var(--c-surface);
  }
  .report-open-recovery p {
    margin: 0;
  }
</style>
