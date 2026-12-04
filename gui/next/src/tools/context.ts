import type { GenomeFile, Library } from "../library.ts";
import { localPath } from "../guided/operations.ts";
import { catalog } from "./catalog.ts";
import { newJobId, type Diagnostic } from "./api.ts";
import { groupedFields, pathField, type InputSchema } from "./schema.ts";

const alignment = ["BAM", "CRAM"];
const variants = ["VCF", "GVCF", "BCF"];
const kit = ["RAW", "KIT"];
const reads = ["FASTQ"];
const inputOperations: Readonly<Record<string, readonly string[]>> = {
  info: alignment, realign: alignment, "bam/identify": alignment,
  "info/chip": kit, "fastq/info": reads, "vcf/info": variants,
  report: [...alignment, ...variants],
  microarray: [...alignment, ...variants],
  "qc/ancestry": [...alignment, ...variants, ...kit],
  "qc/fastp": reads, "qc/fastqc": reads,
  "qc/vcf": variants,
  "lineage/mt-haplogroup": [...alignment, ...variants],
  "lineage/y-haplogroup": [...alignment, ...variants],
  "lineage/y-str": alignment,
  "extract/bam-subset": alignment, "extract/unmapped": alignment,
  "extract/ydna-bam": alignment, "extract/mt-bam": alignment,
  "extract/ydna-vcf": variants, "extract/mito-vcf": variants,
  "repair/ftdna-bam": alignment, "repair/ftdna-vcf": variants,
  "info/calculate-coverage": alignment, "info/coverage-sample": alignment,
};

export function sourceFormats(op: string, field: string): readonly string[] {
  if (["vcf_input", "vcf_inputs", "proband", "mother", "father"].includes(field)) return variants;
  if (["r1", "r2"].includes(field)) return reads;
  if (field !== "input" && field !== "inputs") return [];
  return inputOperations[op] ?? (op.startsWith("bam/") ? alignment : []);
}

export function primaryInput(op: string, schema: InputSchema) {
  const fields = groupedFields(schema).flatMap(({ fields }) => fields).filter(pathField);
  for (const name of ["r1", "vcf_input", "input", "inputs", "vcf_inputs"]) {
    const field = fields.find((item) => item.name === name && sourceFormats(op, name).length);
    if (field) return field;
  }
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
