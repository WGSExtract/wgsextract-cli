import {
  aadrSampleIdError,
  hasAadrFormat,
  microarrayResourceError,
  recommendedMicroarrayFormats,
} from "../guided/microarray-formats.ts";
import {
  multiqcMetricsRecipe,
  petAlignRecipe,
  quickCoverageRecipe,
  readExtractRecipes,
  readsConvertRecipes,
  recipes,
  smallCallerRecipes,
} from "./recipe-data.ts";
import { combinedScores } from "./recipe-shared.ts";
import type { Recipe, RecipeField } from "./recipe-types.ts";
import { localizedCopy, message } from "../locale.ts";
import { fieldType, groupedFields, type Draft, type Field, type InputSchema, type Params } from "./schema.ts";
import { choiceLabel, withRecipeCopy } from "./recipe-copy.ts";
import { primaryInputs } from "./context.ts";
import { fileRecipeErrors, fileRecipeHidden, fileRecipes, mergeFastqRecipe } from "./file-recipes.ts";
import { taskRecipeErrors, taskRecipes } from "./task-recipes.ts";
import { yfullRecipe } from "./yfull-recipe.ts";
import { validPgsIds } from "./ordered-values.ts";

export const scoresOp = "annotate/chain";
const registry: Readonly<Record<string, Recipe | undefined>> = {
  ...recipes,
  ...fileRecipes,
  ...taskRecipes,
};
const isConvertMode = (mode?: string): mode is keyof typeof readsConvertRecipes =>
  Boolean(mode && Object.hasOwn(readsConvertRecipes, mode));

export const recipeFor = (
  op: string,
  slug: string,
  modeOrDrafts?: string | Readonly<Record<string, Draft>>
): Recipe | undefined => {
  const mode =
    typeof modeOrDrafts === "string"
      ? modeOrDrafts
      : op === "reads/convert" && typeof modeOrDrafts?.to === "string"
        ? modeOrDrafts.to
        : undefined;
  const metricsOnly =
    modeOrDrafts === "metrics" || (typeof modeOrDrafts === "object" && modeOrDrafts?.metrics_only === true);
  return localizedCopy(
    op === "qc/multiqc" && metricsOnly
      ? multiqcMetricsRecipe
      : op === scoresOp && slug === "scores"
        ? combinedScores
        : op === "reads/convert" && isConvertMode(mode)
          ? readsConvertRecipes[mode]
          : op === "reads/merge" && slug === "merge-fastq"
            ? mergeFastqRecipe
            : op === "reads/align" && slug === "pet-align"
              ? petAlignRecipe
              : op === "qc/coverage" && slug === "coverage-sample"
                ? quickCoverageRecipe
                : op === "reads/extract" && slug === "yfull"
                  ? yfullRecipe
                  : op === "reads/extract" && Object.hasOwn(readExtractRecipes, slug)
                    ? readExtractRecipes[slug]
                    : op === "call/small" && Object.hasOwn(smallCallerRecipes, slug)
                      ? smallCallerRecipes[slug]
                      : Object.hasOwn(registry, op)
                        ? registry[op]
                        : undefined
  );
};

export const offlineFields = new Set(["network", "allow_large_download", "download"]);
const sourceNames = new Set(["input", "inputs", "vcf_input", "vcf_inputs", "r1", "r2", "paths"]);
export type RegionMode = "whole" | "chromosomes" | "gene" | "coordinates" | "bed";

const filled = (value: Draft | undefined) => typeof value === "string" && Boolean(value.trim());

export function regionErrors(mode: RegionMode, drafts: Record<string, Draft>): Record<string, string> {
  if (mode === "whole") return {};
  const literal = filled(drafts.literal_region);
  const name = mode === "gene" || mode === "bed" ? mode : "region";
  if (literal && filled(drafts[name])) {
    return { literal_region: message("next.data.field.literal-region-help") };
  }
  if (filled(drafts[name]) || literal) return {};
  return {
    [name]:
      mode === "bed"
        ? message("next.tools.errors.bed")
        : mode === "gene"
          ? message("next.tools.errors.gene")
          : mode === "chromosomes"
            ? message("next.tools.errors.chromosome")
            : message("next.tools.errors.coordinates"),
  };
}

export function trioErrors(drafts: Record<string, Draft>): Record<string, string> {
  const errors: Record<string, string> = {};
  const roles = [
    ["proband", message("next.tools.trio.child")],
    ["mother", message("next.tools.trio.mother")],
    ["father", message("next.tools.trio.father")],
  ] as const;
  const paths = roles.map(([name]) => drafts[name]);
  const alignments = paths.map((path) => typeof path === "string" && /\.(?:bam|cram)$/i.test(path));
  for (const [index, [name, role]] of roles.entries()) {
    const path = paths[index];
    if (!filled(path)) {
      errors[name] = message("next.tools.trio.chooseFile", { role });
      continue;
    }
    if (paths.every(filled) && alignments.some(Boolean) && !alignments.every(Boolean)) {
      errors[name] = message("next.tools.trio.fileTypes");
      continue;
    }
    const shared = roles.filter(([other], position) => other !== name && paths[position] === path);
    if (!shared.length) continue;
    if (alignments[index]) {
      errors[name] = message("next.tools.trio.alignments");
      continue;
    }
    const sample = drafts[`${name}_sample`];
    if (!filled(sample)) errors[`${name}_sample`] = message("next.tools.trio.enterSample", { role });
    else if (shared.some(([other]) => String(drafts[`${other}_sample`] ?? "").trim() === String(sample).trim()))
      errors[`${name}_sample`] = message("next.tools.trio.distinctSamples");
  }
  return errors;
}

export function resolveRows(schema: InputSchema, recipe?: Recipe, op?: string) {
  const all = groupedFields(schema, op)
    .flatMap(({ fields }) => fields)
    .filter(({ name }) => !offlineFields.has(name) && !fileRecipeHidden(op).includes(name));
  const rows = new Map(
    recipe?.rows.map((entry) => (typeof entry === "string" ? [entry, { name: entry }] : [entry.name, entry]))
  );
  const mainSources = new Set(
    recipe?.sourceRoles
      ? Object.keys(recipe.sourceRoles)
      : [...(op ? primaryInputs(op, schema).map(({ name }) => name) : []), ...(op === "reads/align" ? ["r2"] : [])]
  );
  return [
    ...[...rows.keys()].flatMap((name) => all.filter((field) => field.name === name)),
    ...all.filter(({ name }) => !rows.has(name)),
  ].map((field) => {
    const row = rows.get(field.name);
    const main = field.required || Boolean(row) || mainSources.has(field.name);
    const copy =
      main ||
      (recipe && sourceNames.has(field.name)) ||
      (recipe?.sourceRoles && /^(proband|mother|father)_sample$/.test(field.name))
        ? withRecipeCopy(row ?? { name: field.name }, op)
        : undefined;
    const type = fieldType(field.schema);
    const count = field.schema.enum?.filter((value) => typeof value === "string").length ?? 0;
    const control =
      row?.control ??
      (row && type === "boolean" && typeof field.schema.default === "boolean"
        ? "switch"
        : row && type === "string" && count > 1 && count <= 4
          ? "segments"
          : undefined);
    return {
      ...field,
      label: copy?.label ?? field.label,
      presentation: copy ? { ...copy, control } : undefined,
      advanced: !main && (recipe !== undefined || field.advanced),
    };
  });
}

export type PresentedField = ReturnType<typeof resolveRows>[number];

export function offeredChoices(field: Field, presentation?: RecipeField, op?: string) {
  const raw = field.schema.enum?.filter((value): value is string => typeof value === "string");
  if (!raw) return presentation?.choices ?? [];
  return raw
    .flatMap((value) => {
      const option = presentation?.choices?.find((item) => item.value === value);
      return option
        ? [option]
        : presentation?.choices
          ? []
          : [{ value, label: choiceLabel(value, { op, field: field.name }) }];
    })
    .sort((a, b) =>
      presentation?.choices
        ? presentation.choices.findIndex(({ value }) => value === a.value) -
          presentation.choices.findIndex(({ value }) => value === b.value)
        : 0
    );
}

export function listValue(field: Field, value?: Draft) {
  const separator = fieldType(field.schema) === "array" ? "\n" : ",";
  const raw = typeof value === "string" ? value : field.schema.default;
  const values = Array.isArray(raw)
    ? raw.filter((item): item is string => typeof item === "string")
    : typeof raw === "string"
      ? raw
          .split(separator)
          .map((part) => part.trim())
          .filter(Boolean)
      : [];
  return { values, separator };
}

const readExtractPresets: Readonly<Record<string, string>> = {
  mtdna: "mt",
  "y-chromosome": "y",
  yfull: "ymt",
  unmapped: "unmapped",
};

export const readExtractPreset = (slug: string) =>
  Object.hasOwn(readExtractPresets, slug) ? readExtractPresets[slug] : undefined;

export const readExtractSlug = (region?: string) =>
  Object.entries(readExtractPresets).find(([, preset]) => preset === region)?.[0];

export function initialRecipeDrafts(op: string, slug: string, selector?: string | null): Record<string, Draft> {
  if (op === scoresOp && slug === "scores") return { annotations: "" };
  if (op === "microarray/make") return { formats: recommendedMicroarrayFormats.join(",") };
  if (op === "lineage/y") return { tree: "yfull,theytree,ftdna,isogg" };
  if (op === "lineage/mt") {
    return { tree: "yfull-mtree-rcrs,phylotree-fu-rcrs,phylotree-rcrs,mitotree-rcrs" };
  }
  if (op === "call/small") {
    if (Object.hasOwn(smallCallerRecipes, slug)) return { caller: slug };
    if (selector === "indel") return { variants: selector };
  }
  if (op === "qc/vcf" && (selector === "variantqc" || selector === "granite")) return { engine: selector };
  if (op === "qc/coverage" && (slug === "coverage-sample" || selector === "quick")) return { quick: true };
  if (op === "reads/convert") {
    return { to: selector && Object.hasOwn(readsConvertRecipes, selector) ? selector : "cram" };
  }
  if (op === "qc/multiqc" && selector === "metrics") return { metrics_only: true };
  if (op === "reads/extract") {
    const region = readExtractPreset(slug);
    if (region) return { region };
  }
  if (op === "vcf/repair" && slug === "repair-ftdna") return { source: "ftdna" };
  if (op === "reads/align" && slug === "pet-align") return { species: selector === "cat" ? "cat" : "dog" };
  if (op === "ref/check" && (slug === "reference-n-counts" || selector === "count-ns")) return { count_ns: true };
  if ((op === "ref/index" && selector === "dense-sa") || op === "ref/list" || op === "ref/remove") {
    return { dense_sa: true };
  }
  return {};
}

export function normalizeRecipeParams(op: string, params: Params) {
  if (op === "microarray/make" && typeof params.aadr_sample_id === "string") {
    const trimmed = params.aadr_sample_id.trim();
    if (trimmed) params.aadr_sample_id = trimmed;
    else delete params.aadr_sample_id;
  }
}

function hasAlternativeValue(schema: InputSchema, fieldName: string, drafts: Record<string, Draft>): boolean {
  const groups = schema["x-ui-input-alternatives"];
  if (!Array.isArray(groups)) return false;
  return groups.some(
    (group) =>
      Array.isArray(group) &&
      group.some((branch) => Array.isArray(branch) && branch.includes(fieldName)) &&
      group.some(
        (branch) =>
          Array.isArray(branch) &&
          !branch.includes(fieldName) &&
          branch.some((other) => {
            const val = drafts[other];
            return typeof val === "string" ? Boolean(val.trim()) : val === true;
          })
      )
  );
}

function checklistFieldError(
  op: string,
  slug: string,
  schema: InputSchema,
  field: PresentedField,
  drafts: Record<string, Draft>,
  options?: { aadr2mInstalled?: boolean; checkFailed?: boolean }
): string | undefined {
  const control = field.presentation?.control;
  if (control !== "checklist" && control !== "ordered") return;
  const list = listValue(field, drafts[field.name] ?? (slug === "scores" ? "" : undefined));
  if (
    (field.required || field.name === "annotations" || Object.hasOwn(drafts, field.name)) &&
    !list.values.length &&
    (field.required || !hasAlternativeValue(schema, field.name, drafts))
  ) {
    return message("next.recipe.chooseOne");
  }
  if (op === "microarray/make" && field.name === "formats") {
    return microarrayResourceError(list.values, {
      aadr2mInstalled: options?.aadr2mInstalled === true,
      checkFailed: options?.checkFailed === true,
    });
  }
  return undefined;
}

export function recipeErrors(
  op: string,
  slug: string,
  schema: InputSchema,
  drafts: Record<string, Draft>,
  options?: { aadr2mInstalled?: boolean; checkFailed?: boolean }
) {
  const errors = { ...fileRecipeErrors(op, drafts, slug), ...taskRecipeErrors(op, drafts) };
  const recipe = recipeFor(op, slug);
  const rows = resolveRows(schema, recipe, op);
  for (const field of rows) {
    const problem = checklistFieldError(op, slug, schema, field, drafts, options);
    if (problem) errors[field.name] = problem;
  }
  if (op === "microarray/make" && typeof drafts.aadr_sample_id === "string") {
    const formatsField = rows.find((field) => field.name === "formats");
    const selectedFormats = formatsField
      ? listValue(formatsField, drafts.formats).values
      : typeof drafts.formats === "string"
        ? drafts.formats
            .split(",")
            .map((part) => part.trim())
            .filter(Boolean)
        : [];
    if (hasAadrFormat(selectedFormats)) {
      const sampleProblem = aadrSampleIdError(drafts.aadr_sample_id);
      if (sampleProblem) errors.aadr_sample_id = sampleProblem;
    }
  }
  if (op === "health/acmg" && Object.hasOwn(schema.properties, "research_acmg") && drafts.research_acmg !== true)
    errors.research_acmg = message("next.recipe.confirmResearch");
  if (
    drafts.pgs_ids &&
    !validPgsIds(
      String(drafts.pgs_ids)
        .split(/\r?\n/)
        .filter((line) => line.trim())
    )
  )
    errors.pgs_ids = message("next.recipe.invalidPgsIds");
  if (
    op === "microarray/identify" &&
    !filled(drafts.input) &&
    (drafts.detailed === true || drafts.list_revisions !== true)
  ) {
    errors.input = message("next.tools.errors.chooseDnaFile");
  }
  if (op === "qc/coverage" && !filled(drafts.input) && (drafts.quick === true || drafts.status !== true)) {
    errors.input = message("next.tools.errors.chooseAlignment");
  }
  return errors;
}
