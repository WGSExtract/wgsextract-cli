import { diskSize } from "../library.ts";
import { message } from "../locale.ts";

export function referenceSize(bytes: number) {
  return bytes < 100_000
    ? new Intl.NumberFormat(undefined, { style: "unit", unit: "byte", unitDisplay: "long" }).format(bytes)
    : diskSize(bytes / 1e9);
}

export const referenceText = {
  intro:
    "The reference genomes your files were aligned to, plus annotation databases such as ClinVar. WGS Extract needs the exact reference to read a CRAM, call variants or make DNA-test files.",
  basics: "What’s a reference genome, and why are there several?",
  coordinateMap:
    "A reference genome is a named set of DNA sequences used as a coordinate map. Alignment places sequencing reads against that map, and variants describe differences from it. A reference is not an ideal or “normal” person.",
  builds:
    "Different builds number positions differently: GRCh37 (2009), GRCh38 (2013) and T2T-CHM13. Bundles within the same build can include different decoys and alternate sequences. A different bundle from the same build will not work for a CRAM.",
  learnReference: "Reference genomes, coordinates and liftover",
  installed: "Reference genomes on this computer",
  checks: "Checks and indexes",
  get result() {
    return message("next.references.result");
  },
  contigs: (count: number) => message("next.references.contigs", { count }),
  countNs: (name: string) => message("next.references.countNs", { name }),
  aligner: (name: string) => message("next.references.aligner", { name }),
  get dataRoot() {
    return message("next.references.dataRoot");
  },
  get genomeRoot() {
    return message("next.references.genomeRoot");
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
  offlineViewerData: "Offline viewer data",
  viewerDataIntro:
    "Local gene spans let you jump to a gene, and cytobands label regions on the chromosome. Paths below are relative to your configured reference library.",
  geneSpans: "Gene spans:",
  cytobands: "Cytobands:",
  or: "or",
  downloadWith: "Download explicitly with",
  cytobandBuild: "Use hg19 instead for GRCh37.",
  viewerDataPrivacy:
    "ACMG annotation data is separate. Per-run gnomAD and SpliceAI lookups require another opt-in because they send variant positions to Google Cloud Storage and Ensembl.",
  needed: "Reference genomes your files need",
  noReferenceFiles: "No aligned or variant files in My Genomes to compare yet.",
  unassigned: "Unassigned file",
  unknownBuild: "Build not identified",
  exactUnknown: "Exact reference not verified",
  reportedReference: (reference: string) => `Reported reference: ${reference}`,
  exampleName: "Example",
  catalog: "Other reference genomes",
  catalogName: "Name",
  goodFor: "Good for",
  downloadColumn: "Download",
  catalogNote: "Download sizes are local estimates when available. The files and indexes can use more space on disk.",
  moreReferences: (count: number) => `Show ${count} more reference genomes`,
  fewerReferences: "Show fewer reference genomes",
  sizeUnknown: "Unknown",
  download: "Download…",
  downloadSize: (size: string) => `Download ${size}`,
  downloadFor: (action: string, name: string) => `${action} for ${name}`,
  resume: "Resume…",
  partialActive: "Another reference download is in Jobs. Check there before resuming.",
  installedSize: (size: string) => `${size} of reference genomes installed.`,
  installedUnknownSize: "Installed size is unknown.",
  usedBy: (names: string) => `Used by ${names}`,
  neededBy: (names: string) => `Needed by ${names}`,
  usedFile: (person: string, file: string) => `Used by ${person} · ${file}`,
  neededFile: (person: string, file: string) => `Needed by ${person} · ${file}`,
  matchingCram: "CRAM tools need the matching FASTA.",
  showFiles: "Files",
  noCatalogContext: "Files aligned to this exact reference.",
  referenceNames: {
    T2Tv20: "T2T-CHM13 v2.0",
    "GRCh37-": "GRCh37 primary assembly",
    "GRCh38-": "GRCh38 primary assembly",
    "hs37-": "human_g1k_v37",
  } as Record<string, string>,
  referenceUses: {
    T2Tv20: "Complete reference including Y, used for long-read alignment.",
    hs38: "GRCh38 without alternate contigs; used by some Nebula files.",
    hs38d1: "GRCh38 with decoys; used by some newer Nebula files.",
    hs38DH: "1000 Genomes high-coverage alignments and ancient DNA workflows.",
    hs37d5: "GRCh37 with decoys; used by some Dante files.",
    hs37: "Older 1000 Genomes alignments without decoys.",
    hg38: "UCSC GRCh38, including files from YSEQ.",
    hg37: "GRCh37 with rCRS mitochondria; used by YSEQ.",
    hg19: "UCSC GRCh37 with Yoruba mitochondria; used by early Dante files.",
  } as Record<string, string>,
  annotations: "Extra data for annotation",
  moreAnnotations: "Show more annotation data",
  fewerAnnotations: "Show less annotation data",
  loading: "Checking the local reference library…",
  unavailable: "The reference library couldn’t be read. Check your CLI runtime and library settings, then try again.",
  demo: "Reference inventory is only available in the installed app.",
  refresh: "Refresh",
  name: "Reference",
  build: "Build",
  onDisk: "On disk",
  state: "Status",
  indexes: "Indexes",
  noIndexes: "No indexes found",
  action: "Action",
  configured: "Configured default",
  indexing: "Index build in progress",
  custom: "Local FASTA",
  empty: "No reference genomes are installed in this library.",
  disconnected:
    "The configured reference folders can’t be reached. If they’re on an external drive, reconnect it and refresh. Otherwise choose a different folder.",
  notSetUp: "Reference folders aren’t set up yet.",
  setupHelp: "Create the folders below, then choose a reference to download. Creating folders doesn’t use the network.",
  createFolders: "Create reference folders",
  createdFolders: "Reference folders created. You can now review a download.",
  folderError: "Couldn’t create the reference folders. Check the workspace and refresh before trying again.",
  get chooseFolder() {
    return message("next.references.chooseFolder");
  },
  annotationsDisconnected:
    "The annotation library is unavailable. Local genomes are shown, but the rest of the catalog is unchecked and removal is unavailable. Reconnect the library and restart the app.",
  removalDisabled:
    "Reference removal is off. To allow it, set allow_reference_removal = true under [server] in config.toml, then restart the app.",
  removalEnabled:
    "Removal is on for catalog references. You’ll be asked to confirm. The configured default and references in active use are protected.",
  offline: "Nothing is downloaded by opening this page.",
  upgrade: "Reviewing downloads in Next needs a newer CLI runtime.",
  nonHttp: "This download source isn’t supported in Next.",
  review: (name: string) => `Review download for ${name}`,
  reviewTitle: (name: string) => `Download ${name}?`,
  reviewFailed: "Couldn’t review this download. Check the local library and CLI, then try again.",
  startRefused: "The download didn’t start. Review it again before trying.",
  startDownload: "Allow and download",
  startUncertain: "The app couldn’t confirm that the job started. Check Jobs before trying again.",
  started: "Job requested.",
  jobs: "Open Jobs",
  transferSize: "Transfer size",
  cachedAmount: (size: string) => `${size} (cached estimate for one attempt; retries may use more)`,
  unknownTransferSize: "Unknown. No size request was sent to the source.",
  transferCost:
    "Your connection may charge for data. The local files and indexes can use more disk space than the download.",
  get examples() {
    return message("next.references.datasets");
  },
  get publicExamples() {
    return message("next.references.publicExamples");
  },
  dataType: "File type",
  examplesIntro:
    "Try a tool without adding your own genome. Examples are stored in My Genomes and are separate from your own files.",
  examplesUnavailable: "The local example catalog couldn’t be read.",
  loadingExamples: "Reading the local example catalog…",
  get examplesLink() {
    return message("next.references.browseDatasets");
  },
  backToReferences: "Back to reference data",
  exampleFiles: (count: number) => `${count} ${count === 1 ? "file" : "files"}`,
  manage: "Check reference data",
  toolOffline: "This tool runs offline. If it needs a public reference, review the download separately.",
  verify: (name: string) => `Verify ${name}`,
  index: (name: string) => `Build indexes for ${name}`,
  checkFailed: "Couldn’t start the local check. Refresh the inventory, then try again.",
  classic: "Open Classic",
  annotationNote: "Only annotation tools need these. Lineage, ancestry and DNA-test files don’t.",
  annotationManage: "Use the CLI to manage these additional databases.",
  status: {
    installed: "Installed",
    unindexed: "Needs index",
    incomplete: "Partial download",
    missing: "Not installed",
    unknown: "Not checked",
  },
  labels: {
    clinvar: "ClinVar",
    gnomad: "gnomAD allele frequencies",
    revel: "REVEL",
    phylop: "PhyloP",
    cadd: "CADD",
    gerp: "GERP",
    spliceai: "SpliceAI",
    alphamissense: "AlphaMissense",
    pharmgkb: "PharmGKB",
  } as Record<string, string>,
  buildLabel: { hg19: "GRCh37", hg38: "GRCh38", t2t: "T2T" } as Record<string, string>,
  vep: "VEP cache",
  remove: (name: string) => `Remove ${name}`,
  confirm: (name: string) => `Remove ${name}?`,
  impact:
    "This deletes the reference’s local FASTA and its indexes, or the leftover partial download. Genome files and completed results stay where they are. Files that need this exact reference may not open until you install it again.",
  keep: "Keep it",
  removing: "Removing…",
  removed: (name: string) => `${name} removed.`,
  inUse:
    "The server refused removal. Check that the library has not changed, no jobs are queued or running, and this is not the configured reference. Then refresh.",
  removeFailed: "Couldn’t confirm removal. Refresh the inventory before trying again.",
};
