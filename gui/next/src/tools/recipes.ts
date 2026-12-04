import { combinedScores, recipes, type Recipe, type RecipeField } from "./recipe-data.ts";
import { fieldType, groupedFields, type Draft, type Field, type InputSchema } from "./schema.ts";

export const scoresOp = "vcf/chain-annotate";
const registry: Readonly<Record<string, Recipe | undefined>> = recipes;
export const recipeFor = (op: string, slug: string): Recipe | undefined =>
  op === scoresOp && slug === "scores" ? combinedScores : Object.hasOwn(registry, op) ? registry[op] : undefined;

export const offlineFields = new Set(["network", "allow_large_download", "download"]);

export function resolveRows(schema: InputSchema, recipe?: Recipe) {
  const all = groupedFields(schema).flatMap(({ fields }) => fields).filter(({ name }) => !offlineFields.has(name));
  const rows = new Map(recipe?.rows.map((entry) => typeof entry === "string" ? [entry, { name: entry }] : [entry.name, entry]));
  return [
    ...[...rows.keys()].flatMap((name) => all.filter((field) => field.name === name)),
    ...all.filter(({ name }) => !rows.has(name)),
  ].map((field) => {
    const row = rows.get(field.name);
    const type = fieldType(field.schema);
    const count = field.schema.enum?.filter((value) => typeof value === "string").length ?? 0;
    const control = row?.control ?? (row && type === "boolean" && typeof field.schema.default === "boolean" ? "switch"
      : row && type === "string" && count > 1 && count <= 4 ? "segments" : undefined);
    return {
      ...field,
      label: row?.label ?? field.label,
      presentation: row ? { ...row, control } : undefined,
      advanced: !field.required && !row && (recipe !== undefined || field.advanced),
    };
  });
}

export type PresentedField = ReturnType<typeof resolveRows>[number];

export function offeredChoices(field: Field, presentation?: RecipeField) {
  const raw = field.schema.enum?.filter((value): value is string => typeof value === "string");
  if (!raw) return presentation?.choices ?? [];
  return raw.flatMap((value) => {
    const option = presentation?.choices?.find((item) => item.value === value);
    return option ? [option] : presentation?.choices ? [] : [{ value, label: value }];
  }).sort((a, b) => presentation?.choices
    ? presentation.choices.findIndex(({ value }) => value === a.value) -
      presentation.choices.findIndex(({ value }) => value === b.value) : 0);
}

export function listValue(field: Field, value?: Draft) {
  const separator = fieldType(field.schema) === "array" ? "\n" : ",";
  const raw = typeof value === "string" ? value : field.schema.default;
  const values = Array.isArray(raw) ? raw.filter((item): item is string => typeof item === "string")
    : typeof raw === "string" ? raw.split(separator).map((part) => part.trim()).filter(Boolean) : [];
  return { values, separator };
}

export function recipeErrors(op: string, slug: string, schema: InputSchema, drafts: Record<string, Draft>) {
  const errors: Record<string, string> = {};
  const recipe = recipeFor(op, slug);
  for (const field of resolveRows(schema, recipe)) {
    const control = field.presentation?.control;
    if (control !== "checklist" && control !== "ordered") continue;
    if ((field.required || field.name === "annotations" || Object.hasOwn(drafts, field.name))
      && !listValue(field, drafts[field.name] ?? (slug === "scores" ? "" : undefined)).values.length)
      errors[field.name] = "Choose at least one.";
  }
  if (op === "vcf/acmg" && Object.hasOwn(schema.properties, "research_acmg") && drafts.research_acmg !== true)
    errors.research_acmg = "Confirm research-only use before checking inputs.";
  return errors;
}
