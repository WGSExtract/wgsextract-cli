import { nonLocalFields } from "../tools/offline-preflight.ts";
import { recipeFor, resolveRows } from "../tools/recipes.ts";
import { collectParams, effectiveToolSchema, type Draft, type InputSchema } from "../tools/schema.ts";

// These fields already have controls on the guided page. In particular, the
// source paths must never acquire a second, independent draft in All options.
export const microarrayControls = [
  "input",
  "formats",
  "strand_ambiguous",
  "min_dp",
  "min_gq",
  "call_reasons",
  "ref",
  "sample",
  "aadr_sample_id",
  "aadr_sex",
] as const;

export function conversionControls(op: string, to?: string) {
  return [
    "input",
    "ref",
    "threads",
    "outdir",
    ...(op === "reads/convert" ? ["to"] : []),
    ...(op === "reads/convert" && to === "cram" ? ["cram_version"] : []),
    ...(op === "reads/subset" ? ["fraction"] : []),
    ...(op === "reads/convert" && to === "ubam" ? ["r1"] : []),
  ];
}

export function ancestryControls(op: string, kit: boolean) {
  return [
    "input",
    "ref",
    ...(op === "ancestry/admixture" ? ["paint"] : []),
    ...(op === "ancestry/admixture" && kit ? ["build"] : []),
  ];
}

export function genomeExportControls(op: string) {
  return op === "reads/extract" ? ["input", "t2t"] : ["input"];
}

export function remainingOptionFields(
  schema: InputSchema,
  op: string,
  slug: string,
  curated: readonly string[],
  mode?: string
) {
  const effective = mode ? effectiveToolSchema(op, schema, { to: mode }) : schema;
  return resolveRows(effective, recipeFor(op, slug, mode), op).filter(({ name }) => !curated.includes(name));
}

export function collectGuidedOptions(schema: InputSchema, op: string, drafts: Record<string, Draft>) {
  const { params, errors } = collectParams(schema, drafts, op);
  return { params, errors: { ...errors, ...nonLocalFields(schema, params) } };
}
