import type { GenomeFile, Library, Person } from "../library.ts";
import { message } from "../locale.ts";
import { hirisplexOp } from "../guided/hirisplex-s.ts";
import { localPath } from "../guided/operations.ts";
import { catalog } from "./catalog.ts";
import { describe, newJobId, type Diagnostic } from "./api.ts";
import { toolTaskHref, type TaskLinkOptions } from "../tasks/routes.ts";
import { groupedFields, pathField, type Draft, type InputSchema } from "./schema.ts";

const alignment = ["BAM", "CRAM"];
const variants = ["VCF", "GVCF", "BCF"];
const kit = ["RAW", "KIT"];
const cfasta = ["CFASTA", "CFA"];
const hfasta = ["HFASTA", "HFNA"];
const reads = ["FASTQ"];
const alignmentOrVariants = [...alignment, ...variants];
const alignmentInputs = new Set([
  "reads/align",
  "reads/realign",
  "qc/coverage",
  "lookup/gene",
  "call/all",
  "call/cnv",
  "call/small",
  "call/impute",
  "call/phase",
  "call/sv",
  "reads/subset",
  "consensus/mt",
  "call/mt",
  "reads/region",
  "reads/extract",
  "call/y",
  "inspect/build",
  "reads/convert",
  "reads/index",
  "reads/merge",
  "reads/sort",
  "reads/unindex",
  "reads/unsort",
  "workflow/run",
  "lineage/y-str",
  "methylation/pileup",
  "qc/contamination",
  "reads/repair",
  "health/cyp2d6",
  "health/hla",
  "health/paralogs",
  "health/smn",
  "health/repeats",
  "health/target-cnv",
]);
const variantInputs = new Set([
  "ancestry/roh",
  "health/acmg",
  "annotate/alphamissense",
  "annotate/custom",
  "annotate/cadd",
  "health/callability",
  "annotate/chain",
  "annotate/clinvar",
  "vcf/filter",
  "annotate/gerp",
  "annotate/gnomad",
  "annotate/gtex",
  "vcf/index",
  "vcf/merge",
  "health/pgx",
  "annotate/pharmgkb",
  "annotate/phylop",
  "annotate/regulatory",
  "annotate/revel",
  "vcf/sort",
  "annotate/spliceai",
  "annotate/gnomad-sv",
  "vcf/export",
  "consensus/apply",
  "vcf/trio",
  "vcf/unindex",
  "lookup/variant",
  "qc/vcf",
  "vcf/repair",
  "health/pgs",
]);
const mixedInputs = new Set([
  "lineage/mt",
  "lineage/y",
  "lineage/y-private",
  "microarray/make",
  "ancestry/relate",
  "consensus/cfasta",
  "report/make",
  "annotate/vep",
]);

export function sourceFormats(op: string, field: string, slug?: string): readonly string[] {
  if (op === "qc/segments" && ["input", "input2"].includes(field)) return ["VCF", ...kit];
  if (field === "input" || field === "vcf_input") {
    if (op === "vcf/compress") return ["VCF", "GVCF"];
    if (op === "vcf/convert") return ["GVCF"];
  }
  if (op === "microarray/compare" && field === "input2") return kit;
  if (op === "consensus/compare" && field === "input2") return [...cfasta, ...kit];
  if (op === "consensus/phase" && ["mother", "father"].includes(field)) return cfasta;
  if (["health/callability", "health/pgx"].includes(op) && ["input", "vcf_input"].includes(field))
    return [...variants, ...cfasta];
  if (["vcf_input", "vcf_inputs", "extra_vcf", "ann_vcf", "sites"].includes(field)) return variants;
  if (field === "gvcf") return ["GVCF"];
  if (field === "alignment") return alignment;
  if (op === "vcf/trio" && ["proband", "mother", "father"].includes(field)) return alignmentOrVariants;
  if (op === "reads/align" && field === "r1") return slug === "pet-align" ? reads : [...reads, ...alignment];
  if (["r1", "r2"].includes(field)) return reads;
  if (op === "sign/create" && field === "paths")
    return [...alignmentOrVariants, ...kit, ...cfasta, ...hfasta, ...reads];
  if (field !== "input" && field !== "inputs") return [];
  if (op === "consensus/hfasta") return [...alignmentOrVariants, ...cfasta];
  if (op === "lineage/mt") return [...alignment, "VCF", "GVCF", ...cfasta];
  if (op === "lineage/y") return [...alignmentOrVariants, ...kit, ...cfasta];
  if (op === "lineage/y-private" || op === "ancestry/relate" || op === "report/make")
    return [...alignmentOrVariants, ...cfasta];
  if (["consensus/mt", "call/mt", "reads/region", "reads/extract"].includes(op)) return [...alignment, ...cfasta];
  if (["ancestry/roh", "health/callability", "health/pgs", "health/pgx", "lookup/variant"].includes(op))
    return [...variants, ...cfasta];
  if (op === "microarray/make") return [...alignmentOrVariants, ...cfasta];
  if (op === "methylation/regions") return [...alignment, "BEDMETHYL"];
  if (op === "inspect") return [...alignmentOrVariants, ...reads, ...cfasta, ...hfasta];
  if (op === "reads/merge") return field === "input" ? reads : alignment;
  if (alignmentInputs.has(op)) return alignment;
  if (variantInputs.has(op)) return variants;
  if (mixedInputs.has(op)) return alignmentOrVariants;
  if (["consensus/to-gvcf", "consensus/phase"].includes(op)) return cfasta;
  if (op === "consensus/compare") return [...cfasta, ...kit];
  if (["library/facts/set", "library/facts/show", "library/facts/unset", "library/facts/detect-sex"].includes(op))
    return [...alignmentOrVariants, ...kit, ...cfasta];
  if (op === "ancestry/admixture" || op === hirisplexOp) return [...alignmentOrVariants, ...kit, ...cfasta];
  if (op === "qc/fastqc") return ["FASTQ", "BAM", "SAM"];
  if (["microarray/identify", "microarray/compare", "microarray/liftover", "microarray/merge"].includes(op)) return kit;
  if (op === "reads/split") return reads;
  return [];
}

export function primaryInputs(op: string, schema: InputSchema, slug?: string) {
  const fields = groupedFields(schema)
    .flatMap(({ fields }) => fields)
    .filter((field) => pathField(field) && sourceFormats(op, field.name, slug).length);
  const names =
    op === "reads/align"
      ? ["r1"]
      : op === "reads/merge"
        ? slug === "merge-fastq"
          ? ["input"]
          : ["inputs"]
        : op === "reads/realign" || op === "call/phase"
          ? ["input"]
          : ["vcf_input", "input", "inputs", "vcf_inputs", "r1", "proband", "paths"];
  return names.flatMap((name) => fields.filter((field) => field.name === name));
}

export function compatibleFile(file: GenomeFile, op: string, field: string, slug?: string) {
  const path = sourcePath(file);
  return (
    !!path &&
    localPath(path) &&
    file.status !== "being_made" &&
    sourceFormats(op, field, slug).includes(file.tag.toUpperCase())
  );
}

/** Match the first operation with a declared primary input compatible with any candidate file. */
export async function opForFiles(
  ops: readonly string[],
  files: readonly GenomeFile[],
  signal: AbortSignal,
  slug?: string
) {
  const descriptions = await Promise.allSettled(ops.map((op) => describe(op, signal)));
  if (signal.aborted) return;
  return ops.find((op, index) => {
    const result = descriptions[index];
    const params = result?.status === "fulfilled" && result.value.op === op && result.value.params;
    return (
      params &&
      primaryInputs(op, params, slug).some(({ name }) => files.some((file) => compatibleFile(file, op, name, slug)))
    );
  });
}

export const sourcePath = (file: GenomeFile) => file.location ?? file.path;

/** Inference depends on the linked source and its compatibility, not Library object identity. */
export function fileInferenceKey(file: GenomeFile) {
  return JSON.stringify([
    file.id,
    sourcePath(file),
    file.tag.toUpperCase(),
    file.build,
    file.readiness?.coordinate_sorted,
    file.readiness?.index,
    file.status === "being_made",
  ]);
}

export function libraryChoices(library: Library | undefined, person: string | null) {
  if (!library) return [];
  const people = person ? library.people.filter(({ id }) => id === person) : library.people;
  return [
    ...people.flatMap(({ id, name, files }) => files.map((file) => ({ file, person: id, name }))),
    ...(!person
      ? library.unassigned.map((file) => ({ file, person: "", name: message("next.shell.unassigned") }))
      : []),
  ];
}

export function offlineRefHref(op: string) {
  return ["reads/align", "reads/realign", "ref/index", "ref/check"].includes(op)
    ? "/next/references/genomes"
    : "/next/references/data";
}

const repairFields = new Map([
  ["reads/index", "input"],
  ["reads/sort", "input"],
  ["vcf/index", "vcf_input"],
  ["vcf/compress", "vcf_input"],
  ["vcf/sort", "vcf_input"],
  ["ref/index", "ref"],
]);
let recentRepair: { op: string; params: Record<string, Draft>; id: string } | undefined;

export type RepairContext = Pick<TaskLinkOptions, "person" | "file">;

/** Resolve only the affected file named by the diagnostic, never another person's default source. */
export function libraryRepairContext(
  diagnostic: Pick<Diagnostic, "repair" | "path"> | undefined,
  people: readonly Person[],
  unassigned: readonly GenomeFile[] = []
): RepairContext | undefined {
  const path = diagnostic?.repair?.path ?? diagnostic?.path;
  if (!path) return;
  const matches = [
    ...people.flatMap((person) =>
      person.files.filter((file) => sourcePath(file) === path).map((file) => ({ person, file }))
    ),
    ...unassigned.filter((file) => sourcePath(file) === path).map((file) => ({ file })),
  ];
  return matches.length === 1 ? matches[0] : undefined;
}

export function repairTarget(
  diagnostic: Pick<Diagnostic, "repair" | "repair_op" | "path">,
  from: string,
  context?: RepairContext
) {
  const { repair } = diagnostic;
  const op = repair?.op ?? diagnostic.repair_op;
  if (op === "ref/list") return { href: "/next/references/genomes", label: message("next.settings.reviewReferences") };
  if (op === "ref/get" && typeof repair?.params.genome === "string") {
    return {
      href: `/next/references/genomes?genome=${encodeURIComponent(repair.params.genome)}`,
      label: message("next.jobs.failure.referenceDownload"),
    };
  }
  if (!op || op === from || repair?.requires_consent) return;
  const field = repairFields.get(op);
  if (!field) return;
  const tool = catalog.find(({ ops }) => ops.includes(op));
  if (!tool) return;
  const params = repair?.params ?? (diagnostic.path ? { [field]: diagnostic.path } : undefined);
  const marker = params ? newJobId() : "";
  return {
    href: toolTaskHref(tool.slug, {
      ...(op === "ref/index" ? undefined : context),
      op,
      repair: marker || undefined,
    }),
    label: message(
      op === "reads/sort"
        ? "next.jobs.failure.sortRepair"
        : op === "vcf/sort"
          ? "next.jobs.failure.sortVcfRepair"
          : op === "vcf/compress"
            ? "next.jobs.failure.compressRepair"
            : op === "ref/index"
              ? "next.jobs.failure.referenceIndex"
              : "next.jobs.failure.indexRepair"
    ),
    remember: params
      ? () => {
          recentRepair = { op, id: marker, params };
        }
      : undefined,
  };
}

export function repairDraft(op: string, marker: string | null, schema: InputSchema) {
  const repair = recentRepair;
  if (!repair || repair.id !== marker || repair.op !== op) return;
  const fields = groupedFields(schema).flatMap(({ fields }) => fields);
  const names = new Set(fields.map(({ name }) => name));
  const drafts: Record<string, Draft> = {};
  for (const [name, value] of Object.entries(repair.params)) {
    if (name === "input" && op.startsWith("vcf/") && names.has("vcf_input")) {
      drafts.vcf_input = repair.params.vcf_input ?? value;
    } else if (names.has(name)) drafts[name] = value;
    else if (name === "vcf_input" && names.has("input")) drafts.input = value;
  }
  return drafts;
}
