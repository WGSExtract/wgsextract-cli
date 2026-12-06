import { toggle, type Recipe } from "./recipe-types.ts";
import { yScope } from "./recipe-shared.ts";

export const YFULL_UPLOAD_URL = "https://www.yfull.com/faq/";

export const yfullRecipe: Recipe = {
  action: "next.yfull.action",
  output: "next.yfull.output",
  summary: "next.yfull.summary",
  lesson: "next.yfull.lesson",
  topic: "ancestry",
  externalLink: {
    href: YFULL_UPLOAD_URL,
    intro: "next.yfull.uploadHint",
    label: "next.yfull.uploadInstructions",
  },
  rows: [toggle("t2t", "next.yfull.t2tLabel", "next.yfull.t2tHelp"), yScope],
};
