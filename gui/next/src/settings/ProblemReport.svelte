<script lang="ts">
  import { onMount, tick } from "svelte";
  import { desktopLocation } from "../desktop-location.ts";
  import { message } from "../locale.ts";
  import { onRouteChange } from "../router.ts";
  import { scrollIntoScrollParent } from "../scroll-into-view.ts";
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

  let { settings }: { settings: DesktopSettings } = $props();
  type Draft = { id: string; title: string; description: string | null; diagnostics: string; shortened: boolean };

  const { localDesktop, remote } = desktopLocation();
  const labels = $derived(parityText(settings.parityLabels));
  const consentId = $props.id();
  let open = $state(false);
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
  let openedDraftUrl = $state<string>();
  let openedUnconfirmed = $state(false);
  let openFailure = $state<ProblemReportOpenFailure>();
  let detailsEl: HTMLDetailsElement | undefined = $state();
  let summaryEl: HTMLElement | undefined = $state();
  let openButton: HTMLButtonElement | undefined = $state();
  let previewButton: HTMLButtonElement | undefined = $state();
  let previewField: HTMLTextAreaElement | undefined = $state();
  let confirmBox: HTMLDivElement | undefined = $state();

  async function revealIfTargeted() {
    if (typeof window === "undefined" || window.location.hash !== "#report-issue") return;
    open = true;
    await tick();
    scrollIntoScrollParent(detailsEl, { block: "start" });
    summaryEl?.focus({ preventScroll: true });
  }

  onMount(() => {
    void revealIfTargeted();
    const stopRoute = onRouteChange(() => {
      void revealIfTargeted();
    });
    const onHash = () => {
      void revealIfTargeted();
    };
    window.addEventListener("hashchange", onHash);
    return () => {
      stopRoute();
      window.removeEventListener("hashchange", onHash);
    };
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

<details id="report-issue" class="utility-disclosure" bind:this={detailsEl} bind:open>
  <summary bind:this={summaryEl}>{t.report}</summary>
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
    {#if previewError}
      <p role="alert">
        {labels.reportUnavailable}
        <a class="v2-link" href="/next/setup">{t.setupLink}</a>
      </p>
    {/if}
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
</details>

<style>
  .report-open-recovery {
    display: grid;
    gap: var(--sp-2);
    padding: var(--sp-3);
    border: 1px solid var(--c-border);
    border-radius: var(--radius-sm, 6px);
  }
  .report-open-recovery p {
    margin: 0;
  }
</style>
