import { escapeAttribute, escapeHTML } from "../dom.js";
import { renderErrorDetails, renderInlineError } from "../model.js";
import { state } from "../state.js";
import { setupAvailable } from "./setup.js";

export type ReportSetupRequired = (details: string) => void;

export function reportDataSourceSetupError(key: string, report?: ReportSetupRequired): boolean {
    const error = state.dataSourceErrors.get(key);
    if (error?.code !== "setup-required" || !report) return false;
    report(error.details);
    return true;
}

export function renderDataSourceError(key: string, report?: ReportSetupRequired): string {
    const error = state.dataSourceErrors.get(key);
    if (!error || reportDataSourceSetupError(key, report)) return "";
    const { labels } = state;
    const message = error.code === "setup-required" ? labels.dataSourceRuntimeMissingTitle
        : error.code === "command-unavailable" ? labels.dataSourceCommandUnavailableTitle
        : labels.dataSourceLoadFailedTitle;
    const retry = `<button type="button" data-retry-source="${escapeAttribute(key)}">${escapeHTML(labels.retryButtonTitle)}</button>`;
    return renderInlineError(message, retry, error.details);
}

export function renderPageSetupRequired(details: string): string {
    const { labels } = state;
    return `
    <section class="card setup-status-card" aria-labelledby="page-setup-required-title" data-page-setup-required>
      <div class="setup-status-header">
        <div><h3 id="page-setup-required-title">${escapeHTML(labels.dataSourceSetupRequiredTitle)}</h3></div>
        <button type="button" class="action-button primary" data-open-setup-review>${escapeHTML(labels.setupRunButtonTitle)}</button>
      </div>
      ${renderErrorDetails(details)}
    </section>
  `;
}

/** Collects only setup failures encountered while rendering this page, not cached errors from other pages. */
export function pageSetupErrors() {
    let details: string | undefined;
    const report: ReportSetupRequired | undefined = setupAvailable() ? (next) => { details ??= next; } : undefined;
    return { report, render: () => details === undefined ? "" : renderPageSetupRequired(details) };
}
