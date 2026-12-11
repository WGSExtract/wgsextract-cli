import { message } from "../locale.ts";
import { fieldType, type Draft, type InputSchema } from "./schema.ts";

const scoreFields = [
  ["trait", "next.recipe.scoreMode.trait"],
  ["pgs_id", "next.recipe.scoreMode.pgs_id"],
  ["pgs_ids", "next.recipe.scoreMode.pgs_ids"],
  ["scoring_file", "next.recipe.scoreMode.scoring_file"],
] as const;

export function recipeMode(op: string, schema: InputSchema) {
  if (op !== "health/pgs") return;
  const fields = scoreFields.filter(([name]) => {
    const field = schema.properties[name];
    return (
      field &&
      (name === "pgs_ids"
        ? fieldType(field.items ?? field) === "string" && fieldType(field) === "array"
        : fieldType(field) === "string")
    );
  });
  if (fields.length < 2) return;
  return {
    label: message("next.recipe.scoreSource"),
    options: fields.map(([value, key]) => ({ value, label: message(key) })),
  };
}

export function activeMode(options: readonly { value: string }[], drafts: Record<string, Draft>) {
  return options.find(({ value }) => Boolean(drafts[value]))?.value ?? options[0]?.value;
}

export function recipeDefaults(op: string, schema: InputSchema, slug: string): Record<string, Draft> {
  if (
    op === "reads/extract" &&
    slug === "yfull" &&
    schema.properties.t2t &&
    fieldType(schema.properties.t2t) === "boolean"
  ) {
    return { t2t: true };
  }
  return {};
}

export function inactiveFields(op: string, drafts: Record<string, Draft>) {
  if (op === "reads/extract") {
    return [
      ...(drafts.region === "unmapped" ? [] : ["fastq"]),
      ...(drafts.region === "y" && drafts.y_scope !== "associated" ? [] : ["poz"]),
      ...(drafts.region === "ymt" && drafts.y_scope !== "associated" ? [] : ["t2t"]),
      ...((drafts.region === "y" && drafts.poz !== true) || (drafts.region === "ymt" && drafts.t2t !== true)
        ? []
        : ["y_scope"]),
    ];
  }
  if (op === "qc/vcf") {
    return [
      ...(drafts.engine === "variantqc" ? [] : ["extra_vcf", "ref", "memory"]),
      ...(drafts.engine === "granite" ? [] : ["samples", "trio_errors"]),
      ...(drafts.engine === "granite" || drafts.engine === "variantqc" ? [] : ["pedigree"]),
    ];
  }
  if (op !== "extract/region") return [];
  const target = drafts.target;
  const formats = typeof drafts.formats === "string" ? drafts.formats.split(",") : [];
  return [
    ...(target === "y" || target === "ymt" ? [] : ["y_scope"]),
    ...(target === "y" && formats.includes("bam") && drafts.y_scope !== "associated" ? [] : ["poz"]),
    ...(target === "y" && formats.includes("vcf") && drafts.y_scope !== "associated" ? [] : ["ybrowse"]),
  ];
}

export function scoreTracks(value: Draft | undefined) {
  return typeof value === "string" ? value.split(",").filter(Boolean) : [];
}

export function readinessConfig(
  op: string,
  slug: string,
  sourceBuild: string | null | undefined,
  drafts: Record<string, Draft>
) {
  if (op === "annotate/chain" && slug === "scores") {
    return { build: sourceBuild, scores: scoreTracks(drafts.annotations) };
  }
  if (op === "annotate/vep") {
    return {
      build: (typeof drafts.vep_assembly === "string" && drafts.vep_assembly) || sourceBuild,
      engine: typeof drafts.engine === "string" ? drafts.engine : undefined,
      cache: typeof drafts.vep_cache === "string" ? drafts.vep_cache : undefined,
    };
  }
  if (op === "reads/extract" && slug === "yfull" && drafts.t2t === true) {
    return { genome: "T2Tv20", sourceBuild };
  }
}
