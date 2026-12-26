import { allControls, contextValue, disabledReason, displayCommand, isActionVisible, isPrecheckReady, missingPlaceholders } from "../../../../shared/rendering.js";
import { escapeAttribute, escapeHTML } from "../dom.js";
import { formatLabel, renderIcon, renderInlineError, renderLoadingInline } from "../model.js";
import { actionPrecheckKey, contextWithFileStateFor, ensureActionPrecheck, lookupActionStatus } from "../operations.js";
import { actionNoticeKey, renderResultNotice } from "../result-view.js";
import { state } from "../state.js";
import { renderCertificationBadge } from "./certification-badge.js";
import type { ActionInvocations } from "../action-invocations.js";
import type { ActionReference, ActionSpec, CommandContext, ManifestLocation, PrecheckResult } from "../../../../shared/types.js";

/** Groups a section's actions by their optional 1-based `row`, omitting rows whose actions are all hidden. */
export function renderActionRows(
  actions: ActionSpec[],
  context: CommandContext,
  owner: ManifestLocation,
  invocations: ActionInvocations,
  shownMissingStatuses?: Set<string>,
): string {
  const rows = new Map<number, ActionSpec[]>();
  for (const action of actions) {
    const row = action.row ?? 1;
    const group = rows.get(row) ?? [];
    group.push(action);
    rows.set(row, group);
  }
  return [...rows.values()]
    .map((group) => renderActions(group, context, owner, false, invocations, undefined, group.length > 1, false, shownMissingStatuses))
    .filter(Boolean)
    .map((html) => `<div class="action-row">${html}</div>`)
    .join("");
}

/** Whether an action selects checkboxes instead of running a command. */
export function isCheckSelectionAction(action: ActionSpec): boolean {
  return checkSelection(action) !== undefined;
}

/** Renders standalone checkbox-selecting buttons (e.g. Select All / Deselect All) inline beside a control row. */
export function renderInlineCheckSelectionActions(actions: ActionSpec[], context: CommandContext): string {
  const resolvedContext = contextWithFileStateFor(actions, context);
  const buttons = actions
    .filter((action) => isActionVisible(action, resolvedContext))
    .flatMap((action) => {
      const select = checkSelection(action);
      return select ? [renderCheckSelectButton(action, select)] : [];
    });
  return buttons.length ? `<span class="control-row-actions">${buttons.join("")}</span>` : "";
}

/** `unavailable`, when given, disables every action with that reason (a checkbox matrix row whose tool isn't installed). */
export function renderActions(
  actions: ActionSpec[],
  context: CommandContext,
  owner: ManifestLocation,
  compact = false,
  invocations: ActionInvocations = new Map(),
  unavailable?: string,
  hoistPrechecks = false,
  hideInlineStatus = false,
  shownMissingStatuses?: Set<string>,
) {
  const resolvedContext = contextWithFileStateFor(actions, context);
  // A checkbox-selecting action (Select all, Deselect all, Recommended) sits on the button line of the action before it.
  const companions = new Map<ActionSpec, string[]>();
  let previous: ActionSpec | undefined;
  const shown = actions.filter((action) => isActionVisible(action, resolvedContext)).filter((action) => {
    const select = checkSelection(action);
    if (select && previous) {
      companions.set(previous, [...(companions.get(previous) ?? []), renderCheckSelectButton(action, select)]);
      return false;
    }
    if (!select) previous = action;
    return true;
  });
  const hoistedPrechecks: string[] = [];
  type PreparedAction =
    | { kind: "select"; html: string }
    | {
        kind: "command";
        action: ActionSpec;
        reference: ActionReference;
        disabledText: string | undefined;
        isMissingStatus: boolean;
        precheck: PrecheckResult | null;
        isLoadingPrecheck: boolean;
        precheckHTML: string;
        showsPrecheck: boolean;
        tooltipText: string;
        roleClass: string;
        alreadyRun: boolean;
      };
  const prepared: PreparedAction[] = shown.map((action) => {
    const select = checkSelection(action);
    if (select) {
      return { kind: "select", html: `<span class="action-button-line">${renderCheckSelectButton(action, select)}</span>` };
    }
    const reference: ActionReference = { ...owner, actionID: String(action.id ?? "") };
    const missing = action.viewerInput
      ? (String(contextValue(resolvedContext, action.viewerInput) ?? "").trim() ? [] : [action.viewerInput])
      : action.command
        ? missingPlaceholders(action.command, resolvedContext)
        : [];
    const disabled = unavailable ?? disabledReason(action, resolvedContext, state.labels.actionUnavailableTitle);
    const shouldRunPrecheck = isPrecheckReady(action.precheck, resolvedContext);
    const precheckKey = shouldRunPrecheck ? actionPrecheckKey(action, resolvedContext, reference) : "";
    const precheck = shouldRunPrecheck ? ensureActionPrecheck(precheckKey, reference, resolvedContext) : null;
    const isLoadingPrecheck = precheckKey ? state.loadingActionPrechecks.has(precheckKey) : false;
    const precheckWarning = precheck?.severity === "warning" ? precheck.message : undefined;
    const actionStatus = action.command && !action.viewerInput && action.role !== "destructive" && missing.length === 0 && !disabled
      ? lookupActionStatus(reference, resolvedContext)
      : undefined;
    const contigUnavailable = actionStatus?.unavailableReason?.trim() || undefined;
    // An action's own disabledWhen says best why it is off ("Check files in the list first"), over the inputs it lacks.
    const isMissingStatus = missing.length > 0 && !disabled;
    const disabledText = isMissingStatus
      ? formatLabel(state.labels.actionMissingInputsFormat, { inputs: missing.map(actionPlaceholderLabel).join(", ") })
      : disabled ?? contigUnavailable ?? precheckWarning;
    const alreadyRun = Boolean(actionStatus?.alreadyRun && !disabledText && !isLoadingPrecheck && action.role !== "destructive");
    const command = action.command ? displayCommand(action.command, resolvedContext) : "";
    const statusHint = disabledText ?? (isLoadingPrecheck ? state.labels.refreshingTitle : alreadyRun ? "Already run — up-to-date output exists." : "");
    const tooltipText = actionTooltipText(action.tooltip ?? command, statusHint);
    const roleClass = action.role === "destructive" ? "danger" : alreadyRun ? "already-run" : "ready";
    const showsPrecheck = Boolean(precheck?.message);
    const precheckHTML = [
      showsPrecheck && precheck ? renderPrecheckBanner(precheck) : isLoadingPrecheck ? renderLoadingInline(state.labels.refreshingTitle) : "",
      state.actionPrecheckErrors.has(precheckKey)
        ? renderInlineError(state.actionPrecheckErrors.get(precheckKey), `<button type="button" data-retry-precheck="${escapeAttribute(precheckKey)}">${escapeHTML(state.labels.retryButtonTitle)}</button>`)
        : "",
    ].filter(Boolean).join("");
    if (hoistPrechecks && precheckHTML) {
      hoistedPrechecks.push(precheckHTML);
    }
    return {
      kind: "command",
      action,
      reference,
      disabledText,
      isMissingStatus,
      precheck,
      isLoadingPrecheck,
      precheckHTML,
      showsPrecheck,
      tooltipText,
      roleClass,
      alreadyRun,
    };
  });

  // When multiple buttons in one row share the exact same disabled caption, hoist it once for the row
  // instead of repeating it underneath every button (buttons keep hidden aria-describedby + tooltips).
  const commandEntries = prepared.filter((entry): entry is Extract<PreparedAction, { kind: "command" }> => entry.kind === "command");
  const firstDisabled = commandEntries[0]?.disabledText;
  const allShareRowStatus = !hideInlineStatus
    && commandEntries.length > 1
    && Boolean(firstDisabled)
    && commandEntries.every((entry) => entry.disabledText === firstDisabled && entry.disabledText !== entry.precheck?.message);
  const sharedRowStatus = allShareRowStatus ? firstDisabled : undefined;
  const sharedRowIsMissing = allShareRowStatus && commandEntries.every((entry) => entry.isMissingStatus);

  const items = prepared
    .map((entry) => {
      if (entry.kind === "select") {
        return entry.html;
      }
      const { action, reference, disabledText, isMissingStatus, precheck, isLoadingPrecheck, precheckHTML, showsPrecheck, tooltipText, roleClass, alreadyRun } = entry;
      const noticeKey = actionNoticeKey(reference, resolvedContext);
      const key = invocations.size.toString(36);
      invocations.set(key, { action, reference, context: resolvedContext });
      const badge = state.manifest?.id === "wgs-extract" ? renderCertificationBadge(action, JSON.stringify(noticeKey), state.uiMode, state.labels.certificationStrings) : undefined;
      const status = disabledText ?? (isLoadingPrecheck ? state.labels.refreshingTitle : "");
      const alreadyShownOnPage = Boolean(isMissingStatus && disabledText && shownMissingStatuses?.has(disabledText));
      const showStatus = !hideInlineStatus
        && !sharedRowStatus
        && !alreadyShownOnPage
        && Boolean(disabledText)
        && disabledText !== precheck?.message;
      if (showStatus && isMissingStatus && disabledText) {
        shownMissingStatuses?.add(disabledText);
      }
      const statusID = status ? `action-status-${key}` : "";
      const badgeID = badge ? `action-certification-${key}` : "";
      const describedBy = [statusID, badgeID].filter(Boolean).join(" ");
      return `
        <span class="action-stack${compact ? " compact" : ""}${showsPrecheck && !hoistPrechecks ? " has-precheck" : ""}" data-tooltip="${escapeAttribute(tooltipText)}">
          ${!hoistPrechecks ? precheckHTML : ""}
          <span class="action-button-line">
          <button type="button" class="action-button ${roleClass} ${compact ? "compact" : ""} ${action.iconOnly ? "icon-only" : ""}" data-action-id="${escapeAttribute(action.id)}"
            ${action.iconOnly ? `aria-label="${escapeAttribute(action.title)}"` : ""}
            ${action.viewerInput ? `data-viewer-input="${escapeAttribute(action.viewerInput)}"` : ""}
            ${describedBy ? `aria-describedby="${describedBy}"` : ""}
            data-action-key="${key}"
            ${disabledText || isLoadingPrecheck ? "disabled" : ""}>
            <span class="action-icon" aria-hidden="true">${renderIcon(action.iconName, action.textIcon, "▶")}</span>
            ${action.iconOnly ? "" : `<span>${escapeHTML(action.title)}</span>`}
            ${alreadyRun && !action.iconOnly ? `<span class="action-done-badge" aria-hidden="true">✓</span>` : ""}
          </button>
          ${(companions.get(action) ?? []).join("")}
          </span>
          ${status ? `<span id="${statusID}"${showStatus ? ' class="action-status"' : " hidden"}>${escapeHTML(status)}</span>` : ""}
          ${badge ? `<span id="${badgeID}" hidden>${escapeHTML(badge.description)}</span>` : ""}
          ${badge?.html ?? ""}
          ${alreadyRun ? "" : actionEstimate(action)}
          ${renderResultNotice(state.actionResultNotices.get(noticeKey))}
        </span>
      `;
    })
    .join("");
  const bannerRow = hoistedPrechecks.length ? `<div class="action-row-prechecks">${hoistedPrechecks.join("")}</div>` : "";
  let sharedRowStatusHTML = "";
  if (sharedRowStatus) {
    const alreadyShownOnPage = sharedRowIsMissing && Boolean(shownMissingStatuses?.has(sharedRowStatus));
    if (!alreadyShownOnPage) {
      sharedRowStatusHTML = `<p class="action-row-status">${escapeHTML(sharedRowStatus)}</p>`;
      if (sharedRowIsMissing) {
        shownMissingStatuses?.add(sharedRowStatus);
      }
    }
  }
  return `${bannerRow}${items}${sharedRowStatusHTML}`;
}

/** A checkbox-selecting action's group and kind: `"checkSelection": { "control": "formats", "kind": "all" }`. */
function checkSelection(action: ActionSpec): { control: string; kind: string } | undefined {
  const select = action.checkSelection as { control?: unknown; kind?: unknown } | undefined;
  return select && typeof select.control === "string" && typeof select.kind === "string"
    ? { control: select.control, kind: select.kind }
    : undefined;
}
function renderCheckSelectButton(action: ActionSpec, select: { control: string; kind: string }): string {
  return `<button type="button" class="secondary-button" data-check-bulk="${escapeAttribute(select.control)}" data-bulk="${escapeAttribute(select.kind)}" data-tooltip="${escapeAttribute(action.tooltip ?? "")}">${escapeHTML(action.title)}</button>`;
}

function actionEstimate(action: ActionSpec) {
  const minutes = action.estimatedDurationMinutes;
  if (typeof minutes !== "number" || !Number.isFinite(minutes) || minutes < 0) {
    return "";
  }
  const wholeMinutes = Math.round(minutes);
  const hours = Math.floor(wholeMinutes / 60);
  const remainder = wholeMinutes % 60;
  const duration: [number, "hour" | "minute", string][] = [];
  if (hours) duration.push([hours, "hour", "h"]);
  if (remainder || !hours) duration.push([remainder, "minute", "min"]);

  const locale = estimateLocale();
  const number = new Intl.NumberFormat(locale);
  const label = duration.map(([value, , symbol]) => `${number.format(value)} ${symbol}`).join(" ");
  const spoken = new Intl.ListFormat(locale, { type: "unit" }).format(duration.map(([value, unit]) =>
    new Intl.NumberFormat(locale, { style: "unit", unit, unitDisplay: "long" }).format(value)));
  const accessibleLabel = escapeAttribute(formatLabel(state.labels.actionEstimateLabelFormat ?? "Estimated time: about %{duration}", { duration: spoken }));
  return `<span class="action-estimate" role="img" title="${accessibleLabel}" aria-label="${accessibleLabel}">${renderIcon("clock", undefined, "🕒")}<span>≈ ${escapeHTML(label)}</span></span>`;
}

function estimateLocale(): string {
  try {
    return Intl.getCanonicalLocales(state.localizationCode.replaceAll("_", "-"))[0] ?? "en";
  } catch {
    return "en";
  }
}

function actionTooltipText(baseTooltip: unknown, statusTooltip: unknown) {
  return [baseTooltip, statusTooltip].filter((text, index, values) => text && values.indexOf(text) === index).join("\n");
}

function actionPlaceholderLabel(placeholder: string) {
  const normalized = normalizedPlaceholderLabelKey(placeholder);
  for (const control of allControls(state.manifest ?? {})) {
    if (control.id === normalized) {
      return control.label ?? placeholder;
    }
    for (const setting of control.settings ?? []) {
      if (setting.id === normalized ||
        setting.key === normalized ||
        `${control.id}.${setting.id}` === normalized ||
        `${control.id}.${setting.key}` === normalized) {
        return setting.label ?? placeholder;
      }
    }
  }
  return placeholder;
}

function normalizedPlaceholderLabelKey(placeholder: string) {
  const key = String(placeholder ?? "").replace(/^(config|row)\./, "");
  const fileStateSeparator = key.lastIndexOf(".");
  if (fileStateSeparator > 0) {
    const suffix = key.slice(fileStateSeparator + 1);
    if (suffix === "fileSize" || suffix === "fileSizeGB") {
      return key.slice(0, fileStateSeparator);
    }
  }
  return key;
}

export function renderPrecheckBanner(precheck: PrecheckResult) {
  const icon = precheck.severity === "warning"
    ? renderIcon("exclamationmark.triangle.fill", undefined, "⚠️")
    : renderIcon("internaldrive", undefined, "💽");
  return `
    <span class="precheck-banner ${escapeAttribute(precheck.severity)}">
      <span class="precheck-icon" aria-hidden="true">${icon}</span>
      <span><strong>${escapeHTML(precheck.title)}</strong><span>${escapeHTML(precheck.message)}</span></span>
    </span>
  `;
}
