import { message } from "../locale.ts";
import { text } from "../strings.ts";
import { setupLabel as label } from "./setup-labels.ts";

export const settingsText = {
  get setupRepair() {
    return message("app.nextSetup.failed");
  },
  get setup() {
    return message("next.settings.setup");
  },
  get setupSub() {
    return message("next.settings.setupSub");
  },
  get workspace() {
    return message("next.settings.workspace");
  },
  get workspaceHelp() {
    return message("next.settings.workspaceHelp");
  },
  get setupStorageHelp() {
    return message("next.settings.setupStorageHelp");
  },
  spaceFree: (size: string) => message("next.settings.spaceFree", { size }),
  get spaceUnknown() {
    return message("next.settings.spaceUnknown");
  },
  get setupWorkspace() {
    return message("next.settings.setupWorkspace");
  },
  get bundle() {
    return message("next.settings.bundle");
  },
  get bundleHelp() {
    return message("next.settings.bundleHelp");
  },
  get move() {
    return message("next.settings.move");
  },
  get change() {
    return message("next.settings.change");
  },
  get movePicker() {
    return message("next.settings.movePicker");
  },
  get openBundle() {
    return message("next.settings.openBundle");
  },
  get openBundleError() {
    return message("next.settings.openBundleError");
  },
  get moveConfirm() {
    return message("next.settings.moveConfirm");
  },
  get moveConfirmHelp() {
    return message("next.settings.moveConfirmHelp");
  },
  get moveAction() {
    return message("next.settings.moveAction");
  },
  get cancel() {
    return message("next.settings.cancel");
  },
  get moving() {
    return message("next.settings.moving");
  },
  get moved() {
    return message("next.settings.moved");
  },
  get moveRemaining() {
    return message("next.settings.moveRemaining");
  },
  get moveRemainingBeforeReload() {
    return message("next.settings.moveRemainingBeforeReload");
  },
  get reloadWorkspace() {
    return message("next.settings.reloadWorkspace");
  },
  get dismissRecovery() {
    return message("next.settings.dismissRecovery");
  },
  get pickError() {
    return message("next.settings.pickError");
  },
  get moveError() {
    return message("next.settings.moveError");
  },
  moveErrors: {
    get workspaceMoveBusy() {
      return message("next.settings.moveErrors.workspaceMoveBusy");
    },
    get workspaceMoveInProgress() {
      return message("next.settings.moveErrors.workspaceMoveInProgress");
    },
    get workspaceMoveStale() {
      return message("next.settings.moveErrors.workspaceMoveStale");
    },
    get workspaceMoveProtectedFolder() {
      return message("next.settings.moveErrors.workspaceMoveProtectedFolder");
    },
    get workspaceMoveSettingsLocked() {
      return message("next.settings.moveErrors.workspaceMoveSettingsLocked");
    },
  } as Record<string, string>,
  get analysisTools() {
    return message("next.settings.analysisTools");
  },
  get toolsHelp() {
    return message("next.settings.toolsHelp");
  },
  get reviewTools() {
    return message("next.settings.reviewTools");
  },
  get manageOptionalTools() {
    return message("next.settings.manageOptionalTools");
  },
  get checkTools() {
    return message("next.settings.checkTools");
  },
  toolsFound: (found: number, total: number) => message("next.settings.toolsFound", { found, total }),
  toolsUnavailable: (names: string) => message("next.settings.toolsUnavailable", { names }),
  cliVersion: (version: string) => message("next.settings.cliVersion", { version }),
  checkFailures: {
    get runtime_unavailable() {
      return message("next.settings.checkFailures.runtime_unavailable");
    },
    get check_rejected() {
      return message("next.settings.checkFailures.check_rejected");
    },
    get check_failed() {
      return message("next.settings.checkFailures.check_failed");
    },
    get check_timed_out() {
      return message("next.settings.checkFailures.check_timed_out");
    },
  },
  get checking() {
    return message("next.settings.checking");
  },
  checkingProgress: (checked: number, total: number) => message("next.settings.checkingProgress", { checked, total }),
  toolsLastChecked: (time: string) => message("next.settings.toolsLastChecked", { time }),
  get toolsUnchecked() {
    return message("next.settings.toolsUnchecked");
  },
  get check() {
    return message("next.settings.check");
  },
  toolStatuses: {
    get installed() {
      return message("next.settings.toolStatuses.installed");
    },
    get missing() {
      return message("next.settings.toolStatuses.missing");
    },
    get blocked() {
      return message("next.settings.toolStatuses.blocked");
    },
    get unavailable() {
      return message("next.settings.toolStatuses.unavailable");
    },
  },
  get toolInventory() {
    return message("next.settings.toolInventory");
  },
  get toolName() {
    return message("next.settings.toolName");
  },
  get toolStatus() {
    return message("next.settings.toolStatus");
  },
  get toolDiagnostic() {
    return message("next.settings.toolDiagnostic");
  },
  get toolVersion() {
    return message("next.settings.toolVersion");
  },
  get toolActions() {
    return message("next.settings.toolActions");
  },
  get toolVersionUnknown() {
    return message("next.settings.toolVersionUnknown");
  },
  toolGroup: (name: string) => message("next.settings.toolGroup", { name }),
  get toolFilter() {
    return message("next.settings.toolFilter");
  },
  get toolsAll() {
    return message("next.settings.toolsAll");
  },
  get toolsNotInstalled() {
    return message("next.settings.toolsNotInstalled");
  },
  get toolsNoMatches() {
    return message("next.settings.toolsNoMatches");
  },
  get searchTools() {
    return message("next.settings.searchTools");
  },
  get updateInSetup() {
    return message("next.settings.updateInSetup");
  },
  toolNotListed: (name: string) => message("next.settings.toolNotListed", { name }),
  get installEnvironment() {
    return message("next.settings.installEnvironment");
  },
  removeEnvironmentTools: (tools: string) => message("next.settings.removeEnvironmentTools", { tools }),
  reviewToolLicense: (name: string) => message("next.settings.reviewToolLicense", { name }),
  get readToolLicense() {
    return message("next.settings.readToolLicense");
  },
  get coreRuntime() {
    return label("coreRuntime", "Bundled programs");
  },
  get setupDownload() {
    return label(
      "setupDownload",
      "Setup may download Pixi, WGS Extract’s bundled programs and starter reference files from GitHub, and packages from conda-forge, Bioconda and PyPI. Your genome files are not sent."
    );
  },
  get setupAppleDownload() {
    return label(
      "setupAppleDownload",
      "If Xcode Command Line Tools are missing, macOS asks you to install them from Apple."
    );
  },
  get setupSteps() {
    return label("setupSteps", "Installation steps");
  },
  get setupStepFallback() {
    return label("setupStepFallback", "Setup step");
  },
  setupStepStatus: (status: string) =>
    status === "ok"
      ? label("stepOk", "Complete")
      : status === "warning"
        ? label("stepWarning", "Warning")
        : label("stepFailed", "Failed"),
  get setupPlanError() {
    return label("setupPlanError", "Couldn’t read the setup steps.");
  },
  get runSetup() {
    return label("runSetup", "Run Setup");
  },
  get rerunSetup() {
    return label("rerunSetup", "Rerun Setup");
  },
  get cancelSetup() {
    return label("cancelSetup", "Cancel Setup");
  },
  get setupCancelled() {
    return label("setupCancelled", "Setup cancelled. Check installed programs before continuing.");
  },
  get setupDone() {
    return label("setupDone", "Setup complete.");
  },
  get setupWarning() {
    return label("setupWarning", "Setup completed with warnings. Review the progress log.");
  },
  get setupFailed() {
    return label("setupFailed", "Setup didn’t finish. Review the progress log before trying again.");
  },
  get installRunning() {
    return label("installRunning", "In progress…");
  },
  get installOffline() {
    return label("installOffline", "To download, choose a Network mode other than Off.");
  },
  get acceptInstall() {
    return label("acceptInstall", "Accept license and install");
  },
  get confirmInstall() {
    return label("confirmInstall", "Download and install");
  },
  get confirmRemove() {
    return label("confirmRemove", "Remove environment");
  },
  installTool: (name: string) => label("installTool", "Install %{name}", { name }),
  removeTool: (name: string) => label("removeTool", "Remove %{name}", { name }),
  removeIncludes: (tools: string) =>
    label("removeIncludes", "This removes the WGS Extract-managed installation of: %{tools}.", { tools }),
  toolDownload: (target: string, source: string) =>
    label("toolDownload", "Downloads %{target} from %{source}. No genome files are sent.", { target, source }),
  get toolFinished() {
    return label("toolFinished", "Program changes complete. Check the list below.");
  },
  get toolFailed() {
    return label("toolFailed", "The program change did not finish. Review the installation log.");
  },
  get toolCancelled() {
    return label("toolCancelled", "Program change cancelled. Check the list before trying again.");
  },
  get progressLog() {
    return label("progressLog", "Installation log");
  },
  get copyLog() {
    return label("copyLog", "Copy log");
  },
  get logCopied() {
    return label("logCopied", "Log copied.");
  },
  get logCopyFailed() {
    return label("logCopyFailed", "Couldn’t copy the log. You can select and copy its text.");
  },
  get returnToTask() {
    return label("returnToTask", "Back to your task");
  },
  dependencySetup: (tool: string) => label("dependencySetup", "Set up %{tool}", { tool }),
  get toolProvenance() {
    return label("toolProvenance", "License and provenance");
  },
  get serverUnavailable() {
    return label("serverUnavailable", "WGS Extract isn’t ready");
  },
  get serverUnavailableHelp() {
    return label(
      "serverUnavailableHelp",
      "Your library and jobs appear once it starts. Try again, or open Setup to check the installation."
    );
  },
  get serverLog() {
    return label("serverLog", "View startup log");
  },
  get serverNoLog() {
    return label("serverNoLog", "No startup events have been recorded yet.");
  },
  get serverEvents(): Record<string, string> {
    return {
      starting: label("starting", "Starting bundled programs."),
      ready: label("ready", "WGS Extract is ready."),
      timed_out: label("timedOut", "WGS Extract took too long to start. Try again, or check Setup."),
      exited: label(
        "exited",
        "WGS Extract stopped unexpectedly. Open Setup to check the installation, then try again."
      ),
      refused: label("refused", "WGS Extract couldn’t start. Check your installation and folders in Setup."),
      incompatible: label("incompatible", "The bundled programs are out of date. Run Setup to update them."),
      failed: label("failed", "WGS Extract couldn’t start its bundled programs. Open Setup to check the installation."),
    };
  },
  updateAvailable: (version: string) => label("updateAvailable", "Update available: %{version}", { version }),
  get updateCurrent() {
    return label("updateCurrent", "You’re up to date.");
  },
  get updateOpenAbout() {
    return label("updateOpenAbout", "Open About");
  },
  get updateCheck() {
    return label("updateCheck", "Check for Updates…");
  },
  get updateNotes() {
    return label("updateNotes", "Release notes");
  },
  get toolLicenseUnavailable() {
    return message("next.settings.toolLicenseUnavailable");
  },
  get optional() {
    return message("next.settings.optional");
  },
  get installHelp() {
    return message("next.settings.installHelp");
  },
  get setupLink() {
    return message("next.settings.setupLink");
  },
  get references() {
    return message("next.settings.references");
  },
  get reviewReferences() {
    return message("next.settings.reviewReferences");
  },
  get reference() {
    return message("next.settings.reference");
  },
  get referenceHelp() {
    return message("next.settings.referenceHelp");
  },
  get library() {
    return message("next.settings.library");
  },
  get addFirst() {
    return message("next.settings.addFirst");
  },
  get networkSettings() {
    return message("next.settings.networkSettings");
  },
  get settings() {
    return text.settings;
  },
  get settingsSub() {
    return message("next.settings.settingsSub");
  },
  get folders() {
    return message("next.settings.folders");
  },
  get jobs() {
    return message("next.settings.jobs");
  },
  get outputHelp() {
    return message("next.settings.outputHelp");
  },
  get tempHelp() {
    return message("next.settings.tempHelp");
  },
  get roots() {
    return message("next.settings.roots");
  },
  get rootsHelp() {
    return message("next.settings.rootsHelp");
  },
  get rootsAccessOnly() {
    return message("next.settings.rootsAccessOnly");
  },
  get noRoots() {
    return message("next.settings.noRoots");
  },
  get addRoot() {
    return message("next.settings.addRoot");
  },
  get allowRoot() {
    return message("next.settings.allowRoot");
  },
  get allowRootHelp() {
    return message("next.settings.allowRootHelp");
  },
  get allowRootAction() {
    return message("next.settings.allowRootAction");
  },
  get removeRoot() {
    return message("next.settings.removeRoot");
  },
  removeRootLabel: (folder: string) => message("next.settings.removeRootLabel", { folder }),
  get removeRootConfirm() {
    return message("next.settings.removeRootConfirm");
  },
  get removeRootHelp() {
    return message("next.settings.removeRootHelp");
  },
  get restartRoots() {
    return message("next.settings.restartRoots");
  },
  get rootsApplied() {
    return message("next.settings.rootsApplied");
  },
  get rootsRestartFailed() {
    return message("next.settings.rootsRestartFailed");
  },
  get applyRootsNow() {
    return message("next.settings.applyRootsNow");
  },
  get applyRootsBusy() {
    return message("next.settings.applyRootsBusy");
  },
  get allowAnotherFolder() {
    return message("next.settings.allowAnotherFolder");
  },
  get allowFolderDeferred() {
    return message("next.settings.allowFolderDeferred");
  },
  get invalidRoot() {
    return message("next.settings.invalidRoot");
  },
  get rootsChanged() {
    return message("next.settings.rootsChanged");
  },
  get rootError() {
    return message("next.settings.rootError");
  },
  get awake() {
    return message("next.settings.awake");
  },
  get awakeHelp() {
    return message("next.settings.awakeHelp");
  },
  get concurrency() {
    return message("next.settings.concurrency");
  },
  get concurrencyHelp() {
    return message("next.settings.concurrencyHelp");
  },
  get display() {
    return message("next.settings.display");
  },
  get startup() {
    return message("next.settings.startup");
  },
  get next() {
    return message("next.settings.next");
  },
  get classic() {
    return message("next.settings.classic");
  },
  get save() {
    return message("next.settings.save");
  },
  get saved() {
    return message("next.settings.saved");
  },
  get restartSettings() {
    return message("next.settings.restartSettings");
  },
  get saveError() {
    return message("next.settings.saveError");
  },
  get loading() {
    return message("next.settings.loading");
  },
  get loadError() {
    return message("next.settings.loadError");
  },
  get demo() {
    return message("next.settings.demo");
  },
  get network() {
    return message("next.settings.network");
  },
  get consent() {
    return message("next.settings.consent");
  },
  get mode() {
    return message("next.settings.mode");
  },
  modes: {
    get automatic() {
      return message("next.settings.modes.automatic");
    },
    get full() {
      return message("next.settings.modes.full");
    },
    get low() {
      return message("next.settings.modes.low");
    },
    get off() {
      return message("next.settings.modes.off");
    },
  },
  detected: (cost: string) =>
    cost === "unconstrained" ? message("next.settings.detected.with") : message("next.settings.detected.without"),
  get allowUpdates() {
    return message("next.settings.allowUpdates");
  },
  get stayOffline() {
    return message("next.settings.stayOffline");
  },
  get updateDestination() {
    return message("next.settings.updateDestination");
  },
  get offline() {
    return message("next.settings.offline");
  },
  get publicDownloads() {
    return message("next.settings.publicDownloads");
  },
  get sampleOptIn() {
    return message("next.settings.sampleOptIn");
  },
  get remoteViewer() {
    return message("next.settings.remoteViewer");
  },
  get remoteViewerHelp() {
    return message("next.settings.remoteViewerHelp");
  },
  get openViewer() {
    return message("next.settings.openViewer");
  },
  get networkError() {
    return message("next.settings.networkError");
  },
  get diagnostics() {
    return message("next.settings.diagnostics");
  },
  get report() {
    return message("next.settings.report");
  },
  get previewReport() {
    return message("next.settings.previewReport");
  },
  get refreshReport() {
    return message("next.settings.refreshReport");
  },
  get reportPreview() {
    return message("next.settings.reportPreview");
  },
  get copyReport() {
    return message("next.settings.copyReport");
  },
  get copyReportText() {
    return message("next.settings.copyReportText");
  },
  get closePreview() {
    return message("next.settings.closePreview");
  },
  get copiedReport() {
    return message("next.settings.copiedReport");
  },
  get copyFailed() {
    return message("next.settings.copyFailed");
  },
  get reportOpenNetworkBlocked() {
    return message("next.settings.reportOpenNetworkBlocked");
  },
  get reportOpenExpired() {
    return message("next.settings.reportOpenExpired");
  },
  get reportOpenHostFailed() {
    return message("next.settings.reportOpenHostFailed");
  },
  get reportOpenFallback() {
    return message("next.settings.reportOpenFallback");
  },
  get reportOpenNewIssueLink() {
    return message("next.settings.reportOpenNewIssueLink");
  },
  get reportOpenNewTabFallback() {
    return message("next.settings.reportOpenNewTabFallback");
  },
  get reportOpenDraftLink() {
    return message("next.settings.reportOpenDraftLink");
  },
  get reportOpenNetworkLink() {
    return message("next.settings.reportOpenNetworkLink");
  },
  get reportPageIntro() {
    return message("next.settings.reportPageIntro");
  },
  get reportScreenshots() {
    return message("next.settings.reportScreenshots");
  },
  get reportScreenshotsPrivacy() {
    return message("next.settings.reportScreenshotsPrivacy");
  },
  get reportCaptureScreen() {
    return message("next.settings.reportCaptureScreen");
  },
  get reportCapturingScreen() {
    return message("next.settings.reportCapturingScreen");
  },
  get reportAttachImage() {
    return message("next.settings.reportAttachImage");
  },
  reportPasteHint: (max: number, maxSize: string) => message("next.settings.reportPasteHint", { max, maxSize }),
  get reportScreenshotCopy() {
    return message("next.settings.reportScreenshotCopy");
  },
  get reportScreenshotCopied() {
    return message("next.settings.reportScreenshotCopied");
  },
  get reportScreenshotCopyFailed() {
    return message("next.settings.reportScreenshotCopyFailed");
  },
  get reportScreenshotSave() {
    return message("next.settings.reportScreenshotSave");
  },
  get reportScreenshotRemove() {
    return message("next.settings.reportScreenshotRemove");
  },
  reportScreenshotRemoveLabel: (name: string) => message("next.settings.reportScreenshotRemoveLabel", { name }),
  get reportScreenshotErrorType() {
    return message("next.settings.reportScreenshotErrorType");
  },
  reportScreenshotErrorSize: (maxSize: string) => message("next.settings.reportScreenshotErrorSize", { maxSize }),
  get reportScreenshotErrorEmpty() {
    return message("next.settings.reportScreenshotErrorEmpty");
  },
  reportScreenshotErrorLimit: (max: number) => message("next.settings.reportScreenshotErrorLimit", { max }),
  get reportScreenshotCaptureError() {
    return message("next.settings.reportScreenshotCaptureError");
  },
  reportScreenshotPreviewAlt: (name: string) => message("next.settings.reportScreenshotPreviewAlt", { name }),
  get about() {
    return message("next.settings.about");
  },
  get useNamesInLinks() {
    return message("next.settings.useNamesInLinks");
  },
  get useNamesInLinksHelp() {
    return message("next.settings.useNamesInLinksHelp");
  },
  get computerName() {
    return message("next.settings.computerName");
  },
  get useType() {
    return message("next.settings.useType");
  },
  get useTypeHelp() {
    return message("next.settings.useTypeHelp");
  },
  get useTypeSettingsHelp() {
    return message("next.settings.useTypeSettingsHelp");
  },
  get useTypeSaved() {
    return message("next.settings.useTypeSaved");
  },
  get useTypeError() {
    return message("next.settings.useTypeError");
  },
  useTypeOptions: {
    personal: {
      get label() {
        return message("next.settings.useTypeOption.personal");
      },
      get help() {
        return message("next.settings.useTypeOption.personalHelp");
      },
    },
    academic: {
      get label() {
        return message("next.settings.useTypeOption.academic");
      },
      get help() {
        return message("next.settings.useTypeOption.academicHelp");
      },
    },
    commercial: {
      get label() {
        return message("next.settings.useTypeOption.commercial");
      },
      get help() {
        return message("next.settings.useTypeOption.commercialHelp");
      },
    },
  },
};
