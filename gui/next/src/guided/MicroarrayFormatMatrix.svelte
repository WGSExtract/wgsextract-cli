<script lang="ts">
  import { untrack } from "svelte";
  import DownloadConsent from "../jobs/DownloadConsent.svelte";
  import { message } from "../locale.ts";
  import { referenceText as refText } from "../references/strings.ts";
  import TermLink from "../routes/learn/TermLink.svelte";
  import {
    canonicalizeFormats,
    filterEnabledFormats,
    microarrayFormatSpecs,
    microarrayMatrixSections,
    normalizeFormatKey,
    presetSelection,
    combinedKitOmission,
    type FormatPreset,
  } from "./microarray-formats.ts";
  import {
    sharedMicroarrayResources,
    useMicroarrayResources,
    type MicroarrayResources,
  } from "./microarray-resources.svelte.ts";

  let {
    selected,
    retainsCombinedKit,
    onchange,
    disabled = false,
    id = "microarray-formats",
    labelledBy,
    describedBy,
    invalid = false,
    editList,
    rawValue,
    onRawChange,
    showOfflineLink = false,
    resources,
  }: {
    selected: readonly string[];
    retainsCombinedKit?: boolean;
    onchange: (next: string[]) => void;
    disabled?: boolean;
    id?: string;
    labelledBy?: string;
    describedBy?: string;
    invalid?: boolean;
    editList?: string;
    rawValue?: string;
    onRawChange?: (value: string) => void;
    showOfflineLink?: boolean;
    resources?: MicroarrayResources;
  } = $props();

  const localResources = untrack(() => resources ?? sharedMicroarrayResources()) ?? useMicroarrayResources();
  const activeResources = $derived(resources ?? localResources);
  const aadr2mInstalled = $derived(activeResources.aadr2mInstalled);
  const sections = $derived(microarrayMatrixSections());
  const selectedSet = $derived(new Set(selected.map(normalizeFormatKey)));
  const omissionNote = $derived(
    combinedKitOmission(filterEnabledFormats(selected, { aadr2mInstalled }), retainsCombinedKit)
  );
  const firstFormatId = microarrayFormatSpecs[0].id;

  function applyPreset(preset: FormatPreset) {
    onchange(presetSelection(preset, { aadr2mInstalled }));
  }

  function toggle(formatId: string, checked: boolean) {
    const next = checked
      ? canonicalizeFormats([...selected, formatId])
      : canonicalizeFormats(selected.filter((value) => normalizeFormatKey(value) !== formatId));
    onchange(filterEnabledFormats(next, { aadr2mInstalled }));
  }
</script>

<div class="microarray-matrix" role="group" aria-labelledby={labelledBy} aria-describedby={describedBy}>
  <div class="matrix-toolbar">
    <div class="matrix-presets" role="group" aria-label={message("next.ui.guided.dnaTest.preset-controls")}>
      <button type="button" class="ui-button" data-size="small" {disabled} onclick={() => applyPreset("recommended")}>
        {message("next.ui.guided.dnaTest.select-recommended")}
      </button>
      <button type="button" class="ui-button" data-size="small" {disabled} onclick={() => applyPreset("all")}>
        {message("next.ui.guided.dnaTest.select-all")}
      </button>
      <button type="button" class="ui-button" data-size="small" {disabled} onclick={() => applyPreset("none")}>
        {message("next.ui.guided.dnaTest.select-none")}
      </button>
    </div>
    {#if showOfflineLink}
      <div class="matrix-reference-help">
        <TermLink
          mode="tooltip"
          term="reference"
          definition={message("next.ui.guided.dnaTest.local-reference-data-note")}
        >
          <span aria-hidden="true">?</span>
          <span class="visually-hidden">{message("next.ui.guided.dnaTest.about-reference-data")}</span>
        </TermLink>
        {#if aadr2mInstalled || activeResources.refreshFailed}
          <a class="ui-button" data-kind="quiet" data-size="small" href="/next/references/data">
            {message("next.ui.tools.referenceReadiness.reference-data")}
          </a>
        {/if}
      </div>
    {/if}
  </div>

  <div class="sheet format-categories">
    {#each sections as category (category.id)}
      <div class="format-category" role="group" aria-labelledby={`${id}-cat-${category.id}`}>
        <header class="category-header">
          <strong id={`${id}-cat-${category.id}`}>{category.label}</strong>
          {#if category.description}<small>{category.description}</small>{/if}
        </header>
        <div class="format-rows">
          {#each category.groups as group (group.id)}
            <div class="format-row">
              <div class="vendor-label" title={group.tooltip}>
                <span>{group.label}</span>
              </div>
              <div class="version-options">
                {#each group.formats as format (format.id)}
                  {@const needsAadr2m = "requiresAadr2m" in format && format.requiresAadr2m === true}
                  {@const unavailable = needsAadr2m && !aadr2mInstalled}
                  {@const formatDisabled = disabled || unavailable}
                  {@const checked = !unavailable && selectedSet.has(format.id)}
                  {@const recommended = "recommended" in format && format.recommended === true}
                  {@const footnote = "footnote" in format ? format.footnote : undefined}
                  {@const checkboxDescribedBy =
                    [footnote ? `${id}-${footnote}` : undefined, unavailable ? `${id}-aadr-2m-unavailable` : undefined]
                      .filter(Boolean)
                      .join(" ") || undefined}
                  <label
                    class="format-chip"
                    class:checked
                    class:disabled={formatDisabled}
                    title={unavailable
                      ? message("next.data.dna-test.aadr-2m-needs-panel")
                      : recommended
                        ? message("next.data.dna-test.recommended-format")
                        : undefined}
                  >
                    <input
                      id={format.id === firstFormatId ? id : undefined}
                      type="checkbox"
                      aria-label={format.fullLabel}
                      aria-describedby={checkboxDescribedBy}
                      aria-invalid={invalid}
                      disabled={formatDisabled}
                      {checked}
                      onchange={(event) => toggle(format.id, event.currentTarget.checked)}
                    />
                    <span>
                      {format.version}{#if footnote === "build36"}<sup aria-hidden="true">
                          *
                        </sup>{:else if footnote === "build38"}<sup aria-hidden="true"> † </sup>{/if}
                    </span>
                  </label>
                {/each}
              </div>
            </div>
          {/each}
        </div>
        {#if category.id === "combined" && omissionNote}
          <p class="combined-kit-note">{omissionNote}</p>
        {/if}
        {#if category.id === "reich"}
          <div class="aadr-panel-bar">
            {#if activeResources.refreshFailed}
              <div class="aadr-panel-copy">
                <p id={`${id}-aadr-2m-unavailable`} class="aadr-error" role="alert">
                  {message("next.data.dna-test.aadr-2m-check-failed")}
                </p>
                <div class="aadr-panel-actions">
                  <button
                    type="button"
                    class="ui-button"
                    data-size="small"
                    disabled={activeResources.refreshing}
                    onclick={() => void activeResources.refresh()}
                  >
                    {message("next.ui.guided.dnaTest.try-again")}
                  </button>
                </div>
              </div>
            {:else if aadr2mInstalled}
              <small>{message("next.ui.guided.dnaTest.aadr-2m-installed")}</small>
            {:else}
              <div class="aadr-panel-copy">
                <small id={`${id}-aadr-2m-unavailable`}>{message("next.ui.guided.dnaTest.aadr-2m-missing")}</small>
                <div class="aadr-panel-actions">
                  {#if activeResources.downloadsAvailable}
                    <button
                      type="button"
                      class="ui-button"
                      data-size="small"
                      disabled={activeResources.reviewing}
                      onclick={() => void activeResources.reviewAadr()}
                    >
                      {message("next.ui.guided.dnaTest.install-aadr-2m")}
                    </button>
                  {/if}
                  <a class="ui-button" data-kind="quiet" data-size="small" href="/next/references/data">
                    {message("next.ui.tools.referenceReadiness.reference-data")}
                  </a>
                </div>
              </div>
            {/if}
            {#if activeResources.status}
              <p class="aadr-status" role="status">
                {activeResources.status}
                {#if activeResources.jobHref}
                  <a href={activeResources.jobHref}>{message("next.ui.guided.dnaTest.view-job")}</a>
                {/if}
              </p>
            {:else if activeResources.error}
              <p class="aadr-error" role="alert">
                {activeResources.error}
                {#if activeResources.jobHref}
                  <a href={activeResources.jobHref}>{message("next.ui.guided.dnaTest.view-job")}</a>
                {/if}
              </p>
            {/if}
          </div>
        {/if}
      </div>
    {/each}
    {#if editList}
      <details class="other-choices">
        <summary>{editList}</summary>
        <label for={`${id}-custom`} class="visually-hidden">
          {message("next.ui.tools.recipeChoice.comma-separated-format-ids")}
        </label>
        <input
          id={`${id}-custom`}
          class="tool-input"
          {disabled}
          aria-invalid={invalid}
          value={rawValue ?? selected.join(",")}
          oninput={(event) => onRawChange?.(event.currentTarget.value)}
        />
      </details>
    {/if}
  </div>

  <p class="matrix-footnotes">
    {message("next.ui.guided.dnaTest.build-footnotes")}
    <span aria-hidden="true">*</span> <span id={`${id}-build36`}>{message("next.ui.guided.dnaTest.build-36")}</span>.
    <span aria-hidden="true">†</span> <span id={`${id}-build38`}>{message("next.ui.guided.dnaTest.build-38")}</span>.
    {message("next.ui.guided.dnaTest.build-omitted")}
  </p>

  {#if activeResources.targetsMissing}
    <p class="matrix-readiness" role="status">
      {message("next.ui.guided.dnaTest.microarray-targets-missing")}
      <a href="/next/references/data">{message("next.ui.tools.referenceReadiness.reference-data")}</a>
    </p>
  {/if}
</div>

{#if activeResources.disclosure}
  <DownloadConsent
    consent={activeResources.disclosure}
    title={refText.reviewTitle(message("next.references.aadr"))}
    acceptLabel={refText.startDownload}
    note={message("next.ui.guided.dnaTest.aadr-2m-download-note")}
    busy={activeResources.reviewing}
    dismiss={() => activeResources.dismiss()}
    accept={(approval: string) => void activeResources.reviewAadr(approval)}
  />
{/if}

<style>
  .microarray-matrix {
    display: grid;
    gap: 8px;
    flex: 1;
    min-width: 0;
  }
  .matrix-toolbar {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 8px 12px;
  }
  .matrix-presets {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
  }
  .matrix-reference-help {
    display: flex;
    align-items: center;
    gap: 6px;
  }
  .matrix-reference-help :global(button.term-link) {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    min-inline-size: var(--touch-target);
    min-block-size: var(--touch-target);
  }
  .format-categories {
    overflow: clip;
  }
  .format-category + .format-category {
    border-top: 1px solid var(--c-border);
  }
  .category-header {
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: 2px 10px;
    padding: 8px 14px;
    background: var(--c-surface-2);
    border-bottom: 1px solid var(--c-border);
  }
  .category-header strong {
    font-size: 13px;
  }
  .category-header small {
    color: var(--c-text-2);
    font-size: 12px;
  }
  .format-row {
    display: grid;
    grid-template-columns: minmax(120px, 160px) minmax(0, 1fr);
    align-items: center;
    gap: 6px 12px;
    padding: 7px 14px;
  }
  .format-row + .format-row {
    border-top: 1px solid var(--c-border);
  }
  .vendor-label {
    font-size: 13px;
    font-weight: 600;
    color: var(--c-text);
    overflow-wrap: anywhere;
  }
  .version-options {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
  }
  .format-chip {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 4px 9px;
    border: 1px solid var(--c-border);
    border-radius: var(--v2-r);
    background: var(--c-surface);
    font-size: 13px;
    cursor: pointer;
    user-select: none;
  }
  .format-chip:hover:not(.disabled):not(.checked) {
    background: var(--c-surface-2);
  }
  .format-chip.checked {
    background: var(--c-info-soft);
    border-color: var(--c-border-strong);
  }
  .format-chip.disabled {
    opacity: 0.55;
    cursor: default;
  }
  .format-chip:has(input:focus-visible) {
    outline: 2px solid var(--c-primary);
    outline-offset: -2px;
  }
  .format-chip input {
    inline-size: 15px;
    block-size: 15px;
    margin: 0;
    accent-color: var(--c-primary);
  }
  .format-chip sup {
    font-size: 10px;
    line-height: 0;
    margin-inline-start: 1px;
  }
  .aadr-panel-bar {
    padding: 8px 14px;
    border-top: 1px solid var(--c-border);
    background: var(--c-surface-2);
    display: grid;
    gap: 6px;
  }
  .aadr-panel-copy {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 8px 12px;
  }
  .aadr-panel-actions {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px;
  }
  .aadr-panel-bar small {
    color: var(--c-text-2);
    font-size: 12px;
  }
  .aadr-status,
  .aadr-error {
    margin: 0;
    font-size: 12px;
  }
  .aadr-error {
    color: var(--c-danger);
  }
  .other-choices {
    padding: 8px 14px;
    border-top: 1px solid var(--c-border);
  }
  .other-choices summary {
    cursor: pointer;
    font-size: 13px;
  }
  .other-choices .tool-input {
    margin-top: 6px;
    width: 100%;
  }
  .combined-kit-note {
    padding: 0 14px 8px;
  }
  .combined-kit-note,
  .matrix-footnotes,
  .matrix-readiness {
    margin: 0;
    font-size: 12px;
    color: var(--c-text-2);
  }
  @media (max-width: 650px) {
    .format-row {
      grid-template-columns: minmax(0, 1fr);
      gap: 4px;
    }
  }
</style>
