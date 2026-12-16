import { message, plural } from "../locale.ts";
import type { JobStatus } from "./api.ts";

export const statusLabel: Record<JobStatus, string> = {
  get running() {
    return message("next.jobs.status.running");
  },
  get queued() {
    return message("next.jobs.status.queued");
  },
  get succeeded() {
    return message("next.jobs.status.succeeded");
  },
  get failed() {
    return message("next.jobs.status.failed");
  },
  get cancelled() {
    return message("next.jobs.status.cancelled");
  },
  get interrupted() {
    return message("next.jobs.status.interrupted");
  },
};

export const jobsText = {
  get jobs() {
    return message("next.jobs.jobs");
  },
  get result() {
    return message("next.jobs.result");
  },
  get intro() {
    return message("next.jobs.intro");
  },
  get stop() {
    return message("next.jobs.stop");
  },
  get loading() {
    return message("next.jobs.loading");
  },
  get empty() {
    return message("next.jobs.empty");
  },
  get emptyHelp() {
    return message("next.jobs.emptyHelp");
  },
  get disconnected() {
    return message("next.jobs.disconnected");
  },
  get unavailable() {
    return message("next.jobs.unavailable");
  },
  staleAt: (time: string) => message("next.jobs.staleAt", { time }),
  get retry() {
    return message("next.jobs.retry");
  },
  get running() {
    return message("next.jobs.running");
  },
  get queued() {
    return message("next.jobs.queued");
  },
  get downloads() {
    return message("next.jobs.downloads");
  },
  get attention() {
    return message("next.jobs.attention");
  },
  get history() {
    return message("next.jobs.history");
  },
  get backgroundChecks() {
    return message("next.jobs.backgroundChecks");
  },
  showBackgroundChecks: (count: number) => message("next.jobs.showBackgroundChecks", { count }),
  get hideBackgroundChecks() {
    return message("next.jobs.hideBackgroundChecks");
  },
  get nothingRunning() {
    return message("next.jobs.nothingRunning");
  },
  get nothingQueued() {
    return message("next.jobs.nothingQueued");
  },
  get nothingStopped() {
    return message("next.jobs.nothingStopped");
  },
  get noHistory() {
    return message("next.jobs.noHistory");
  },
  get noDownloads() {
    return message("next.jobs.noDownloads");
  },
  get historyHelp() {
    return message("next.jobs.historyHelp");
  },
  get removeFromHistory() {
    return message("next.jobs.removeFromHistory");
  },
  removeHistoryJob: (job: string) => message("next.jobs.removeHistoryJob", { job }),
  selectHistoryJob: (job: string) => message("next.jobs.selectHistoryJob", { job }),
  get selectAllHistory() {
    return message("next.jobs.selectAllHistory");
  },
  removeSelected: (count: number) => message("next.jobs.removeSelected", { count }),
  get clearFinishedHistory() {
    return message("next.jobs.clearFinishedHistory");
  },
  removeHistorySingleTitle: (job: string) => message("next.jobs.removeHistorySingleTitle", { job }),
  removeHistorySelectedTitle: (count: number) =>
    plural(
      { one: "next.jobs.removeHistorySelectedTitle.one", other: "next.jobs.removeHistorySelectedTitle.other" },
      count
    ),
  clearHistoryTitle: (count: number) =>
    plural({ one: "next.jobs.clearHistoryTitle.one", other: "next.jobs.clearHistoryTitle.other" }, count),
  get removeHistoryCopy() {
    return message("next.jobs.removeHistoryCopy");
  },
  get removeHistoryBulkCopy() {
    return message("next.jobs.removeHistoryBulkCopy");
  },
  get clearHistoryCopy() {
    return message("next.jobs.clearHistoryCopy");
  },
  get keepHistory() {
    return message("next.jobs.keepHistory");
  },
  get confirmRemoveHistory() {
    return message("next.jobs.confirmRemoveHistory");
  },
  historyRemoved: (count: number) =>
    plural({ one: "next.jobs.historyRemoved.one", other: "next.jobs.historyRemoved.other" }, count),
  get removeHistoryActiveError() {
    return message("next.jobs.removeHistoryActiveError");
  },
  get removeHistoryFailed() {
    return message("next.jobs.removeHistoryFailed");
  },
  get downloadsHelp() {
    return message("next.jobs.downloadsHelp");
  },
  get queueReasonUnknown() {
    return message("next.jobs.queueReasonUnknown");
  },
  queuePosition: (position: number) => message("next.jobs.queuePosition", { position }),
  queueEta: (time: string) => message("next.jobs.queueEta", { time }),
  get alternate() {
    return message("next.jobs.alternate");
  },
  get stopping() {
    return message("next.jobs.stopping");
  },
  get working() {
    return message("next.jobs.working");
  },
  activeCount: (count: number) =>
    plural({ one: "next.jobs.activeCount.one", other: "next.jobs.activeCount.other" }, count),
  estimate: (time: string, wholeJob: boolean) =>
    wholeJob ? message("next.jobs.estimate.with", { time }) : message("next.jobs.estimate.without", { time }),
  countInRail: (count: number) => message("next.jobs.countInRail", { count }),
  progressFor: (op: string) => message("next.jobs.progressFor", { op }),
  stepPercent: (value: string) => message("next.jobs.stepPercent", { value }),
  transferred: (done: string, total?: string) =>
    total ? message("next.jobs.transferred.with", { done, total }) : message("next.jobs.transferred.without", { done }),
  started: (time: string) => message("next.jobs.started", { time }),
  warningCount: (count: number) =>
    plural({ one: "next.jobs.warningCount.one", other: "next.jobs.warningCount.other" }, count),
  outputCount: (count: number) =>
    plural({ one: "next.jobs.outputCount.one", other: "next.jobs.outputCount.other" }, count),
  get log() {
    return message("next.jobs.log");
  },
  get loadLog() {
    return message("next.jobs.loadLog");
  },
  get noLog() {
    return message("next.jobs.noLog");
  },
  get waitForLog() {
    return message("next.jobs.waitForLog");
  },
  get logFailed() {
    return message("next.jobs.logFailed");
  },
  get logMissing() {
    return message("next.jobs.logMissing");
  },
  get logSessionExpired() {
    return message("next.jobs.logSessionExpired");
  },
  get logUnavailable() {
    return message("next.jobs.logUnavailable");
  },
  get jobOutput() {
    return message("next.jobs.jobOutput");
  },
  get logTruncated() {
    return message("next.jobs.logTruncated");
  },
  get fullLog() {
    return message("next.jobs.fullLog");
  },
  get followLog() {
    return message("next.jobs.followLog");
  },
  get copyLog() {
    return message("next.jobs.copyLog");
  },
  get copyErrorAndLog() {
    return message("next.jobs.copyErrorAndLog");
  },
  get copySectionCommand() {
    return message("next.jobs.copySectionCommand");
  },
  get copySectionError() {
    return message("next.jobs.copySectionError");
  },
  get copySectionLog() {
    return message("next.jobs.copySectionLog");
  },
  get errorAndLogCopied() {
    return message("next.jobs.errorAndLogCopied");
  },
  get viewLog() {
    return message("next.jobs.viewLog");
  },
  get hideLog() {
    return message("next.jobs.hideLog");
  },
  get logCopied() {
    return message("next.jobs.logCopied");
  },
  get logCopyFailed() {
    return message("next.jobs.logCopyFailed");
  },
  get jobCommand() {
    return message("next.jobs.jobCommand");
  },
  get commandText() {
    return message("next.jobs.commandText");
  },
  get commandCopied() {
    return message("next.jobs.commandCopied");
  },
  get commandCopyFailed() {
    return message("next.jobs.commandCopyFailed");
  },
  get copyCommand() {
    return message("next.jobs.copyCommand");
  },
  get powerShell() {
    return message("next.jobs.powerShell");
  },
  get posixShell() {
    return message("next.jobs.posixShell");
  },
  get refreshLog() {
    return message("next.jobs.refreshLog");
  },
  stopTitle: (op: string) => message("next.jobs.stopTitle", { op }),
  get stopCopy() {
    return message("next.jobs.stopCopy");
  },
  get stopDownloadCopy() {
    return message("next.jobs.stopDownloadCopy");
  },
  get keepRunning() {
    return message("next.jobs.keepRunning");
  },
  get confirmStop() {
    return message("next.jobs.confirmStop");
  },
  get startOver() {
    return message("next.jobs.startOver");
  },
  get resume() {
    return message("next.jobs.resume");
  },
  get resumeHelp() {
    return message("next.jobs.resumeHelp");
  },
  get resumeDownload() {
    return message("next.jobs.resumeDownload");
  },
  get downloadResumeHelp() {
    return message("next.jobs.downloadResumeHelp");
  },
  get downloadTitle() {
    return message("next.jobs.downloadTitle");
  },
  get downloadDisclosure() {
    return message("next.jobs.downloadDisclosure");
  },
  get downloadHosts() {
    return message("next.jobs.downloadHosts");
  },
  get downloadFolders() {
    return message("next.jobs.downloadFolders");
  },
  get downloadLicence() {
    return message("next.jobs.downloadLicence");
  },
  downloadFiles: (count: number) => message("next.jobs.downloadFiles", { count }),
  get downloadBlocked() {
    return message("next.jobs.downloadBlocked");
  },
  get downloadLow() {
    return message("next.jobs.downloadLow");
  },
  get allowDownload() {
    return message("next.jobs.allowDownload");
  },
  get cancel() {
    return message("next.jobs.cancel");
  },
  get openSettings() {
    return message("next.jobs.openSettings");
  },
  get actionError() {
    return message("next.jobs.actionError");
  },
  get actionAlreadyFinished() {
    return message("next.jobs.actionAlreadyFinished");
  },
  get actionDismiss() {
    return message("next.jobs.actionDismiss");
  },
  get actionJobMissing() {
    return message("next.jobs.actionJobMissing");
  },
  get actionReload() {
    return message("next.jobs.actionReload");
  },
  get actionSessionExpired() {
    return message("next.jobs.actionSessionExpired");
  },
  get actionUnavailable() {
    return message("next.jobs.actionUnavailable");
  },
  get rerunSending() {
    return message("next.jobs.rerunSending");
  },
  get rerunAccepted() {
    return message("next.jobs.rerunAccepted");
  },
  get rerunWaiting() {
    return message("next.jobs.rerunWaiting");
  },
  get allowRerun() {
    return message("next.jobs.allowRerun");
  },
  get allowRerunHelp() {
    return message("next.jobs.allowRerunHelp");
  },
  get actionDemo() {
    return message("next.jobs.actionDemo");
  },
  get queuedNew() {
    return message("next.jobs.queuedNew");
  },
  get viewResult() {
    return message("next.jobs.viewResult");
  },
  get unavailableResult() {
    return message("next.jobs.unavailableResult");
  },
  get files() {
    return message("next.jobs.files");
  },
  get noFiles() {
    return message("next.jobs.noFiles");
  },
  get warnings() {
    return message("next.jobs.warnings");
  },
  get outcome() {
    return message("next.jobs.outcome");
  },
  get resultMissing() {
    return message("next.jobs.resultMissing");
  },
  get resultError() {
    return message("next.jobs.resultError");
  },
  get pathIssue() {
    return message("next.jobs.pathIssue");
  },
  get previousJob() {
    return message("next.jobs.previousJob");
  },
  get unknownDiagnostic() {
    return message("next.jobs.unknownDiagnostic");
  },
  get oldServer() {
    return message("next.jobs.oldServer");
  },
};
