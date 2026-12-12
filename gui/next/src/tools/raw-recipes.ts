import { choice, segments, type Recipe } from "./recipe-types.ts";
import { html, recipe, region } from "./recipe-shared.ts";

export const rawRecipes = {
  "consensus/dfasta": recipe(
    "next.data.run.raw-to-fasta.action",
    "next.data.run.raw-to-fasta.output",
    "next.data.run.raw-to-fasta.lesson",
    "output",
    region,
    "sample",
    "uncalled",
    "compress"
  ),
  "consensus/to-gvcf": recipe(
    "next.data.run.raw-from-fasta.action",
    "next.data.run.raw-from-fasta.output",
    "next.data.run.raw-from-fasta.lesson",
    "input",
    "output",
    "sample",
    "emit_nocall_blocks"
  ),
  "raw/info": recipe(
    "next.data.run.raw-info.action",
    "next.data.run.raw-info.output",
    "next.data.run.raw-info.lesson",
    "detailed",
    "verify_md5",
    html
  ),
  "raw/compare": recipe(
    "next.data.run.raw-compare.action",
    "next.data.run.raw-compare.output",
    "next.data.run.raw-compare.lesson",
    "input",
    "input2",
    region,
    html
  ),
  "raw/phase": {
    ...recipe(
      "next.data.run.raw-phase.action",
      "next.data.run.raw-phase.output",
      "next.data.run.raw-phase.lesson",
      segments(
        "unphased",
        "next.data.recipe.raw-phase-unphased",
        [
          choice("iupac", "next.data.recipe.raw-phase-unphased-iupac"),
          choice("n", "next.data.recipe.raw-phase-unphased-n"),
        ],
        "next.data.recipe.raw-phase-unphased-help"
      ),
      region,
      "compress",
      html
    ),
    sourceRoles: {
      input: "next.data.recipe.child",
      mother: "next.data.recipe.mother",
      father: "next.data.recipe.father",
    },
  },
} satisfies Record<string, Recipe>;
