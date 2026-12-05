import { setupLabel as label } from "./setup-labels.ts";

export const settingsText = {
  setup: "Welcome to WGS Extract",
  setupSub: "Review your folders, analysis tools and network choices before you start.",
  workspace: "Users workspace",
  workspaceHelp:
    "Settings, My Genomes, reference libraries and temporary work. Moving the workspace moves the folders inside it.",
  setupStorageHelp:
    "The users workspace holds My Genomes, reference libraries and temporary work. Results normally go in wgse/ beside the lab input. The hidden bundle workspace holds the app’s bundle, state and logs.",
  spaceFree: (size: string) => `${size} free on this volume`,
  spaceUnknown: "Free space unavailable",
  setupWorkspace: "Where to keep your libraries and settings",
  bundle: "Bundle workspace",
  bundleHelp: "Hidden app-managed bundle, state and run logs. Uninstall preserves your user data.",
  move: "Move…",
  change: "Change…",
  movePicker: "Choose an empty folder for your users workspace",
  openBundle: "Open Bundle Workspace",
  openBundleError: "Couldn’t open the bundle workspace in your file manager.",
  moveConfirm: "Move the users workspace here?",
  moveConfirmHelp: "The app moves its user-managed folders, then reloads and starts a fresh CLI session when needed.",
  moveAction: "Move workspace",
  cancel: "Cancel",
  moving: "Moving workspace…",
  moved: "Workspace moved.",
  moveRemaining:
    "The new workspace is in use. The original is still at this recovery folder; check it before deleting anything:",
  moveRemainingBeforeReload: "The workspace moved. Copy this recovery path before reloading the app:",
  reloadWorkspace: "Reload app",
  dismissRecovery: "Dismiss recovery notice",
  pickError: "Couldn’t open the folder picker. Open Settings in the desktop app and try again.",
  moveError: "Couldn’t confirm the workspace move. Check the current location before trying again.",
  moveErrors: {
    workspaceMoveBusy: "The workspace is in use. Wait for running jobs or setup to finish, then try again.",
    workspaceMoveInProgress: "A workspace move is already in progress.",
    workspaceMoveStale: "The workspace changed in another window. Restart WGS Extract before trying again.",
    workspaceMoveProtectedFolder: "That folder is reserved by the app. Choose a different folder.",
    workspaceMoveSettingsLocked: "Another process is writing settings. Wait for it to finish, then try again.",
  } as Record<string, string>,
  analysisTools: "Analysis tools",
  tools: "Tools on this computer",
  toolsHelp: "Check mandatory and optional tools already on this computer. Checking never installs anything.",
  reviewTools: "Manage tools",
  checkTools: "Check installed tools",
  toolsFound: (found: number, total: number) => `${found} of ${total} required tools found.`,
  toolsUnavailable: (names: string) => ` Review these missing or unusable tools: ${names}.`,
  cliVersion: (version: string) => `WGS Extract CLI ${version}`,
  checkFailures: {
    runtime_unavailable:
      "The CLI runtime could not start. Check that a compatible WGS Extract CLI is installed, then check again.",
    check_rejected:
      "The CLI did not accept the offline tool check. Wait for active jobs or check the CLI version, then try again.",
    check_failed: "The offline tool check failed. Check the CLI installation and try again.",
    check_timed_out: "The offline tool check timed out. Wait for active jobs, then check again.",
  },
  checking: "Checking installed tools…",
  toolsUnchecked: "Tools haven’t been checked yet.",
  check: "Check again",
  toolStatuses: {
    installed: "Installed",
    missing: "Missing",
    blocked: "Found, but failed to run",
    unavailable: "Unavailable on this platform",
  },
  toolInventory: "Mandatory and optional tools",
  toolName: "Tool",
  toolStatus: "Status",
  toolDetails: "Version, path or reason",
  toolDiagnostic: "Details",
  toolEnvironment: "Environment",
  managedArtifacts: "Managed artifact",
  toolVersionUnknown: "Version not reported",
  toolMissing: "Executable not found.",
  environmentLifecycle: "Environment lifecycle",
  get environmentHelp() {
    return label(
      "environmentHelp",
      "Only install tools you need. Removing a shared environment removes all the tools it provides."
    );
  },
  environmentEmpty: "The current check reported no optional environments with lifecycle actions.",
  reviewToolLicense: (name: string) => `Review license for ${name}`,
  readToolLicense: "Read the full license in your browser:",
  get coreRuntime() {
    return label("coreRuntime", "Desktop runtime and core tools");
  },
  get setupDownload() {
    return label(
      "setupDownload",
      "Setup may download Pixi and the locked CLI and starter reference data from GitHub, and packages from conda-forge, Bioconda and PyPI. Your genome files are not sent."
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
  setupStepStatus: (status: string) =>
    status === "ok"
      ? label("stepOk", "Complete")
      : status === "warning"
        ? label("stepWarning", "Warning")
        : label("stepFailed", "Failed"),
  get setupPlanError() {
    return label("setupPlanError", "Couldn’t read the desktop setup steps.");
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
    return label("setupCancelled", "Setup cancelled. Check installed tools before continuing.");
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
    return label("toolFinished", "Tool changes complete. Check the inventory below.");
  },
  get toolFailed() {
    return label("toolFailed", "The tool change did not finish. Review the progress log.");
  },
  get toolCancelled() {
    return label("toolCancelled", "Tool change cancelled. Check the inventory before trying again.");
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
    return label("serverUnavailable", "The local WGS Extract job server is unavailable");
  },
  get serverUnavailableHelp() {
    return label(
      "serverUnavailableHelp",
      "Library and analysis jobs need a compatible local CLI runtime. Retry or open Setup to check the installation."
    );
  },
  get serverLog() {
    return label("serverLog", "View startup log");
  },
  get serverNoLog() {
    return label("serverNoLog", "The desktop host has not reported a startup event.");
  },
  get serverEvents(): Record<string, string> {
    return {
      starting: label("starting", "Starting the local CLI job server."),
      ready: label("ready", "The local CLI reported that it was ready."),
      timed_out: label("timedOut", "The local CLI did not report readiness before the startup deadline."),
      exited: label("exited", "The local CLI process exited. Check the runtime in Setup, then retry."),
      refused: label("refused", "The local CLI refused to start. Check the runtime and workspace in Setup."),
      incompatible: label(
        "incompatible",
        "This CLI is too old for the job server. Run Setup to install the bundled runtime."
      ),
      failed: label("failed", "The desktop host could not launch the local CLI. Check the runtime in Setup."),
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
  toolLicenseUnavailable:
    "The CLI did not report the license details. Use the CLI to check the license before installing.",
  optional: "Optional",
  mandatory: "Mandatory",
  installHelp: "Tool installation instructions",
  setupLink: "Open setup",
  references: "Reference genomes",
  reviewReferences: "Review reference data",
  reference:
    "If a file needs a reference genome, you’ll see the source and known size before downloading. Nothing is downloaded by opening setup.",
  referenceHelp:
    "A reference is the sequence your reads were aligned to. Each file needs the exact reference it was made with, not just the same build (GRCh37, GRCh38 or T2T).",
  library: "Continue to Library",
  continueAlignment: "Continue to BAM / CRAM",
  addFirst: "Add your first genome",
  networkSettings: "Network settings",
  settings: "Settings",
  settingsSub: "The app and CLI share your settings file.",
  folders: "Folders",
  jobs: "Jobs",
  output: "Outputs",
  outputHelp:
    "By default results go in wgse/ beside the lab input, or reuse its wgse/ folder. Lab files stay unchanged except for required adjacent indexes.",
  temp: "Temporary work",
  tempHelp: "Keep on an SSD, separate from lab inputs and output folders.",
  defaultTemp: "Default temporary folder",
  roots: "Folders WGS Extract may read",
  rootsHelp:
    "Additional folders for browsing and analysis. Your files stay where they are. Built-in library and output access is separate.",
  noRoots: "No additional folders",
  addRoot: "Add a folder…",
  allowRoot: "Allow access to this folder?",
  allowRootHelp: "WGS Extract can browse this folder and its subfolders, and create analysis outputs there.",
  allowRootAction: "Allow folder",
  removeRoot: "Remove",
  removeRootLabel: (folder: string) => `Remove access to ${folder}`,
  removeRootConfirm: "Remove this folder’s access?",
  removeRootHelp:
    "This won’t delete any files. Built-in access or access through another allowed folder is not affected.",
  restartRoots:
    "Restart WGS Extract to apply the folder changes. The running CLI can still use its previous permissions.",
  invalidRoot: "Choose an existing, readable local folder, not the root of a drive.",
  rootsChanged: "The allowed folders changed in another window. Reload Settings and try again.",
  rootError: "Couldn’t save the allowed folders. Reload Settings and try again.",
  awake: "Keep this computer awake while jobs run",
  awakeHelp: "A sleeping computer can pause the job.",
  concurrency: "Concurrent analysis jobs",
  concurrencyHelp:
    "One at a time is recommended. Downloads use a separate queue. Save, then restart WGS Extract to apply.",
  display: "Display",
  startup: "Interface on next launch",
  next: "Next",
  classic: "Classic",
  save: "Save settings",
  saved: "Settings saved.",
  restartSettings: "Restart WGS Extract before using these settings for new jobs.",
  saveError: "Couldn’t save settings. Reload the page and try again.",
  loading: "Loading desktop settings…",
  loadError: "Couldn’t load desktop settings.",
  demo: "Desktop settings and local tool checks are only available in the installed app.",
  network: "Network and privacy",
  consent:
    "Start offline, or allow the app to contact GitHub Releases to check for new versions. You can change this choice later.",
  mode: "Network mode",
  modes: { automatic: "Automatic", full: "Full", low: "Low data", off: "Off" },
  detected: (cost: string) => (cost === "unconstrained" ? "Current connection: Full" : "Current connection: Low data"),
  allowUpdates: "Allow update checks",
  stayOffline: "Stay offline",
  updateDestination: "Contact GitHub Releases to check for a new app version.",
  offline: "Default operations stay offline.",
  publicDownloads: "Public reference data and example genomes are downloaded only when you ask.",
  sampleOptIn:
    "Public downloads do not send your genome. Sending sample-derived data needs a separate opt-in that names the data and the destination.",
  remoteViewer: "Desktop remote viewer",
  remoteViewerHelp:
    "Connect to another computer through the genome viewer. Connecting requires its own destination and transfer review.",
  openViewer: "Open genome viewer",
  networkError: "Couldn’t save your network choice. Try again.",
  diagnostics: "Diagnostics",
  report: "Problem report",
  reportHelp:
    "Preview app and tool versions, offline check results and selected settings. No paths, logs, credentials or genome data.",
  previewReport: "Preview report",
  refreshReport: "Refresh report",
  reportPreview: "Redacted report preview",
  copyReport: "Copy report",
  closePreview: "Close preview",
  copiedReport: "Report copied.",
  copyFailed: "Couldn’t access the clipboard. Select and copy the report text instead.",
  about: "About",
  computerName: "Computer name",
};
