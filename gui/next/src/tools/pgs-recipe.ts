import { message } from "../locale.ts";
import type { Recipe } from "./recipe-types.ts";

const traits = (
  [
    ["height", "Height"],
    ["cad", "Coronary artery disease"],
    ["t2d", "Type 2 diabetes"],
    ["ldl-cholesterol", "LDL cholesterol"],
    ["triglycerides", "Triglycerides"],
    ["stroke", "Stroke"],
    ["breast-cancer", "Breast cancer"],
    ["prostate-cancer", "Prostate cancer"],
    ["lung-cancer", "Lung cancer"],
    ["thyroid-cancer", "Thyroid cancer"],
    ["bmi", "Body mass index"],
  ] as const
).map(([value, label]) => ({ value, label }));

export const pgsRecipe: Recipe = {
  action: "Calculate scores",
  output: "Polygenic score results",
  lesson:
    "Interpret a score only in the population and method context in which it was validated. It is not a diagnosis.",
  summary: "Calculate a research score from selected variants and a scoring file for the same reference build.",
  get caveat() {
    return message("next.recipe.pgsScope");
  },
  rows: [
    {
      name: "trait",
      label: "Trait",
      control: "select",
      unset: "Choose a curated trait",
      choices: traits,
      help: "Choose from the built-in list. This does not check whether its weights are cached.",
    },
    "pgs_id",
    {
      name: "pgs_ids",
      get label() {
        return message("next.recipe.scoreMode.pgs_ids");
      },
      get help() {
        return message("next.recipe.pgsIdLines");
      },
      reorder: true,
    },
    "scoring_file",
    "build",
    {
      name: "keep_ambiguous",
      control: "switch",
      get label() {
        return message("next.recipe.keepAmbiguous");
      },
      get help() {
        return message("next.recipe.keepAmbiguousHelp");
      },
    },
    "sample",
    "min_match",
  ],
};
