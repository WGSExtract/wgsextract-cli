import { message } from "../locale.ts";
import type { Recipe } from "./recipe-types.ts";

const traits = (
  [
    ["height", "next.recipe.pgs.trait.height"],
    ["cad", "next.recipe.pgs.trait.cad"],
    ["t2d", "next.recipe.pgs.trait.t2d"],
    ["ldl-cholesterol", "next.recipe.pgs.trait.ldlCholesterol"],
    ["triglycerides", "next.recipe.pgs.trait.triglycerides"],
    ["stroke", "next.recipe.pgs.trait.stroke"],
    ["breast-cancer", "next.recipe.pgs.trait.breastCancer"],
    ["prostate-cancer", "next.recipe.pgs.trait.prostateCancer"],
    ["lung-cancer", "next.recipe.pgs.trait.lungCancer"],
    ["thyroid-cancer", "next.recipe.pgs.trait.thyroidCancer"],
    ["bmi", "next.recipe.pgs.trait.bmi"],
  ] as const
).map(([value, key]) => ({
  value,
  get label() {
    return message(key);
  },
}));

export const pgsRecipe: Recipe = {
  get action() {
    return message("next.recipe.pgs.action");
  },
  get output() {
    return message("next.recipe.pgs.output");
  },
  get lesson() {
    return message("next.recipe.pgs.lesson");
  },
  get summary() {
    return message("next.recipe.pgs.summary");
  },
  get caveat() {
    return message("next.recipe.pgsScope");
  },
  rows: [
    {
      name: "trait",
      get label() {
        return message("next.recipe.pgs.traitLabel");
      },
      control: "select",
      get unset() {
        return message("next.recipe.pgs.traitUnset");
      },
      choices: traits,
      get help() {
        return message("next.recipe.pgs.traitHelp");
      },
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
