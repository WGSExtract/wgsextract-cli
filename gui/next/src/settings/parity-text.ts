import { message } from "../locale.ts";
import type { StoragePlacement } from "./folders.ts";

const fallback = {
  get output_directory() {
    return message("next.storage.output_directory");
  },
  get temp_directory() {
    return message("next.storage.temp_directory");
  },
  get mygenomes_library() {
    return message("next.storage.mygenomes_library");
  },
  get reference_library() {
    return message("next.storage.reference_library");
  },
  get reference_genome_library() {
    return message("next.storage.reference_genome_library");
  },
  get log_dir() {
    return message("next.storage.log_dir");
  },
  get choose() {
    return message("next.storage.choose");
  },
  get chooseNamed() {
    return message("next.storage.chooseNamed");
  },
  get folderDefault() {
    return message("next.storage.folderDefault");
  },
  get useDefault() {
    return message("next.storage.useDefault");
  },
  get changeFolder() {
    return message("next.storage.changeFolder");
  },
  get folderDecision() {
    return message("next.storage.folderDecision");
  },
  get sameVolume() {
    return message("next.storage.sameVolume");
  },
  get moveContents() {
    return message("next.storage.moveContents");
  },
  get changeOnly() {
    return message("next.storage.changeOnly");
  },
  get resetHelp() {
    return message("next.storage.resetHelp");
  },
  get movingFolder() {
    return message("next.storage.movingFolder");
  },
  get folderSaved() {
    return message("next.storage.folderSaved");
  },
  get folderSaveError() {
    return message("next.storage.folderSaveError");
  },
  get cloudWarning() {
    return message("next.storage.cloudWarning");
  },
  get networkWarning() {
    return message("next.storage.networkWarning");
  },
  get placementUnavailable() {
    return message("next.storage.placementUnavailable");
  },
  get checkUsage() {
    return message("next.storage.checkUsage");
  },
  get refreshUsage() {
    return message("next.storage.refreshUsage");
  },
  get checkingUsage() {
    return message("next.storage.checkingUsage");
  },
  get usageUnavailable() {
    return message("next.storage.usageUnavailable");
  },
  get used() {
    return message("next.storage.used");
  },
  get atomic() {
    return message("next.storage.atomic");
  },
  get atomicHelp() {
    return message("next.storage.atomicHelp");
  },
  get reportHelp() {
    return message("next.storage.reportHelp");
  },
  get reportSource() {
    return message("next.storage.reportSource");
  },
  get reportLatest() {
    return message("next.storage.reportLatest");
  },
  get reportFailed() {
    return message("next.storage.reportFailed");
  },
  get reportTitle() {
    return message("next.storage.reportTitle");
  },
  get reportDescription() {
    return message("next.storage.reportDescription");
  },
  get reportOptions() {
    return message("next.storage.reportOptions");
  },
  get reportLogLines() {
    return message("next.storage.reportLogLines");
  },
  get reportLinkLimit() {
    return message("next.storage.reportLinkLimit");
  },
  get reportBusy() {
    return message("next.storage.reportBusy");
  },
  get reportUnavailable() {
    return message("next.storage.reportUnavailable");
  },
  get reportShortened() {
    return message("next.storage.reportShortened");
  },
  get reportOpen() {
    return message("next.storage.reportOpen");
  },
  get reportConsent() {
    return message("next.storage.reportConsent");
  },
  get reportConsentHelp() {
    return message("next.storage.reportConsentHelp");
  },
  get reportConfirm() {
    return message("next.storage.reportConfirm");
  },
  get reportOpened() {
    return message("next.storage.reportOpened");
  },
  get reportOpenError() {
    return message("next.storage.reportOpenError");
  },
};

export function parityText(labels?: Record<string, string>) {
  return { ...fallback, ...labels };
}

export function formatSetting(template: string, key: string, value: string) {
  return template.replace(`%{${key}}`, () => value);
}

export function storageWarning(labels: ReturnType<typeof parityText>, kind?: StoragePlacement) {
  return kind === "cloud" ? labels.cloudWarning : kind === "network" ? labels.networkWarning : undefined;
}
