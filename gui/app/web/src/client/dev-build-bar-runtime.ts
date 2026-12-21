import { startVisibleInterval } from "./visible-interval.js";
import {
  DEV_BUILD_AGE_REFRESH_MS,
  copyTextWithFallback,
  devAnnotateSetupText,
  formatDevAnnotationCommand,
  formatDevAnnotationPrompt,
  formatDevBuildLeft,
  formatDevBuildLeftTooltip,
  formatDevBuildRight,
  formatDevBuildRightTooltip,
  isDevAnnotationEnabled,
  isDialogBackdropClick,
  type DevAnnotateSetupCatalogues,
  type DevAnnotateSetupText,
  type DevBuildInfo,
} from "../../../shared/dev-build-bar.js";

const COPY_FEEDBACK_RESET_MS = 2500;

function resolvePageOrigin(doc: Document): string | null {
  return doc.defaultView?.location?.origin ?? (typeof globalThis.location !== "undefined" ? globalThis.location.origin : null);
}

function resolveMutationObserver(doc: Document): typeof MutationObserver | null {
  const ctor =
    (doc.defaultView as { MutationObserver?: typeof MutationObserver } | null)?.MutationObserver ??
    globalThis.MutationObserver;
  return typeof ctor === "function" ? ctor : null;
}

export function mountDevBuildBar(
  info: DevBuildInfo,
  catalogues: DevAnnotateSetupCatalogues,
  doc: Document = document,
  now: () => number = Date.now,
): () => void {
  doc.querySelector<HTMLElement>('[data-testid="dev-build-bar"]')?.remove();
  doc.querySelector<HTMLElement>('[data-testid="dev-annotate-setup-dialog"]')?.remove();

  const bar = doc.createElement("div");
  bar.className = "dev-build-bar";
  bar.dataset.testid = "dev-build-bar";
  bar.dataset.commitSha = info.sha;
  bar.dataset.commitTime = info.commitTime;
  bar.dataset.deployTime = info.deployTime;
  bar.setAttribute("dir", "ltr");
  bar.setAttribute("role", "status");
  bar.setAttribute("aria-label", "Development build info");

  const left = doc.createElement("span");
  left.className = "dev-build-bar-left";
  left.title = formatDevBuildLeftTooltip(info);

  const setupBtn = doc.createElement("button");
  setupBtn.type = "button";
  setupBtn.className = "dev-build-bar-annotate-setup";
  setupBtn.setAttribute("data-wgse-annotate-setup", "1");
  setupBtn.setAttribute("aria-haspopup", "dialog");

  const right = doc.createElement("span");
  right.className = "dev-build-bar-right";
  right.title = formatDevBuildRightTooltip(info);

  const updateAges = () => {
    const nowMs = now();
    left.textContent = formatDevBuildLeft(info, nowMs);
    right.textContent = formatDevBuildRight(info, nowMs);
  };
  updateAges();

  // Classic sets <html lang> from the selected interface language on every render.
  const currentSetupText = (): DevAnnotateSetupText =>
    devAnnotateSetupText(catalogues, doc.documentElement?.getAttribute?.("lang"));
  let setupText = currentSetupText();
  const setupTextTargets: Array<(text: DevAnnotateSetupText) => void> = [];
  const bindSetupText = (apply: (text: DevAnnotateSetupText) => void) => {
    setupTextTargets.push(apply);
    apply(setupText);
  };
  const feedbackText = (state: string | undefined): string =>
    state === "copied" ? setupText.copied : state === "failed" ? setupText.copyFailed : "";
  const refreshSetupText = () => {
    setupText = currentSetupText();
    for (const apply of setupTextTargets) apply(setupText);
  };
  bindSetupText((text) => {
    setupBtn.title = text.buttonTitle;
    setupBtn.textContent = text.buttonLabel;
  });

  let setupDialog: HTMLDialogElement | null = null;
  let promptCodeEl: HTMLElement | null = null;
  let commandCodeEl: HTMLElement | null = null;
  let promptFeedbackEl: HTMLElement | null = null;
  let commandFeedbackEl: HTMLElement | null = null;
  let promptCopyTimer: ReturnType<typeof setTimeout> | undefined;
  let commandCopyTimer: ReturnType<typeof setTimeout> | undefined;

  const clearFeedback = () => {
    if (promptCopyTimer !== undefined) {
      clearTimeout(promptCopyTimer);
      promptCopyTimer = undefined;
    }
    if (commandCopyTimer !== undefined) {
      clearTimeout(commandCopyTimer);
      commandCopyTimer = undefined;
    }
    if (promptFeedbackEl) {
      promptFeedbackEl.textContent = "";
      promptFeedbackEl.removeAttribute("data-state");
    }
    if (commandFeedbackEl) {
      commandFeedbackEl.textContent = "";
      commandFeedbackEl.removeAttribute("data-state");
    }
  };

  const restoreSetupFocus = () => {
    if (!isDevAnnotationEnabled(doc) && setupBtn.isConnected !== false && !setupBtn.hidden) {
      setupBtn.focus?.();
    }
  };

  const closeSetupDialog = () => {
    if (!setupDialog) return;
    if (typeof setupDialog.close === "function" && setupDialog.open) {
      setupDialog.close();
      restoreSetupFocus();
    } else if (setupDialog.open) {
      setupDialog.open = false;
      setupDialog.removeAttribute("open");
      setupDialog.dispatchEvent?.(new Event("close"));
      restoreSetupFocus();
    }
  };

  const ensureSetupDialog = (): HTMLDialogElement => {
    if (setupDialog) return setupDialog;
    const dialog = doc.createElement("dialog");
    dialog.className = "dev-annotate-setup-dialog";
    dialog.dataset.testid = "dev-annotate-setup-dialog";
    dialog.setAttribute("dir", "ltr");
    const titleId = "dev-annotate-setup-title-classic";
    dialog.setAttribute("aria-labelledby", titleId);

    const content = doc.createElement("div");
    content.className = "dev-annotate-setup-content";

    const header = doc.createElement("header");
    header.className = "dev-annotate-setup-header";
    const heading = doc.createElement("h2");
    heading.id = titleId;
    const closeX = doc.createElement("button");
    closeX.type = "button";
    closeX.className = "dev-annotate-setup-close";
    closeX.textContent = "×";
    bindSetupText((text) => {
      heading.textContent = text.dialogTitle;
      closeX.setAttribute("aria-label", text.close);
    });
    closeX.addEventListener?.("click", closeSetupDialog);
    header.append(heading, closeX);

    const body = doc.createElement("div");
    body.className = "dev-annotate-setup-body";
    const intro = doc.createElement("p");
    intro.className = "dev-annotate-setup-intro";
    bindSetupText((text) => {
      intro.textContent = text.intro;
    });

    const buildCodeSection = (options: {
      title: keyof DevAnnotateSetupText;
      buttonLabel: keyof DevAnnotateSetupText;
      buttonClass: string;
      buttonTestId: string;
      preClass: string;
      preTestId: string;
      onCopy: () => Promise<void>;
    }) => {
      const section = doc.createElement("section");
      section.className = "dev-annotate-setup-section";
      const head = doc.createElement("div");
      head.className = "dev-annotate-setup-section-head";
      const h3 = doc.createElement("h3");
      const copyRow = doc.createElement("div");
      copyRow.className = "dev-annotate-setup-copy-row";
      const feedback = doc.createElement("span");
      feedback.className = "dev-annotate-setup-feedback";
      feedback.setAttribute("role", "status");
      const copyBtn = doc.createElement("button");
      copyBtn.type = "button";
      copyBtn.className = options.buttonClass;
      copyBtn.dataset.testid = options.buttonTestId;
      copyBtn.addEventListener?.("click", () => {
        void options.onCopy();
      });
      copyRow.append(feedback, copyBtn);
      head.append(h3, copyRow);
      bindSetupText((text) => {
        h3.textContent = text[options.title];
        copyBtn.textContent = text[options.buttonLabel];
        feedback.textContent = feedbackText(feedback.dataset.state);
      });

      const pre = doc.createElement("pre");
      pre.className = options.preClass;
      pre.dataset.testid = options.preTestId;
      const code = doc.createElement("code");
      pre.append(code);
      section.append(head, pre);
      return { section, code, feedback };
    };

    const promptSection = buildCodeSection({
      title: "promptHeading",
      buttonLabel: "copyPrompt",
      buttonClass: "dev-annotate-setup-primary",
      buttonTestId: "dev-annotate-copy-prompt",
      preClass: "dev-annotate-setup-code",
      preTestId: "dev-annotate-setup-prompt",
      onCopy: async () => {
        const copied = await copyTextWithFallback(promptCodeEl?.textContent ?? "", doc, dialog);
        if (promptFeedbackEl) {
          promptFeedbackEl.dataset.state = copied ? "copied" : "failed";
          promptFeedbackEl.textContent = feedbackText(promptFeedbackEl.dataset.state);
        }
        if (promptCopyTimer !== undefined) clearTimeout(promptCopyTimer);
        promptCopyTimer = setTimeout(() => {
          if (promptFeedbackEl) {
            promptFeedbackEl.textContent = "";
            promptFeedbackEl.removeAttribute("data-state");
          }
          promptCopyTimer = undefined;
        }, COPY_FEEDBACK_RESET_MS);
      },
    });
    promptCodeEl = promptSection.code;
    promptFeedbackEl = promptSection.feedback;

    const commandSection = buildCodeSection({
      title: "commandHeading",
      buttonLabel: "copyCommand",
      buttonClass: "dev-annotate-setup-secondary",
      buttonTestId: "dev-annotate-copy-command",
      preClass: "dev-annotate-setup-code dev-annotate-setup-command",
      preTestId: "dev-annotate-setup-command",
      onCopy: async () => {
        const copied = await copyTextWithFallback(commandCodeEl?.textContent ?? "", doc, dialog);
        if (commandFeedbackEl) {
          commandFeedbackEl.dataset.state = copied ? "copied" : "failed";
          commandFeedbackEl.textContent = feedbackText(commandFeedbackEl.dataset.state);
        }
        if (commandCopyTimer !== undefined) clearTimeout(commandCopyTimer);
        commandCopyTimer = setTimeout(() => {
          if (commandFeedbackEl) {
            commandFeedbackEl.textContent = "";
            commandFeedbackEl.removeAttribute("data-state");
          }
          commandCopyTimer = undefined;
        }, COPY_FEEDBACK_RESET_MS);
      },
    });
    commandCodeEl = commandSection.code;
    commandFeedbackEl = commandSection.feedback;

    body.append(intro, promptSection.section, commandSection.section);

    const footer = doc.createElement("footer");
    footer.className = "dev-annotate-setup-footer";
    const closeFooterBtn = doc.createElement("button");
    closeFooterBtn.type = "button";
    closeFooterBtn.className = "dev-annotate-setup-secondary";
    bindSetupText((text) => {
      closeFooterBtn.textContent = text.close;
    });
    closeFooterBtn.addEventListener?.("click", closeSetupDialog);
    footer.append(closeFooterBtn);

    content.append(header, body, footer);
    dialog.append(content);

    dialog.addEventListener?.("click", (event) => {
      if (isDialogBackdropClick(dialog, event as MouseEvent)) {
        closeSetupDialog();
      }
    });
    dialog.addEventListener?.("close", () => {
      clearFeedback();
      restoreSetupFocus();
    });

    doc.body.append(dialog);
    setupDialog = dialog;
    return dialog;
  };

  const openSetupDialog = (event?: Event) => {
    event?.stopPropagation?.();
    const dialog = ensureSetupDialog();
    const origin = resolvePageOrigin(doc);
    if (promptCodeEl) promptCodeEl.textContent = formatDevAnnotationPrompt(origin);
    if (commandCodeEl) commandCodeEl.textContent = formatDevAnnotationCommand(origin);
    clearFeedback();
    if (!dialog.open) {
      if (typeof dialog.showModal === "function") {
        dialog.showModal();
      } else {
        dialog.open = true;
        dialog.setAttribute("open", "");
      }
    }
  };
  setupBtn.addEventListener?.("click", openSetupDialog);

  const syncAnnotationState = () => {
    const enabled = isDevAnnotationEnabled(doc);
    if (enabled) {
      setupBtn.remove();
      closeSetupDialog();
    } else if (setupBtn.parentNode !== bar) {
      if (typeof bar.insertBefore === "function") {
        bar.insertBefore(setupBtn, right);
      } else {
        bar.append(setupBtn);
      }
    }
  };

  if (isDevAnnotationEnabled(doc)) {
    bar.append(left, right);
  } else {
    bar.append(left, setupBtn, right);
  }
  doc.body.append(bar);

  const ObserverCtor = resolveMutationObserver(doc);
  let bodyObserver: MutationObserver | null = null;
  let barObserver: MutationObserver | null = null;
  let langObserver: MutationObserver | null = null;
  if (ObserverCtor) {
    try {
      bodyObserver = new ObserverCtor(() => syncAnnotationState());
      bodyObserver.observe(doc.body, { subtree: true, childList: true });
      barObserver = new ObserverCtor(() => syncAnnotationState());
      barObserver.observe(bar, {
        subtree: true,
        childList: true,
        attributes: true,
        attributeFilter: ["data-wgse-annotate-ui", "class"],
      });
      if (doc.documentElement) {
        langObserver = new ObserverCtor(() => refreshSetupText());
        langObserver.observe(doc.documentElement, { attributes: true, attributeFilter: ["lang"] });
      }
    } catch {
      bodyObserver?.disconnect();
      barObserver?.disconnect();
      langObserver?.disconnect();
      bodyObserver = null;
      barObserver = null;
      langObserver = null;
    }
  }

  const stopAgeTimer = startVisibleInterval(updateAges, DEV_BUILD_AGE_REFRESH_MS, doc);
  return () => {
    stopAgeTimer();
    clearFeedback();
    bodyObserver?.disconnect();
    barObserver?.disconnect();
    langObserver?.disconnect();
    closeSetupDialog();
    setupDialog?.remove();
    bar.remove();
  };
}
