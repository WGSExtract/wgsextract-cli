import type { GenomeFile, Library } from "../library.ts";
import { localPath } from "../guided/operations.ts";
import { catalog } from "./catalog.ts";
import { newJobId, type Diagnostic } from "./api.ts";
import { groupedFields, pathField, type InputSchema } from "./schema.ts";

const alignment = ["BAM", "CRAM"];
const variants = ["VCF", "GVCF", "BCF"];
const kit = ["RAW", "KIT"];
const reads = ["FASTQ"];
const alignmentOrVariants = [...alignment, ...variants];
const alignmentInputs = new Set([
  "align", "realign", "info", "info/calculate-coverage", "info/coverage-sample", "info/gene",
  "vcf/call", "vcf/clair3", "vcf/cnv", "vcf/deepvariant", "vcf/freebayes", "vcf/gatk", "vcf/impute", "vcf/phase", "vcf/sv",
  "extract/bam-subset", "extract/custom", "extract/mito-fasta", "extract/mito-vcf", "extract/mt-bam",
  "extract/region", "extract/unmapped", "extract/y-mt-extract", "extract/ydna-bam", "extract/ydna-vcf",
  "bam/identify", "bam/index", "bam/merge", "bam/sort", "bam/to-bam", "bam/to-cram", "bam/to-ubam", "bam/unalign",
  "bam/unindex", "bam/unsort", "analyze/comprehensive", "lineage/y-str", "methylation/pileup",
  "qc/contamination", "repair/ftdna-bam", "typing/cyp2d6", "typing/hla", "typing/smn", "typing/str",
]);
const variantInputs = new Set([
  "vcf/acmg", "vcf/alphamissense", "vcf/annotate", "vcf/cadd", "vcf/callability", "vcf/chain-annotate",
  "vcf/clinvar", "vcf/filter", "vcf/gerp", "vcf/gnomad", "vcf/index", "vcf/info", "vcf/merge", "vcf/pharmcat",
  "vcf/pharmgkb", "vcf/phylop", "vcf/revel", "vcf/spliceai", "vcf/sv-freq", "vcf/table", "vcf/to-fasta",
  "vcf/trio", "qc/vcf", "repair/ftdna-vcf", "score/pgs",
]);
const mixedInputs = new Set([
  "lineage/mt-haplogroup", "lineage/y-haplogroup", "lineage/y-private", "microarray", "qc/relate",
  "raw/to-fasta", "report", "vep/run",
]);

export function sourceFormats(op: string, field: string): readonly string[] {
  if (op === "vcf/bgzf" && (field === "input" || field === "vcf_input")) return ["VCF", "GVCF"];
  if (["vcf_input", "vcf_inputs", "extra_vcf", "ann_vcf", "sites"].includes(field)) return variants;
  if (field === "gvcf") return ["GVCF"];
  if (field === "alignment") return alignment;
  if (op === "vcf/trio" && ["proband", "mother", "father"].includes(field)) return alignmentOrVariants;
  if (op === "align" && field === "r1") return [...reads, ...alignment];
  if (["r1", "r2"].includes(field)) return reads;
  if (op === "sign/create" && field === "paths") return [...alignmentOrVariants, ...kit, ...reads];
  if (field !== "input" && field !== "inputs") return [];
  if (alignmentInputs.has(op)) return alignment;
  if (variantInputs.has(op)) return variants;
  if (mixedInputs.has(op)) return alignmentOrVariants;
  if (["sample/set", "sample/show", "sample/unset"].includes(op)) return [...alignmentOrVariants, ...kit];
  if (op === "qc/ancestry") return [...alignmentOrVariants, ...kit];
  if (op === "qc/fastqc") return ["FASTQ", "BAM", "SAM"];
  if (op === "info/chip") return kit;
  if (op === "fastq/info") return reads;
  return [];
}

export function primaryInputs(op: string, schema: InputSchema) {
  const fields = groupedFields(schema).flatMap(({ fields }) => fields)
    .filter((field) => pathField(field) && sourceFormats(op, field.name).length);
  const names = op === "align" ? ["r1"]
    : op === "realign" || op === "vcf/phase" ? ["input"]
    : ["vcf_input", "input", "inputs", "vcf_inputs", "r1", "proband", "paths"];
  return names.flatMap((name) => fields.filter((field) => field.name === name));
}

export function compatibleFile(file: GenomeFile, op: string, field: string) {
  const path = sourcePath(file);
  return !!path && localPath(path) && file.status !== "being_made" && sourceFormats(op, field).includes(file.tag.toUpperCase());
}

export const sourcePath = (file: GenomeFile) => file.location ?? file.path;

export function libraryChoices(library: Library | undefined, person: string | null) {
  if (!library) return [];
  const people = person ? library.people.filter(({ id }) => id === person) : library.people;
  return [
    ...people.flatMap(({ id, name, files }) => files.map((file) => ({ file, person: id, name }))),
    ...(!person ? library.unassigned.map((file) => ({ file, person: "", name: "Not assigned" })) : []),
  ];
}

const repairFields = new Map([
  ["bam/index", "input"], ["bam/sort", "input"], ["vcf/index", "vcf_input"], ["vcf/bgzf", "vcf_input"],
]);
let recentRepair: { op: string; field: string; path: string; id: string } | undefined;

export function repairTarget(diagnostic: Diagnostic, from: string) {
  const op = diagnostic.repair_op;
  if (op === "ref/library-list") return { href: "#references", label: "Find reference data" };
  if (!op || op === from || !repairFields.has(op)) return;
  const tool = catalog.find(({ ops }) => ops.includes(op));
  if (!tool) return;
  const field = repairFields.get(op) ?? "";
  const marker = diagnostic.path ? newJobId() : "";
  const query = new URLSearchParams({ op });
  if (marker) query.set("repair", marker);
  const file = diagnostic.path;
  return {
    href: `#tools/${tool.slug}?${query}`,
    label: op === "bam/sort" ? "Open sort repair" : op === "vcf/bgzf" ? "Open BGZF repair" : "Open index repair",
    remember: file ? () => { recentRepair = { op, id: marker, field, path: file }; } : undefined,
  };
}

export function repairDraft(op: string, marker: string | null, schema: InputSchema) {
  const repair = recentRepair;
  if (!repair || repair.id !== marker || repair.op !== op) return;
  const fields = groupedFields(schema).flatMap(({ fields }) => fields).filter(pathField);
  const field = fields.find(({ name }) => name === repair.field) ?? fields.find(({ name }) => name === "input");
  if (field) return { name: field.name, value: repair.path };
}
