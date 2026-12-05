import { message } from "../locale.ts";
import { fieldType, type Draft, type InputSchema } from "./schema.ts";

const scoreFields = [
  ["trait", "next.recipe.scoreMode.trait"],
  ["pgs_id", "next.recipe.scoreMode.pgs_id"],
  ["pgs_ids", "next.recipe.scoreMode.pgs_ids"],
  ["scoring_file", "next.recipe.scoreMode.scoring_file"],
] as const;

export function recipeMode(op: string, schema: InputSchema) {
  if (op !== "score/pgs") return;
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
