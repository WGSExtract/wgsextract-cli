import { diskSize } from "../library.ts";
import { formatNumber, message, plural } from "../locale.ts";

export function referenceSize(bytes: number) {
  return bytes < 100_000
    ? formatNumber(bytes, { style: "unit", unit: "byte", unitDisplay: "long" })
    : diskSize(bytes / 1e9);
}

export const referenceText = {
  get view() {
    return message("next.references.view");
  },
  get someInstalled() {
    return message("next.references.someInstalled");
  },
  get emptyData() {
    return message("next.references.emptyData");
  },
  get intro() {
    return message("next.references.intro");
  },
  get genomesIntro() {
    return message("next.references.genomesIntro");
  },
  get dataIntro() {
    return message("next.references.dataIntro");
  },
  get allBuilds() {
    return message("next.references.allBuilds");
  },
  get ancestryReference() {
    return message("next.references.ancestryReference");
  },
  get filterStatus() {
    return message("next.references.filterStatus");
  },
  get filterAll() {
    return message("next.references.filterAll");
  },
  get filterInstalled() {
    return message("next.references.filterInstalled");
  },
  get filterNeeded() {
    return message("next.references.filterNeeded");
  },
  get filterNotInstalled() {
    return message("next.references.filterNotInstalled");
  },
  get filterViewer() {
    return message("next.references.filterViewer");
  },
  get searchGenomes() {
    return message("next.references.searchGenomes");
  },
  get searchData() {
    return message("next.references.searchData");
  },
  get noMatches() {
    return message("next.references.noMatches");
  },
  get size() {
    return message("next.references.size");
  },
  get details() {
    return message("next.references.details");
  },
  get viewerTag() {
    return message("next.references.viewerTag");
  },
  get manageVep() {
    return message("next.references.manageVep");
  },
  get updateAvailable() {
    return message("next.references.updateAvailable");
  },
  get unmatchedTitle() {
    return message("next.references.unmatchedTitle");
  },
  get coordinateMap() {
    return message("next.references.coordinateMap");
  },
  get builds() {
    return message("next.references.builds");
  },
  get learnReference() {
    return message("next.references.learnReference");
  },
  get installed() {
    return message("next.references.installedGenomes");
  },
  get checks() {
    return message("next.references.checks");
  },
  get result() {
    return message("next.references.result");
  },
  contigs: (count: number) => plural({ one: "next.references.contig", other: "next.references.contigs" }, count),
  countNs: (name: string) => message("next.references.countNs", { name }),
  aligner: (name: string) => message("next.references.aligner", { name }),
  get dataRoot() {
    return message("next.references.dataRoot");
  },
  get genomeRoot() {
    return message("next.references.genomeRoot");
  },
  get locations() {
    return message("next.references.locations");
  },
  get showPaths() {
    return message("next.references.showPaths");
  },
  get identifyReference() {
    return message("next.references.identifyReference");
  },
  get realignAction() {
    return message("next.references.realignAction");
  },
  get inspectFile() {
    return message("next.references.inspectFile");
  },
  get unmatchedCramHint() {
    return message("next.references.unmatchedCramHint");
  },
  get unmatchedReportedHint() {
    return message("next.references.unmatchedReportedHint");
  },
  get unmatchedGenericHint() {
    return message("next.references.unmatchedGenericHint");
  },
  get unmatchedVariantHint() {
    return message("next.references.unmatchedVariantHint");
  },
  get activeTransfers() {
    return message("next.references.activeTransfers");
  },
  get stopTransfer() {
    return message("next.references.stopTransfer");
  },
  get stopFailed() {
    return message("next.references.stopFailed");
  },
  get offlineViewerData() {
    return message("next.references.offlineViewerData");
  },
  get viewerDataIntro() {
    return message("next.references.viewerDataIntro");
  },
  get geneSpans() {
    return message("next.references.geneSpans");
  },
  get cytobands() {
    return message("next.references.cytobands");
  },
  get or() {
    return message("next.references.or");
  },
  get downloadWith() {
    return message("next.references.downloadWith");
  },
  get cytobandBuild() {
    return message("next.references.cytobandBuild");
  },
  get viewerDataPrivacy() {
    return message("next.references.viewerDataPrivacy");
  },
  get needed() {
    return message("next.references.needed");
  },
  get noReferenceFiles() {
    return message("next.references.noReferenceFiles");
  },
  get unassigned() {
    return message("next.references.unassigned");
  },
  get unknownBuild() {
    return message("next.references.unknownBuild");
  },
  get exactUnknown() {
    return message("next.references.exactUnknown");
  },
  reportedReference: (reference: string) => message("next.references.reportedReference", { reference }),
  get exampleName() {
    return message("next.references.exampleName");
  },
  get catalog() {
    return message("next.references.catalog");
  },
  get catalogName() {
    return message("next.references.catalogName");
  },
  get goodFor() {
    return message("next.references.goodFor");
  },
  get downloadColumn() {
    return message("next.references.downloadColumn");
  },
  get catalogNote() {
    return message("next.references.catalogNote");
  },
  moreReferences: (count: number) => message("next.references.moreReferences", { count }),
  get fewerReferences() {
    return message("next.references.fewerReferences");
  },
  get sizeUnknown() {
    return message("next.references.sizeUnknown");
  },
  get download() {
    return message("next.references.download");
  },
  downloadSize: (size: string) => message("next.references.downloadSize", { size }),
  downloadFor: (action: string, name: string) => message("next.references.downloadFor", { action, name }),
  get resume() {
    return message("next.references.resume");
  },
  get partialActive() {
    return message("next.references.partialActive");
  },
  installedSize: (size: string) => message("next.references.installedSize", { size }),
  get installedUnknownSize() {
    return message("next.references.installedUnknownSize");
  },
  usedBy: (names: string) => message("next.references.usedBy", { names }),
  neededBy: (names: string) => message("next.references.neededBy", { names }),
  usedFile: (person: string, file: string) => message("next.references.usedFile", { person, file }),
  neededFile: (person: string, file: string) => message("next.references.neededFile", { person, file }),
  get matchingCram() {
    return message("next.references.matchingCram");
  },
  get showFiles() {
    return message("next.references.showFiles");
  },
  get noCatalogContext() {
    return message("next.references.noCatalogContext");
  },
  get yParMasked() {
    return message("next.references.yParMasked");
  },
  get yParUnmasked() {
    return message("next.references.yParUnmasked");
  },
  referenceNames: {
    get T2Tv20() {
      return message("next.references.referenceNames.T2Tv20");
    },
    get T2Tv20u() {
      return message("next.references.referenceNames.T2Tv20u");
    },
    get "GRCh37-"() {
      return message("next.references.referenceNames.GRCh37-");
    },
    get "GRCh38-"() {
      return message("next.references.referenceNames.GRCh38-");
    },
    get "hs37-"() {
      return message("next.references.referenceNames.hs37-");
    },
  } as Record<string, string>,
  referenceUses: {
    get T2Tv20() {
      return message("next.references.referenceUses.T2Tv20");
    },
    get T2Tv20u() {
      return message("next.references.referenceUses.T2Tv20u");
    },
    get "GRCh37-"() {
      return message("next.references.referenceUses.GRCh37-");
    },
    get "GRCh38-"() {
      return message("next.references.referenceUses.GRCh38-");
    },
    get "hs37-"() {
      return message("next.references.referenceUses.hs37-");
    },
    get hs38() {
      return message("next.references.referenceUses.hs38");
    },
    get hs38d1() {
      return message("next.references.referenceUses.hs38d1");
    },
    get hs38DH() {
      return message("next.references.referenceUses.hs38DH");
    },
    get hs37d5() {
      return message("next.references.referenceUses.hs37d5");
    },
    get hs37() {
      return message("next.references.referenceUses.hs37");
    },
    get hg38() {
      return message("next.references.referenceUses.hg38");
    },
    get hg37() {
      return message("next.references.referenceUses.hg37");
    },
    get hg18() {
      return message("next.references.referenceUses.hg18");
    },
    get hg19() {
      return message("next.references.referenceUses.hg19");
    },
  } as Record<string, string>,
  get annotations() {
    return message("next.references.annotations");
  },
  get moreAnnotations() {
    return message("next.references.moreAnnotations");
  },
  get fewerAnnotations() {
    return message("next.references.fewerAnnotations");
  },
  get loading() {
    return message("next.references.loading");
  },
  get unavailable() {
    return message("next.references.unavailable");
  },
  get demo() {
    return message("next.references.demo");
  },
  get refresh() {
    return message("next.references.refresh");
  },
  get name() {
    return message("next.references.name");
  },
  get build() {
    return message("next.references.build");
  },
  get onDisk() {
    return message("next.references.onDisk");
  },
  get state() {
    return message("next.references.state");
  },
  get indexes() {
    return message("next.references.indexes");
  },
  get noIndexes() {
    return message("next.references.noIndexes");
  },
  actionsFor: (name: string) => message("next.references.actionsFor", { name }),
  get action() {
    return message("next.references.action");
  },
  get configured() {
    return message("next.references.configured");
  },
  get indexing() {
    return message("next.references.indexing");
  },
  get custom() {
    return message("next.references.custom");
  },
  get empty() {
    return message("next.references.empty");
  },
  get disconnected() {
    return message("next.references.disconnected");
  },
  get notSetUp() {
    return message("next.references.notSetUp");
  },
  get setupHelp() {
    return message("next.references.setupHelp");
  },
  get createFolders() {
    return message("next.references.createFolders");
  },
  get createdFolders() {
    return message("next.references.createdFolders");
  },
  get folderError() {
    return message("next.references.folderError");
  },
  get chooseFolder() {
    return message("next.references.chooseFolder");
  },
  get annotationsDisconnected() {
    return message("next.references.annotationsDisconnected");
  },
  get removalDisabled() {
    return message("next.references.removalDisabled");
  },
  get removalEnabled() {
    return message("next.references.removalEnabled");
  },
  get upgrade() {
    return message("next.references.upgrade");
  },
  get nonHttp() {
    return message("next.references.nonHttp");
  },
  review: (name: string) => message("next.references.review", { name }),
  reviewTitle: (name: string) => message("next.references.reviewTitle", { name }),
  get reviewFailed() {
    return message("next.references.reviewFailed");
  },
  get startRefused() {
    return message("next.references.startRefused");
  },
  get startDownload() {
    return message("next.references.startDownload");
  },
  get startUncertain() {
    return message("next.references.startUncertain");
  },
  get started() {
    return message("next.references.started");
  },
  get jobs() {
    return message("next.references.jobs");
  },
  get transferSize() {
    return message("next.references.transferSize");
  },
  cachedAmount: (size: string) => message("next.references.cachedAmount", { size }),
  get unknownTransferSize() {
    return message("next.references.unknownTransferSize");
  },
  get transferCost() {
    return message("next.references.transferCost");
  },
  get examples() {
    return message("next.references.datasets");
  },
  get publicExamples() {
    return message("next.references.publicExamples");
  },
  get dataType() {
    return message("next.references.dataType");
  },
  get examplesIntro() {
    return message("next.references.examplesIntro");
  },
  get examplesUnavailable() {
    return message("next.references.examplesUnavailable");
  },
  get loadingExamples() {
    return message("next.references.loadingExamples");
  },
  get examplesLink() {
    return message("next.references.browseDatasets");
  },
  get backToReferences() {
    return message("next.references.backToReferences");
  },
  exampleFiles: (count: number) =>
    plural({ one: "next.references.exampleFiles.one", other: "next.references.exampleFiles.other" }, count),
  get manage() {
    return message("next.references.manage");
  },
  get toolOffline() {
    return message("next.references.toolOffline");
  },
  verify: (name: string) => message("next.references.verify", { name }),
  index: (name: string) => message("next.references.index", { name }),
  get checkFailed() {
    return message("next.references.checkFailed");
  },
  get classic() {
    return message("next.references.classic");
  },
  get annotationNote() {
    return message("next.references.annotationNote");
  },
  status: {
    get installed() {
      return message("next.references.status.installed");
    },
    get update() {
      return message("next.references.updateAvailable");
    },
    get unindexed() {
      return message("next.references.status.unindexed");
    },
    get incomplete() {
      return message("next.references.status.incomplete");
    },
    get missing() {
      return message("next.references.status.missing");
    },
    get unknown() {
      return message("next.references.status.unknown");
    },
  },
  labels: {
    get clinvar() {
      return message("next.references.labels.clinvar");
    },
    get gnomad() {
      return message("next.references.labels.gnomad");
    },
    get revel() {
      return message("next.references.labels.revel");
    },
    get phylop() {
      return message("next.references.labels.phylop");
    },
    get cadd() {
      return message("next.references.labels.cadd");
    },
    get gerp() {
      return message("next.references.labels.gerp");
    },
    get spliceai() {
      return message("next.references.labels.spliceai");
    },
    get alphamissense() {
      return message("next.references.labels.alphamissense");
    },
    get pharmgkb() {
      return message("next.references.labels.pharmgkb");
    },
  } as Record<string, string>,
  buildLabel: {
    get hg18() {
      return message("next.references.buildLabel.hg18");
    },
    get hg19() {
      return message("next.references.buildLabel.hg19");
    },
    get hg38() {
      return message("next.references.buildLabel.hg38");
    },
    get t2t() {
      return message("next.references.buildLabel.t2t");
    },
  } as Record<string, string>,
  get vep() {
    return message("next.references.vep");
  },
  remove: (name: string) => message("next.references.remove", { name }),
  confirm: (name: string) => message("next.references.confirm", { name }),
  get genomeRemovalImpact() {
    return message("next.references.genomeRemovalImpact");
  },
  get keep() {
    return message("next.references.keep");
  },
  get checking() {
    return message("next.references.checking");
  },
  get removing() {
    return message("next.references.removing");
  },
  removed: (name: string) => message("next.references.removed", { name }),
  get inUse() {
    return message("next.references.inUse");
  },
  get removeFailed() {
    return message("next.references.removeFailed");
  },
};
