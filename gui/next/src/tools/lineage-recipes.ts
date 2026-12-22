import { message } from "../locale.ts";
import type { Recipe } from "./recipe-types.ts";

export const yHaplogroupRecipe: Recipe = {
  get action() {
    return message("next.recipe.yAction");
  },
  get output() {
    return message("next.recipe.yOutput");
  },
  get summary() {
    return message("next.recipe.ySummary");
  },
  get lesson() {
    return message("next.recipe.yLesson");
  },
  rows: [
    {
      name: "tree",
      control: "checklist",
      inline: true,
      get label() {
        return message("next.data.recipe.reference-tree");
      },
      get help() {
        return message("next.recipe.yTreeHelp");
      },
      get editList() {
        return message("next.data.recipe.other-tree-ids");
      },
      choices: [
        { value: "yfull", label: "YFull" },
        { value: "theytree", label: "TheYtree" },
        { value: "ftdna", label: "FamilyTreeDNA" },
        { value: "isogg", label: "ISOGG" },
      ],
    },
    {
      name: "ancient",
      control: "switch",
      get label() {
        return message("next.recipe.ancientMarkers");
      },
      get help() {
        return message("next.recipe.ancientMarkersHelp");
      },
    },
  ],
};
