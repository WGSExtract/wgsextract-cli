import { message } from "../locale.ts";
// Preview catalog. See ARCHITECTURE.md for the translation handoff.
export const batchText = {
  get open() {
    return message("next.batch.open");
  },
  get analysis() {
    return message("next.batch.analysis");
  },
  get choose() {
    return message("next.batch.choose");
  },
  get people() {
    return message("next.batch.people");
  },
  get bestFile() {
    return message("next.batch.bestFile");
  },
  get review() {
    return message("next.batch.review");
  },
  get checking() {
    return message("next.batch.checking");
  },
  confirm: (title: string) => message("next.batch.confirm", { title }),
  get explanation() {
    return message("next.batch.explanation");
  },
  get ancestry() {
    return message("next.batch.ancestry");
  },
  get mt() {
    return message("next.batch.mt");
  },
  get y() {
    return message("next.batch.y");
  },
  get coverage() {
    return message("next.batch.coverage");
  },
  get fileInfo() {
    return message("next.batch.fileInfo");
  },
  get kits() {
    return message("next.batch.kits");
  },
  get mtData() {
    return message("next.batch.mtData");
  },
  get yData() {
    return message("next.batch.yData");
  },
  get kitData() {
    return message("next.batch.kitData");
  },
  get noFiles() {
    return message("next.batch.noFiles");
  },
  get noCompatible() {
    return message("next.batch.noCompatible");
  },
  get needsIndex() {
    return message("next.batch.needsIndex");
  },
  get yFemale() {
    return message("next.batch.yFemale");
  },
  get yUnknown() {
    return message("next.batch.yUnknown");
  },
  get checkFailed() {
    return message("next.batch.checkFailed");
  },
  get operationUnavailable() {
    return message("next.batch.operationUnavailable");
  },
  get savedUnavailable() {
    return message("next.batch.savedUnavailable");
  },
  get current() {
    return message("next.batch.current");
  },
  get pending() {
    return message("next.batch.pending");
  },
  skipped: (count: number) => message("next.batch.skipped", { count }),
  get runAgain() {
    return message("next.batch.runAgain");
  },
  get viewResult() {
    return message("next.batch.viewResult");
  },
  download: (parts: string) => message("next.batch.download", { parts }),
  downloadPart: (files: string, origins: string) => message("next.batch.downloadPart", { files, origins }),
  downloadPartInto: (files: string, origins: string, folders: string) =>
    message("next.batch.downloadPartInto", { files, origins, folders }),
  get missingData() {
    return message("next.batch.missingData");
  },
  offlineData: (description: string) => message("next.batch.offlineData", { description }),
  get downloadFailed() {
    return message("next.batch.downloadFailed");
  },
  get downloadChanged() {
    return message("next.batch.downloadChanged");
  },
  get sourceChanged() {
    return message("next.batch.sourceChanged");
  },
  get waitingForQuery() {
    return message("next.batch.waitingForQuery");
  },
  get localTime() {
    return message("next.batch.localTime");
  },
  get localOutput() {
    return message("next.batch.localOutput");
  },
  get localTemp() {
    return message("next.batch.localTemp");
  },
  unknown: (count: number) => message("next.batch.unknown", { count }),
  total: (known: string, unknown: string) => message("next.batch.total", { known, unknown }),
  get noneEligible() {
    return message("next.batch.noneEligible");
  },
  get cancelCheck() {
    return message("next.batch.cancelCheck");
  },
  get cancelRemaining() {
    return message("next.batch.cancelRemaining");
  },
  get batchBusy() {
    return message("next.batch.batchBusy");
  },
  get stopping() {
    return message("next.batch.stopping");
  },
  get cancelled() {
    return message("next.batch.cancelled");
  },
  get cancelFailed() {
    return message("next.batch.cancelFailed");
  },
  get batchUnavailable() {
    return message("next.batch.batchUnavailable");
  },
  get sizeUnknown() {
    return message("next.batch.sizeUnknown");
  },
  unknownSizeCount: (count: number) => message("next.batch.unknownSizeCount", { count }),
  atLeast: (time: string) => message("next.batch.atLeast", { time }),
  upTo: (time: string) => message("next.batch.upTo", { time }),
  timeRange: (low: string, high: string) => message("next.batch.timeRange", { low, high }),
};
