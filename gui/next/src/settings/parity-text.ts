import type { StoragePlacement } from "./folders.ts";

const fallback = {
  output_directory: "Outputs",
  temp_directory: "Temporary work",
  mygenomes_library: "My Genomes library",
  reference_library: "Reference Data library",
  reference_genome_library: "Reference Genome library",
  log_dir: "Log directory",
  choose: "Choose folder…",
  chooseNamed: "Choose folder for %{folder}",
  folderDefault: "Default location",
  useDefault: "Use default",
  changeFolder: "Change %{folder}?",
  folderDecision: "Move the existing contents, or leave them where they are and only change the setting.",
  sameVolume: "Moves on the same volume use a rename. Moves to another volume require enough free space for a copy.",
  moveContents: "Move contents",
  changeOnly: "Change setting only",
  resetHelp: "Existing files stay where they are.",
  movingFolder: "Moving folder…",
  folderSaved: "Folder saved. Restart WGS Extract to apply it to the running CLI.",
  folderSaveError: "Couldn’t save the folder. Reload Settings and try again.",
  cloudWarning: "This folder appears to be cloud-synced. Files here may be uploaded by your sync provider.",
  networkWarning: "This folder appears to be on a network filesystem. Use a local drive for faster access.",
  placementUnavailable: "Storage warnings are unavailable until the CLI runtime is ready.",
  checkUsage: "Check disk use",
  refreshUsage: "Refresh disk use",
  checkingUsage: "Measuring folder sizes…",
  usageUnavailable: "Couldn’t measure folder sizes. Try again.",
  used: "%{size} used",
  atomic: "Write outputs atomically",
  atomicHelp: "Write to temporary files first, then publish completed outputs.",
  reportHelp:
    "Build a local report with run diagnostics and selected log lines. Review the redacted text before sharing.",
  reportSource: "Include diagnostics from",
  reportLatest: "Latest run",
  reportFailed: "Last failed run",
  reportTitle: "Issue title (optional)",
  reportDescription: "What happened? (optional)",
  reportOptions: "Report options",
  reportLogLines: "Log lines to include",
  reportLinkLimit: "Maximum link length",
  reportBusy: "Preparing redacted report…",
  reportUnavailable: "Couldn’t prepare a redacted report. Check the CLI setup and try again.",
  reportShortened: "This preview was shortened to fit in the GitHub link.",
  reportOpen: "Open a prefilled GitHub issue",
  reportConsent: "Send this draft to GitHub?",
  reportConsentHelp:
    "Opening the draft sends the title and report shown above to GitHub in your browser. Nothing is submitted automatically. Check the preview for private information before continuing.",
  reportConfirm: "Open draft on GitHub",
  reportOpened: "The draft opened in your browser. Review it there before submitting.",
  reportOpenError: "Couldn’t open the draft. Check Network settings or refresh the preview and try again.",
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
