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
    "tree",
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
