import { message, plural } from "./locale.ts";

export const text = {
  quickFix: (count: number) => plural({ one: "next.shell.quickFix.one", other: "next.shell.quickFix.other" }, count),
  get readySourceFiles() {
    return message("next.shell.readySourceFiles");
  },
  get compressedCopy() {
    return message("next.shell.compressedCopy");
  },
  get needsCompressedCopy() {
    return message("next.shell.needsCompressedCopy");
  },
  get variantCannotUse() {
    return message("next.shell.variantCannotUse");
  },
  possibleVariantSources: (names: string, person?: string) =>
    person
      ? message("next.shell.possibleVariantSources.named", { names, person })
      : message("next.shell.possibleVariantSources.unnamed", { names }),
  get library() {
    return message("next.shell.library");
  },
  get convert() {
    return message("next.shell.convert");
  },
  get dnaTest() {
    return message("next.shell.dnaTest");
  },
  get personUnavailable() {
    return message("next.shell.personUnavailable");
  },
  get linkAmbiguous() {
    return message("next.shell.linkAmbiguous");
  },
  get jobAmbiguous() {
    return message("next.jobs.resultAmbiguous");
  },
  get useDifferentFile() {
    return message("next.shell.useDifferentFile");
  },
  get title() {
    return message("next.shell.title");
  },
  get people() {
    return message("next.shell.people");
  },
  get person() {
    return message("next.library.summary.person");
  },
  get jobs() {
    return message("next.shell.jobs");
  },
  get allTools() {
    return message("next.shell.allTools");
  },
  get ancestry() {
    return message("next.shell.ancestry");
  },
  get references() {
    return message("next.shell.references");
  },
  get referenceGenomes() {
    return message("next.shell.referenceGenomes");
  },
  get programTools() {
    return message("next.shell.programTools");
  },
  get learn() {
    return message("next.shell.learn");
  },
  get settings() {
    return message("next.shell.settings");
  },
  get reportIssue() {
    return message("next.shell.reportIssue");
  },
  get theme() {
    return message("next.shell.theme");
  },
  get system() {
    return message("app.colorTheme.system");
  },
  get light() {
    return message("app.colorTheme.light");
  },
  get dark() {
    return message("app.colorTheme.dark");
  },
  get skip() {
    return message("next.shell.skip");
  },
  get disconnected() {
    return message("next.shell.disconnected");
  },
  get local() {
    return message("next.shell.local");
  },
  get remote() {
    return message("next.shell.remote");
  },
  get connected() {
    return message("next.shell.connected");
  },
  get connectionUnavailable() {
    return message("next.shell.connectionUnavailable");
  },
  get onComputer() {
    return message("next.shell.onComputer");
  },
  get onlineOnly() {
    return message("next.shell.onlineOnly");
  },
  get unknown() {
    return message("next.values.unknown");
  },
  makeAvailableFirst: (name: string) => message("next.shell.makeAvailableFirst", { name }),
  get onlineOnlyDownloadTitle() {
    return message("next.shell.onlineOnlyDownloadTitle");
  },
  onlineOnlyDownloadBody: (name: string) => message("next.shell.onlineOnlyDownloadBody", { name }),
  onlineOnlyUnconfirmedReference: (name: string) => message("next.shell.onlineOnlyUnconfirmedReference", { name }),
  get downloadAndContinue() {
    return message("next.shell.downloadAndContinue");
  },
  get search() {
    return message("next.shell.search");
  },
  get searchLabel() {
    return message("next.shell.searchLabel");
  },
  get noSearchResults() {
    return message("next.shell.noSearchResults");
  },
  get timeUnknown() {
    return message("next.shell.timeUnknown");
  },
  get progressUnknown() {
    return message("next.shell.progressUnknown");
  },
  downloading: (name: string) => message("next.shell.downloading", { name }),
  get jobProgress() {
    return message("next.shell.jobProgress");
  },
  get running() {
    return message("next.shell.running");
  },
  get queued() {
    return message("next.shell.queued");
  },
  get attention() {
    return message("next.shell.attention");
  },
  get relationship() {
    return message("next.shell.relationship");
  },
  get reviewFix() {
    return message("next.shell.reviewFix");
  },
  get details() {
    return message("next.shell.details");
  },
  get repairDetails() {
    return message("next.shell.repairDetails");
  },
  get paternal() {
    return message("next.shell.paternal");
  },
  get maternal() {
    return message("next.shell.maternal");
  },
  get yBasalCall() {
    return message("next.shell.yBasalCall");
  },
  get yFewMarkers() {
    return message("next.shell.yFewMarkers");
  },
  get yConflictingMarkers() {
    return message("next.shell.yConflictingMarkers");
  },
  get yExcludedSubclades() {
    return message("next.shell.yExcludedSubclades");
  },
  get yMarkerEvidence() {
    return message("next.shell.yMarkerEvidence");
  },
  yPathDerived: (count: number, formatted: string, ancestral?: string) => {
    const support = plural({ one: "next.shell.yPathDerived.one", other: "next.shell.yPathDerived.other" }, count, {
      formatted,
    });
    return ancestral === undefined ? support : message("next.shell.yPathDerived.ancestral", { support, ancestral });
  },
  yPathAncestral: (ancestral: string) => message("next.shell.yPathAncestral", { ancestral }),
  yPathAndBranch: (support: string, derived: string) => message("next.shell.yPathAndBranch", { support, derived }),
  yFinalBranchDerived: (count: number, formatted: string) =>
    plural({ one: "next.shell.yFinalBranchDerived.one", other: "next.shell.yFinalBranchDerived.other" }, count, {
      formatted,
    }),
  yFinalBranchAncestral: (ancestral: string) => message("next.shell.yFinalBranchAncestral", { ancestral }),
  yQc1: (score: string) => message("next.shell.yQc1", { score }),
  yQc2: (score: string) => message("next.shell.yQc2", { score }),
  yQc3: (score: string) => message("next.shell.yQc3", { score }),
  get yQcCaveat() {
    return message("next.shell.yQcCaveat");
  },
  lineageMarker: (marker: string) => message("next.shell.lineageMarker", { marker }),
  lineageQuality: (quality: string) => message("next.shell.lineageQuality", { quality }),
  get reviewFixHelp() {
    return message("next.shell.reviewFixHelp");
  },
  fixCount: (count: number) => plural({ one: "next.shell.fixCount.one", other: "next.shell.fixCount.other" }, count),
  reviewCount: (count: number) =>
    plural({ one: "next.shell.reviewCount.one", other: "next.shell.reviewCount.other" }, count),
  get choosePerson() {
    return message("next.shell.choosePerson");
  },
  get makeDna() {
    return message("next.shell.makeDna");
  },
  get dnaReady() {
    return message("next.shell.dnaReady");
  },
  get realignJob() {
    return message("next.shell.realignJob");
  },
  get alignJob() {
    return message("next.shell.alignJob");
  },
  get indexJob() {
    return message("next.shell.indexJob");
  },
  get referenceJob() {
    return message("next.shell.referenceJob");
  },
  get close() {
    return message("next.shell.close");
  },
  get needsIndex() {
    return message("next.shell.needsIndex");
  },
  get needsReference() {
    return message("next.shell.needsReference");
  },
  get needsIndexReference() {
    return message("next.shell.needsIndexReference");
  },
  get needsSorting() {
    return message("next.shell.needsSorting");
  },
  get rawReads() {
    return message("next.shell.rawReads");
  },
  get checkBeforeUse() {
    return message("next.shell.checkBeforeUse");
  },
  get notAligned() {
    return message("next.shell.notAligned");
  },
  get notInstalled() {
    return message("next.shell.notInstalled");
  },
  get referenceUnindexed() {
    return message("next.shell.referenceUnindexed");
  },
  get referenceIncomplete() {
    return message("next.shell.referenceIncomplete");
  },
  referenceNeeded: (name: string) => message("next.shell.referenceNeeded", { name }),
  get referenceAvailability() {
    return message("next.shell.referenceAvailability");
  },
  downloadSize: (size: string) => message("next.shell.downloadSize", { size }),
  get downloadSizeUnknown() {
    return message("next.shell.downloadSizeUnknown");
  },
  fileActions: (name: string) => message("next.shell.fileActions", { name }),
  get filesHeading() {
    return message("next.shell.filesHeading");
  },
  addFor: (name: string) => message("next.shell.addFor", { name }),
  get madeFrom() {
    return message("next.shell.madeFrom");
  },
  get noResults() {
    return message("next.shell.noResults");
  },
  get viewResult() {
    return message("next.shell.viewResult");
  },
  get jobDidNotFinish() {
    return message("next.shell.jobDidNotFinish");
  },
  get doWithGenome() {
    return message("next.shell.doWithGenome");
  },
  get estimateDepth() {
    return message("next.shell.estimateDepth");
  },
  get librarySource() {
    return message("next.shell.librarySource");
  },
  get chooseSource() {
    return message("next.shell.chooseSource");
  },
  get quickTasks() {
    return message("next.shell.quickTasks");
  },
  get alignmentSource() {
    return message("next.shell.alignmentSource");
  },
  get callsSource() {
    return message("next.shell.callsSource");
  },
  get chipSource() {
    return message("next.shell.chipSource");
  },
  get readsSource() {
    return message("next.shell.readsSource");
  },
  fileCount: (count: number) => plural({ one: "next.shell.fileCount.one", other: "next.shell.fileCount.other" }, count),
  get libraryHelp() {
    return message("next.shell.libraryHelp");
  },
  get loading() {
    return message("next.shell.loading");
  },
  get failed() {
    return message("next.shell.failed");
  },
  get retry() {
    return message("next.shell.retry");
  },
  get allPeople() {
    return message("next.shell.allPeople");
  },
  get unassigned() {
    return message("next.shell.unassigned");
  },
  get unassignedHelp() {
    return message("next.shell.unassignedHelp");
  },
  get needsReview() {
    return message("next.shell.needsReview");
  },
  get add() {
    return message("next.shell.add");
  },
  get addLater() {
    return message("next.shell.addLater");
  },
  get addHelp() {
    return message("next.shell.addHelp");
  },
  get browseForFiles() {
    return message("next.shell.browseForFiles");
  },
  get browseForFolder() {
    return message("next.shell.browseForFolder");
  },
  get dropFiles() {
    return message("next.shell.dropFiles");
  },
  get dropHelp() {
    return message("next.shell.dropHelp");
  },
  get droppedHelp() {
    return message("next.shell.droppedHelp");
  },
  get whichFiles() {
    return message("next.shell.whichFiles");
  },
  get supportedFiles() {
    return message("next.shell.supportedFiles");
  },
  get skipReport() {
    return message("next.shell.skipReport");
  },
  get pairedReads() {
    return message("next.shell.pairedReads");
  },
  get pairDetected() {
    return message("next.shell.pairDetected");
  },
  get noMateSelected() {
    return message("next.shell.noMateSelected");
  },
  get notMeasured() {
    return message("next.shell.notMeasured");
  },
  get notChecked() {
    return message("next.shell.notChecked");
  },
  get notApplicable() {
    return message("next.shell.notApplicable");
  },
  get reads() {
    return message("next.shell.reads");
  },
  get sex() {
    return message("next.shell.sex");
  },
  get kind() {
    return message("next.shell.kind");
  },
  get caller() {
    return message("next.shell.caller");
  },
  newPeopleCount: (count: number) =>
    plural({ one: "next.shell.newPeopleCount.one", other: "next.shell.newPeopleCount.other" }, count),
  addForPeople: (count: number, people: string) =>
    plural({ one: "next.shell.addForPeople.one", other: "next.shell.addForPeople.other" }, count, { people }),
  personRepairFile: (name: string, kind: string) => message("next.shell.personRepairFile", { name, kind }),
  thenReviewFixes: (files: string[]) =>
    files.length === 1 && files[0] !== undefined
      ? message("next.shell.thenReviewFixes.with", { file: files[0] })
      : message("next.shell.thenReviewFixes.without", { count: files.length }),
  foundFiles: (count: number) =>
    plural({ one: "next.shell.foundFiles.one", other: "next.shell.foundFiles.other" }, count),
  get changeSelection() {
    return message("next.shell.changeSelection");
  },
  get reviewFiles() {
    return message("next.shell.reviewFiles");
  },
  get selectFolderFiles() {
    return message("next.shell.selectFolderFiles");
  },
  addSelected: (count: number, limit: number) => message("next.shell.addSelected", { count, limit }),
  get whoseFile() {
    return message("next.shell.whoseFile");
  },
  get comparePeople() {
    return message("next.shell.comparePeople");
  },
  get cancelComparison() {
    return message("next.shell.cancelComparison");
  },
  get comparisonPending() {
    return message("next.shell.comparisonPending");
  },
  get comparisonCancelled() {
    return message("next.shell.comparisonCancelled");
  },
  get comparisonFailed() {
    return message("next.shell.comparisonFailed");
  },
  get comparisonHelp() {
    return message("next.shell.comparisonHelp");
  },
  get comparisonLimitations() {
    return message("next.shell.comparisonLimitations");
  },
  get comparisonUnsupported() {
    return message("next.shell.comparisonUnsupported");
  },
  get comparisonSize() {
    return message("next.shell.comparisonSize");
  },
  get comparisonPanel() {
    return message("next.shell.comparisonPanel");
  },
  get comparisonTime() {
    return message("next.shell.comparisonTime");
  },
  get comparisonInsufficient() {
    return message("next.shell.comparisonInsufficient");
  },
  get comparisonNoMatch() {
    return message("next.shell.comparisonNoMatch");
  },
  get comparisonIncomplete() {
    return message("next.shell.comparisonIncomplete");
  },
  get comparisonMatch() {
    return message("next.shell.comparisonMatch");
  },
  get comparisonAmbiguous() {
    return message("next.shell.comparisonAmbiguous");
  },
  comparisonEvidence: (score: string, sites: string, chromosomes: string, opposing: string) =>
    message("next.shell.comparisonEvidence", { score, sites, chromosomes, opposing }),
  chooseSuggestedPerson: (name: string) => message("next.shell.chooseSuggestedPerson", { name }),
  choseSuggestedPerson: (name: string) => message("next.shell.choseSuggestedPerson", { name }),
  get newPerson() {
    return message("next.shell.newPerson");
  },
  get personName() {
    return message("next.shell.personName");
  },
  get skipFile() {
    return message("next.shell.skipFile");
  },
  addCount: (count: number) => plural({ one: "next.shell.addCount.one", other: "next.shell.addCount.other" }, count),
  get adding() {
    return message("next.shell.adding");
  },
  addSummary: (added: number, pending: number, skipped: number) =>
    message("next.shell.addSummary", { added, pending, skipped }),
  get addSameName() {
    return message("next.shell.addSameName");
  },
  get addSaved() {
    return message("next.shell.addSaved");
  },
  get openPerson() {
    return message("next.shell.openPerson");
  },
  openNamedPerson: (name: string) => message("next.shell.openNamedPerson", { name }),
  get addFailed() {
    return message("next.shell.addFailed");
  },
  get addUnlisted() {
    return message("next.shell.addUnlisted");
  },
  get addFileChanged() {
    return message("next.shell.addFileChanged");
  },
  get addOutsideScope() {
    return message("next.shell.addOutsideScope");
  },
  get addReadOnly() {
    return message("next.shell.addReadOnly");
  },
  get addUncertain() {
    return message("next.shell.addUncertain");
  },
  get addReviewRequired() {
    return message("next.shell.addReviewRequired");
  },
  get addRefreshFailed() {
    return message("next.shell.addRefreshFailed");
  },
  get reviewIndex() {
    return message("next.shell.reviewIndex");
  },
  get indexConfirm() {
    return message("next.shell.indexConfirm");
  },
  get indexHelp() {
    return message("next.shell.indexHelp");
  },
  get indexRun() {
    return message("next.shell.indexRun");
  },
  get indexChecking() {
    return message("next.shell.indexChecking");
  },
  get indexStartFailed() {
    return message("next.shell.indexStartFailed");
  },
  get indexWorkspaceBusy() {
    return message("next.shell.indexWorkspaceBusy");
  },
  get indexSubmitted() {
    return message("next.shell.indexSubmitted");
  },
  get indexUncertain() {
    return message("next.shell.indexUncertain");
  },
  get viewIndexJob() {
    return message("next.shell.viewIndexJob");
  },
  get addIndexNeedsSort() {
    return message("next.shell.addIndexNeedsSort");
  },
  get allowedFolders() {
    return message("next.shell.allowedFolders");
  },
  get parentFolder() {
    return message("next.shell.parentFolder");
  },
  get browsing() {
    return message("next.shell.browsing");
  },
  get browseFailed() {
    return message("next.shell.browseFailed");
  },
  get noBrowseEntries() {
    return message("next.shell.noBrowseEntries");
  },
  get noBrowseRoots() {
    return message("next.shell.noBrowseRoots");
  },
  get browseTruncated() {
    return message("next.shell.browseTruncated");
  },
  get personNoFiles() {
    return message("next.shell.personNoFiles");
  },
  get editPerson() {
    return message("next.shell.editPerson");
  },
  get name() {
    return message("next.shell.name");
  },
  get note() {
    return message("next.shell.note");
  },
  get done() {
    return message("next.shell.done");
  },
  get aboutTitle() {
    return message("next.shell.aboutTitle");
  },
  get aboutVersionDetails() {
    return message("next.shell.aboutVersionDetails");
  },
  get aboutDaemonVersion() {
    return message("next.shell.aboutDaemonVersion");
  },
  get aboutNotices() {
    return message("next.shell.aboutNotices");
  },
  get aboutLicense() {
    return message("next.shell.aboutLicense");
  },
  get aboutAppVersion() {
    return message("next.shell.aboutAppVersion");
  },
  aboutAppVersionDev: (version: string) => message("next.shell.aboutAppVersionDev", { version }),
  get aboutCliVersion() {
    return message("next.shell.aboutCliVersion");
  },
  get aboutCopyVersions() {
    return message("next.shell.aboutCopyVersions");
  },
  get aboutVersionsCopied() {
    return message("next.shell.aboutVersionsCopied");
  },
  get aboutVersionsCopyFailed() {
    return message("next.shell.aboutVersionsCopyFailed");
  },
  aboutVersion: (version: string) => message("next.shell.aboutVersion", { version }),
  get aboutSource() {
    return message("next.shell.aboutSource");
  },
  get cancel() {
    return message("next.shell.cancel");
  },
  get saving() {
    return message("next.shell.saving");
  },
  get actions() {
    return message("next.shell.actions");
  },
  get removePersonFlow() {
    return message("next.shell.removePersonFlow");
  },
  get removePersonTitle() {
    return message("next.shell.removePersonTitle");
  },
  get removePerson() {
    return message("next.shell.removePerson");
  },
  removePersonHelp: (name: string) => message("next.shell.removePersonHelp", { name }),
  get personSaved() {
    return message("next.shell.personSaved");
  },
  get personRemoved() {
    return message("next.shell.personRemoved");
  },
  get unlistFileFlow() {
    return message("next.shell.unlistFileFlow");
  },
  unlistNamed: (name: string, location?: string) =>
    location
      ? message("next.shell.unlistNamed.with", { name, location })
      : message("next.shell.unlistNamed.without", { name }),
  get unlistFileTitle() {
    return message("next.shell.unlistFileTitle");
  },
  get unlistFile() {
    return message("next.shell.unlistFile");
  },
  get unlistFileHelp() {
    return message("next.shell.unlistFileHelp");
  },
  get unlistFileDeleteInstructions() {
    return message("next.shell.unlistFileDeleteInstructions");
  },
  get fileUnlisted() {
    return message("next.shell.fileUnlisted");
  },
  get unlistedFiles() {
    return message("next.shell.unlistedFiles");
  },
  get restoreFileTitle() {
    return message("next.shell.restoreFileTitle");
  },
  get restoreFile() {
    return message("next.shell.restoreFile");
  },
  restoreNamed: (name: string, location?: string) =>
    location
      ? message("next.shell.restoreNamed.with", { name, location })
      : message("next.shell.restoreNamed.without", { name }),
  get restoreFileHelp() {
    return message("next.shell.restoreFileHelp");
  },
  get fileRestored() {
    return message("next.shell.fileRestored");
  },
  get undo() {
    return message("next.shell.undo");
  },
  get dismiss() {
    return message("next.shell.dismiss");
  },
  get librarySavedRefreshRequired() {
    return message("next.shell.librarySavedRefreshRequired");
  },
  get libraryChanged() {
    return message("next.shell.libraryChanged");
  },
  get refreshLibrary() {
    return message("next.shell.refreshLibrary");
  },
  get refreshing() {
    return message("app.refreshing.title");
  },
  get libraryEditFailed() {
    return message("next.shell.libraryEditFailed");
  },
  get file() {
    return message("next.shell.file");
  },
  get build() {
    return message("next.shell.build");
  },
  get referenceTerm() {
    return message("next.shell.referenceTerm");
  },
  get referenceUnknown() {
    return message("next.shell.referenceUnknown");
  },
  get variantSourceHelp() {
    return message("next.shell.variantSourceHelp");
  },
  get depth() {
    return message("next.shell.depth");
  },
  get size() {
    return message("next.shell.size");
  },
  get state() {
    return message("next.shell.state");
  },
  get ready() {
    return message("next.shell.ready");
  },
  get indexPresent() {
    return message("next.shell.indexPresent");
  },
  get indexMissing() {
    return message("next.shell.indexMissing");
  },
  get coordinateSorted() {
    return message("next.shell.coordinateSorted");
  },
  get notCoordinateSorted() {
    return message("next.shell.notCoordinateSorted");
  },
  derivedFrom: (names: string) => message("next.shell.derivedFrom", { names }),
  inFolder: (folder: string) => message("next.shell.inFolder", { folder }),
  get personFolder() {
    return message("next.shell.personFolder");
  },
  derivedResults: (names: string) => message("next.shell.derivedResults", { names }),
  get needsFix() {
    return message("next.shell.needsFix");
  },
  get beingMade() {
    return message("next.shell.beingMade");
  },
  freeOn: (size: string, disk: string) => message("next.shell.freeOn", { size, disk }),
  get diskSpace() {
    return message("next.shell.diskSpace");
  },
  diskBudget: (size: string) => message("next.shell.diskBudget", { size }),
  get diskBudgetUnknown() {
    return message("next.shell.diskBudgetUnknown");
  },
  diskSomeEstimated: (size: string) => message("next.shell.diskSomeEstimated", { size }),
  get diskEstimateStale() {
    return message("next.shell.diskEstimateStale");
  },
  counts: (count: number, files: number) =>
    message("next.shell.libraryCounts", {
      people: plural({ one: "next.shell.peopleCount.one", other: "next.shell.peopleCount.other" }, count),
      files: text.fileCount(files),
    }),
  progress: (name: string) => message("next.shell.progress", { name }),
  get installed() {
    return message("next.shell.installed");
  },
  get classic() {
    return message("next.shell.classic");
  },
  get classicSetting() {
    return message("next.shell.classicSetting");
  },
  get demoSettings() {
    return message("next.shell.demoSettings");
  },
  get switchFailed() {
    return message("next.shell.switchFailed");
  },
  get updateFailed() {
    return message("next.shell.updateFailed");
  },
};
