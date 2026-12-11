import { message } from "../locale.ts";
import { toggle, type Recipe } from "./recipe-types.ts";
import { yScope } from "./recipe-shared.ts";
import type { Draft } from "./schema.ts";

export const YFULL_UPLOAD_URL = "https://www.yfull.com/faq/";
export const YFULL_T2T_SUFFIX = "_Y_MT_T2T.bam";

/** Matches CLI ``commands/_extract_yfull.py`` (``SUFFIX``) and ``commands/extract.py`` (``_scope_suffix``). */
export function yfullOutputSuffix(drafts: Record<string, Draft>): string {
  if (drafts.t2t !== false) return YFULL_T2T_SUFFIX;
  const scope = typeof drafts.y_scope === "string" && drafts.y_scope ? drafts.y_scope : "primary";
  return `_Y_MT${scope === "primary" ? "" : `_${scope}`}.bam`;
}

export function yfullOutputPreview(drafts: Record<string, Draft>): string {
  return drafts.t2t === false
    ? message("next.yfull.outputCurrent", { suffix: yfullOutputSuffix(drafts) })
    : message("next.yfull.output");
}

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
