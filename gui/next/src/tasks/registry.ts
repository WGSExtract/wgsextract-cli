import { isHealthGatedTask } from "../../../app/shared/policy.ts";
import { hirisplexOp, hirisplexTask } from "../guided/hirisplex-s.ts";
import { message } from "../locale.ts";

// The one list of what people can do in the New UI. Each task names the
// catalog tools (or task-only tools below) whose forms it wraps; the Tasks
// page, the person page and every task link read this list.

export type TaskGroupId = "share" | "lineage" | "health" | "check" | "make" | "specialist" | "advanced";
export type FileKind = "BAM" | "CRAM" | "VCF" | "GVCF" | "BCF" | "FASTQ" | "RAW" | "POD5" | "CFASTA";
/** Which page leads a task: a guided page, the Gene page, or the wrapped tool forms. */
export type TaskPageKind = "dna-test" | "convert" | "ancestry" | "yfull" | "cfasta" | typeof hirisplexTask | "tools";

/** A tool form the task wraps; `ops` limits a shared tool to some of its operations. */
export interface TaskPart {
  tool: string;
  ops?: readonly string[];
}

export interface TaskDefinition {
  id: string;
  group: TaskGroupId;
  readonly name: string;
  readonly about: string;
  kinds: readonly FileKind[];
  page: TaskPageKind;
  parts: readonly TaskPart[];
  /** Health and medicine findings: listed after the one-time acknowledgement. */
  health?: boolean;
  /** Compares or combines several people's files. */
  multiPerson?: boolean;
  /** Popularity on the person page's short list; lower is shown first. */
  top?: number;
  /** Classic page names and other words people search for. */
  aliases?: string;
}

/** A form for an operation outside the tool catalog, so no capability is CLI-only. */
export interface TaskOnlyTool {
  slug: string;
  readonly label: string;
  ops: readonly string[];
}

export const taskGroups: readonly TaskGroupId[] = [
  "share",
  "lineage",
  "health",
  "check",
  "make",
  "specialist",
  "advanced",
];

const groupKeys: Record<TaskGroupId, string> = {
  share: "next.tasks.group.share",
  lineage: "next.tasks.group.lineage",
  health: "next.tasks.group.health",
  check: "next.tasks.group.check",
  make: "next.tasks.group.make",
  specialist: "next.tasks.group.specialist",
  advanced: "next.tasks.group.advanced",
};

export const taskGroupName = (group: TaskGroupId) => message(groupKeys[group]);

const alignments: readonly FileKind[] = ["BAM", "CRAM"];
const vcfKinds = ["VCF", "GVCF"] as const;
const variants: readonly FileKind[] = [...vcfKinds, "BCF"];
const genomes: readonly FileKind[] = [...alignments, ...variants];

export const taskOnlyTools: readonly TaskOnlyTool[] = [
  {
    slug: hirisplexTask,
    get label() {
      return message("next.tasks.hirisplex.name");
    },
    ops: [hirisplexOp],
  },
  {
    slug: "lookup",
    get label() {
      return message("next.jobs.task.lookup");
    },
    ops: ["lookup/variant"],
  },
  {
    slug: "fastq-archive",
    get label() {
      return message("next.jobs.task.readsArchive");
    },
    ops: ["reads/archive", "reads/restore"],
  },
  {
    slug: "y-private",
    get label() {
      return message("next.jobs.task.lineageYPrivate");
    },
    ops: ["lineage/y-private"],
  },
  {
    slug: "roh",
    get label() {
      return message("next.jobs.task.ancestryRoh");
    },
    ops: ["ancestry/roh"],
  },
  {
    slug: "shared-dna",
    get label() {
      return message("next.jobs.task.qcSegments");
    },
    ops: ["qc/segments"],
  },
  {
    slug: "report-diff",
    get label() {
      return message("next.jobs.task.reportDelta");
    },
    ops: ["report/diff"],
  },
  {
    slug: "vcf-compare",
    get label() {
      return message("next.jobs.task.vcfCompare");
    },
    ops: ["vcf/compare"],
  },
  {
    slug: "vcf-prepare",
    get label() {
      return message("next.jobs.task.vcfPrepare");
    },
    ops: ["vcf/repair"],
  },
  {
    slug: "gtex",
    get label() {
      return message("next.jobs.task.vcfGtex");
    },
    ops: ["annotate/gtex"],
  },
  {
    slug: "regulatory",
    get label() {
      return message("next.jobs.task.vcfRegulatory");
    },
    ops: ["annotate/regulatory"],
  },
  {
    slug: "paralogs",
    get label() {
      return message("next.jobs.task.healthParalogs");
    },
    ops: ["health/paralogs"],
  },
  {
    slug: "target-cnv",
    get label() {
      return message("next.jobs.task.healthTargetCnv");
    },
    ops: ["health/target-cnv"],
  },
  {
    slug: "panel-check",
    get label() {
      return message("next.jobs.task.healthPanelCheck");
    },
    ops: ["health/panel/check"],
  },
  {
    slug: "methylation-regions",
    get label() {
      return message("next.jobs.task.methylationRegions");
    },
    ops: ["methylation/regions"],
  },
];

function task(
  definition: Omit<TaskDefinition, "name" | "about" | "health">,
  nameKey: string,
  aboutKey: string
): TaskDefinition {
  const health = isHealthGatedTask(definition.id);
  return {
    ...definition,
    ...(health ? { health: true } : {}),
    get name() {
      return message(nameKey);
    },
    get about() {
      return message(aboutKey);
    },
  };
}

export const tasks: readonly TaskDefinition[] = [
  task(
    {
      id: "microarray",
      group: "share",
      kinds: [...genomes, "CFASTA"],
      page: "dna-test",
      parts: [{ tool: "microarray" }],
      top: 1,
      aliases:
        "Microarray RAW Generate Microarray files dna test raw data 23andme ancestrydna ftdna gedmatch myheritage living dna",
    },
    "next.tasks.microarray.name",
    "next.tasks.microarray.about"
  ),
  task(
    {
      id: hirisplexTask,
      group: "share",
      kinds: [...genomes, "CFASTA", "RAW"],
      page: hirisplexTask,
      parts: [{ tool: hirisplexTask }],
      aliases: "iris pigmentation phenotype traits Erasmus",
    },
    "next.tasks.hirisplex.name",
    "next.tasks.hirisplex.about"
  ),
  task(
    {
      id: "yfull",
      group: "share",
      kinds: alignments,
      page: "yfull",
      parts: [{ tool: "yfull" }],
      top: 3,
      aliases: "yFull y-mt t2t chm13 upload",
    },
    "next.tasks.yfull.name",
    "next.tasks.yfull.about"
  ),
  task(
    {
      id: "ftdna-repair",
      group: "share",
      kinds: genomes,
      page: "tools",
      parts: [{ tool: "repair-ftdna" }],
      aliases: "Repair FTDNA BAM CRAM VCF big y",
    },
    "next.tasks.ftdnaRepair.name",
    "next.tasks.ftdnaRepair.about"
  ),
  task(
    {
      id: "raw-data",
      group: "share",
      kinds: ["RAW"],
      page: "tools",
      parts: [{ tool: "chip-info" }, { tool: "compare-raw" }, { tool: "liftover-raw" }, { tool: "merge-raw" }],
      aliases: "RAW Analyze Extract & Transform microarray chip liftover merge",
    },
    "next.tasks.rawData.name",
    "next.tasks.rawData.about"
  ),
  task(
    {
      id: "haplogroups",
      group: "lineage",
      kinds: [...genomes, "RAW", "CFASTA"],
      page: "ancestry",
      parts: [{ tool: "y-haplogroup" }, { tool: "mt-haplogroup" }, { tool: "y-str" }, { tool: "ancestry-proportions" }],
      top: 2,
      aliases: "Origins Ancestral Roots Haplogroup Analysis admixture yleaf haplogrep paternal maternal lineage",
    },
    "next.tasks.haplogroups.name",
    "next.tasks.haplogroups.about"
  ),
  task(
    {
      id: "relatives",
      group: "lineage",
      kinds: [...genomes, "CFASTA"],
      page: "tools",
      parts: [{ tool: "relatedness" }],
      multiPerson: true,
      top: 11,
      aliases: "relatedness family kinship somalier",
    },
    "next.tasks.relatives.name",
    "next.tasks.relatives.about"
  ),
  task(
    {
      id: "shared-dna",
      group: "lineage",
      kinds: ["VCF", "RAW"],
      page: "tools",
      parts: [{ tool: "shared-dna" }],
      multiPerson: true,
      aliases: "chromato segments cM centimorgan chromosome browser relative match ibd",
    },
    "next.tasks.sharedDna.name",
    "next.tasks.sharedDna.about"
  ),
  task(
    {
      id: "personal-report",
      group: "health",
      kinds: [...genomes, "CFASTA"],
      page: "tools",
      parts: [{ tool: "report" }],
      aliases: "Workflows Personal Report findings",
    },
    "next.tasks.personalReport.name",
    "next.tasks.personalReport.about"
  ),
  task(
    {
      id: "report-changes",
      group: "health",
      kinds: [...alignments, ...vcfKinds],
      page: "tools",
      parts: [{ tool: "report-diff" }],
      aliases: "report diff delta compare reports",
    },
    "next.tasks.reportChanges.name",
    "next.tasks.reportChanges.about"
  ),
  task(
    {
      id: "medicines",
      group: "health",
      kinds: [...genomes, "CFASTA"],
      page: "tools",
      parts: [{ tool: "pharmacogenomics" }, { tool: "pharmgkb" }],
      top: 10,
      aliases: "Pharmacogenomics pharmcat pharmgkb drugs",
    },
    "next.tasks.medicines.name",
    "next.tasks.medicines.about"
  ),
  task(
    {
      id: "pgs",
      group: "health",
      kinds: [...variants, "CFASTA"],
      page: "tools",
      parts: [{ tool: "pgs" }],
      aliases: "polygenic risk score prs",
    },
    "next.tasks.pgs.name",
    "next.tasks.pgs.about"
  ),
  task(
    {
      id: "check",
      group: "check",
      kinds: [...genomes, "FASTQ", "CFASTA"],
      page: "tools",
      parts: [
        { tool: "file-info" },
        { tool: "coverage-sample" },
        { tool: "coverage" },
        { tool: "read-quality" },
        { tool: "multiqc" },
        { tool: "contamination" },
        { tool: "vcf-quality" },
        { tool: "callability" },
        { tool: "vcf-compare" },
        { tool: "sort-index", ops: ["reads/sort", "reads/index", "vcf/sort", "vcf/index"] },
        { tool: "vcf-prepare" },
      ],
      top: 6,
      aliases: "Analyze & Report BAM Management VCF Management coverage depth quality fastqc sort index",
    },
    "next.tasks.check.name",
    "next.tasks.check.about"
  ),
  task(
    {
      id: "gene",
      group: "check",
      kinds: [...genomes, "CFASTA"],
      page: "tools",
      parts: [{ tool: "gene" }, { tool: "lookup" }],
      aliases: "Gene page lookup rsid locus",
    },
    "next.tasks.gene.name",
    "next.tasks.gene.about"
  ),
  task(
    {
      id: "save-space",
      group: "check",
      kinds: ["BAM", "FASTQ"],
      page: "tools",
      parts: [{ tool: "convert-format", ops: ["reads/convert"] }, { tool: "fastq-archive" }],
      aliases: "compress cram archive smaller",
    },
    "next.tasks.saveSpace.name",
    "next.tasks.saveSpace.about"
  ),
  task(
    {
      id: "signatures",
      group: "check",
      kinds: [...genomes, "FASTQ", "RAW", "CFASTA"],
      page: "tools",
      parts: [{ tool: "sign-verify" }],
      aliases: "File Signatures checksum sha256",
    },
    "next.tasks.signatures.name",
    "next.tasks.signatures.about"
  ),
  task(
    {
      id: "variants",
      group: "make",
      kinds: alignments,
      page: "tools",
      parts: [
        { tool: "call-variants" },
        { tool: "deepvariant" },
        { tool: "gatk" },
        { tool: "freebayes" },
        { tool: "clair3" },
        { tool: "structural-variants" },
        { tool: "cnv" },
      ],
      top: 5,
      aliases: "Variant Calling call variants snp indel",
    },
    "next.tasks.variants.name",
    "next.tasks.variants.about"
  ),
  task(
    {
      id: "annotate",
      group: "make",
      kinds: variants,
      page: "tools",
      parts: [
        { tool: "clinvar" },
        { tool: "vep" },
        { tool: "scores" },
        { tool: "variant-table" },
        { tool: "filter-vcf" },
        { tool: "research-acmg" },
        { tool: "sv-frequency" },
        { tool: "gtex" },
        { tool: "regulatory" },
      ],
      top: 9,
      aliases: "VCF Annotation & Filtering clinvar vep frequencies",
    },
    "next.tasks.annotate.name",
    "next.tasks.annotate.about"
  ),
  task(
    {
      id: "convert",
      group: "make",
      kinds: [...alignments, "FASTQ"],
      page: "convert",
      parts: [{ tool: "convert-format" }],
      top: 4,
      aliases: "BAM Management Unalign Extract & Transform cram fastq ubam",
    },
    "next.tasks.convert.name",
    "next.tasks.convert.about"
  ),
  task(
    {
      id: "align",
      group: "make",
      kinds: [...alignments, "FASTQ"],
      page: "tools",
      parts: [{ tool: "realign" }, { tool: "align" }],
      top: 7,
      aliases: "Align FASTQ Realign reference build",
    },
    "next.tasks.align.name",
    "next.tasks.align.about"
  ),
  task(
    {
      id: "cfasta",
      group: "make",
      kinds: [...genomes, "CFASTA"],
      page: "cfasta",
      parts: [{ tool: "consensus-fasta" }, { tool: "consensus" }, { tool: "cfasta-compare" }, { tool: "cfasta-phase" }],
      top: 8,
      aliases: "Generate cFASTA cfa diploid consensus fasta compare phase",
    },
    "next.tasks.cfasta.name",
    "next.tasks.cfasta.about"
  ),
  task(
    {
      id: "extract",
      group: "make",
      kinds: [...alignments, ...vcfKinds],
      page: "tools",
      parts: [
        { tool: "region" },
        { tool: "y-chromosome" },
        { tool: "mtdna" },
        { tool: "chromosome-set" },
        { tool: "unmapped" },
        { tool: "read-subset" },
      ],
      aliases: "Extract & Transform Custom Extract Subset Y MT unmapped",
    },
    "next.tasks.extract.name",
    "next.tasks.extract.about"
  ),
  task(
    {
      id: "combine-split",
      group: "make",
      kinds: [...genomes, "FASTQ"],
      page: "tools",
      parts: [
        { tool: "merge-reads" },
        { tool: "merge-fastq" },
        { tool: "split-fastq" },
        { tool: "merge-vcf" },
        { tool: "gvcf-to-vcf" },
      ],
      aliases: "FASTQ Management VCF Management Merge BAM/CRAMs merge split",
    },
    "next.tasks.combineSplit.name",
    "next.tasks.combineSplit.about"
  ),
  task(
    {
      id: "long-reads",
      group: "specialist",
      kinds: ["POD5", "BAM"],
      page: "tools",
      parts: [{ tool: "basecall" }, { tool: "methylation" }, { tool: "methylation-regions" }, { tool: "panel-bed" }],
      aliases: "Basecall with Dorado Methylation Pileup Gene Region BED nanopore",
    },
    "next.tasks.longReads.name",
    "next.tasks.longReads.about"
  ),
  task(
    {
      id: "gene-typing",
      group: "specialist",
      kinds: alignments,
      page: "tools",
      parts: [{ tool: "typing" }, { tool: "paralogs" }, { tool: "target-cnv" }],
      aliases: "Genotyping hla cyp2d6 smn repeat",
    },
    "next.tasks.geneTyping.name",
    "next.tasks.geneTyping.about"
  ),
  task(
    {
      id: "trio",
      group: "specialist",
      kinds: genomes,
      page: "tools",
      parts: [{ tool: "trio" }],
      multiPerson: true,
      aliases: "Trio Analysis de novo parents",
    },
    "next.tasks.trio.name",
    "next.tasks.trio.about"
  ),
  task(
    {
      id: "impute",
      group: "specialist",
      kinds: [...genomes],
      page: "tools",
      parts: [{ tool: "phase" }, { tool: "impute" }],
      aliases: "Phase VCF imputation Glimpse Impute",
    },
    "next.tasks.impute.name",
    "next.tasks.impute.about"
  ),
  task(
    {
      id: "pet",
      group: "specialist",
      kinds: ["FASTQ"],
      page: "tools",
      parts: [{ tool: "pet-align" }],
      aliases: "Pet FastQ Align Pet FASTQ dog cat",
    },
    "next.tasks.pet.name",
    "next.tasks.pet.about"
  ),
  task(
    {
      id: "several-people",
      group: "specialist",
      kinds: [...alignments, ...vcfKinds, "FASTQ"],
      page: "tools",
      parts: [{ tool: "comprehensive" }, { tool: "batch-file" }],
      multiPerson: true,
      aliases: "Workflow Workflows Full Analysis Batch",
    },
    "next.tasks.severalPeople.name",
    "next.tasks.severalPeople.about"
  ),
  task(
    {
      id: "indexes",
      group: "advanced",
      kinds: genomes,
      page: "tools",
      parts: [{ tool: "sort-index", ops: ["reads/unsort", "reads/unindex", "vcf/compress"] }, { tool: "unindex-vcf" }],
      aliases: "unsort unindex bgzf compress BAM Management VCF Management",
    },
    "next.tasks.sortIndex.name",
    "next.tasks.sortIndex.about"
  ),
  task(
    {
      id: "reference-files",
      group: "advanced",
      kinds: [],
      page: "tools",
      parts: [{ tool: "sort-index", ops: ["ref/index", "ref/list", "ref/remove"] }, { tool: "reference-n-counts" }],
      aliases: "Reference Genomes fasta index count ns",
    },
    "next.tasks.referenceFiles.name",
    "next.tasks.referenceFiles.about"
  ),
  task(
    {
      id: "copy-annotations",
      group: "advanced",
      kinds: variants,
      page: "tools",
      parts: [{ tool: "annotate-vcf" }],
      aliases: "bcftools annotate columns",
    },
    "next.tasks.copyAnnotations.name",
    "next.tasks.copyAnnotations.about"
  ),
  task(
    {
      id: "annotation-chain",
      group: "advanced",
      kinds: variants,
      page: "tools",
      parts: [{ tool: "annotation-chain" }],
      aliases: "chain annotate several sources",
    },
    "next.tasks.annotationChain.name",
    "next.tasks.annotationChain.about"
  ),
  task(
    {
      id: "panel-audit",
      group: "advanced",
      kinds: variants,
      page: "tools",
      parts: [{ tool: "panel-audit" }, { tool: "panel-check" }],
      aliases: "research panel audit",
    },
    "next.tasks.panelAudit.name",
    "next.tasks.panelAudit.about"
  ),
  task(
    {
      id: "private-y",
      group: "advanced",
      kinds: [...genomes, "CFASTA"],
      page: "tools",
      parts: [{ tool: "y-private" }],
      aliases: "private y variants novel snps",
    },
    "next.tasks.privateY.name",
    "next.tasks.privateY.about"
  ),
  task(
    {
      id: "roh",
      group: "advanced",
      kinds: [...variants, "CFASTA"],
      page: "tools",
      parts: [{ tool: "roh" }],
      aliases: "runs of homozygosity roh",
    },
    "next.tasks.roh.name",
    "next.tasks.roh.about"
  ),
  task(
    {
      id: "sample-facts",
      group: "advanced",
      kinds: [...genomes, "RAW", "CFASTA"],
      page: "tools",
      parts: [{ tool: "sample-facts" }],
      aliases: "Workflows Sample Overrides sex platform",
    },
    "next.tasks.sampleFacts.name",
    "next.tasks.sampleFacts.about"
  ),
];

export const taskById = (id: string | undefined) => (id ? tasks.find((entry) => entry.id === id) : undefined);

export const tasksInGroup = (group: TaskGroupId, list: readonly TaskDefinition[] = tasks) =>
  list.filter((entry) => entry.group === group);

const partHas = (part: TaskPart, op: string | undefined) => !op || !part.ops || part.ops.includes(op);

/** The task that wraps a tool form; a whole-tool part wins over a part limited to some operations. */
export function taskForTool(slug: string, op?: string | null): { task: TaskDefinition; part: TaskPart } | undefined {
  let limited: { task: TaskDefinition; part: TaskPart } | undefined;
  for (const entry of tasks) {
    for (const part of entry.parts) {
      if (part.tool !== slug || !partHas(part, op ?? undefined)) continue;
      if (!part.ops) return { task: entry, part };
      limited ??= { task: entry, part };
    }
  }
  return limited;
}

/** Whether a task reads any of these file kinds (tags as the Library reports them). */
export const taskFits = (entry: TaskDefinition, tags: Iterable<string>) => {
  const kinds = new Set<string>(entry.kinds);
  for (const tag of tags) if (kinds.has(tag.toUpperCase())) return true;
  return false;
};
