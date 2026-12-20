import { message } from "../locale.ts";
import { toggle, type Recipe } from "./recipe-types.ts";
import { yScope } from "./recipe-shared.ts";
import type { Draft } from "./schema.ts";

export const YFULL_UPLOAD_URL = "https://www.yfull.com/faq/";
export const YFULL_T2T_SUFFIX = "_Y_MT_T2T.bam";

const INPUT_STEM_EXTENSIONS = [
  ".vcf.gz",
  ".vcf.bgz",
  ".dfna.gz",
  ".dfna.bgz",
  ".fasta.gz",
  ".fna.gz",
  ".fa.gz",
  ".tsv.gz",
  ".tab.gz",
  ".bam",
  ".cram",
  ".vcf",
  ".bcf",
  ".dfna",
];

const windowsDrivePath = /^[A-Za-z]:/;
const windowsUncPath = /^\\\\/;

function pathBasename(trimmed: string): string | undefined {
  const name = windowsUncPath.test(trimmed)
    ? trimmed.split(/[/\\]/).at(-1)
    : windowsDrivePath.test(trimmed)
      ? trimmed.slice(2).split(/[/\\]/).at(-1)
      : trimmed.split("/").at(-1);
  return name && name !== "." && name !== ".." ? name : undefined;
}

/** Matches CLI ``core/ref_library/assets.py`` (``input_stem``). */
export function yfullInputStem(inputPath?: string): string | undefined {
  const trimmed = inputPath?.trim();
  if (!trimmed) return undefined;
  const name = pathBasename(trimmed);
  if (!name) return undefined;
  const lower = name.toLowerCase();
  for (const ext of INPUT_STEM_EXTENSIONS) {
    if (lower.endsWith(ext)) return name.slice(0, -ext.length);
  }
  const dot = name.lastIndexOf(".");
  return dot > 0 ? name.slice(0, dot) : name;
}

/** Matches CLI ``commands/reads/_yfull.py`` (``SUFFIX``) and ``commands/_extract_common.py`` (``_scope_suffix``). */
export function yfullOutputSuffix(drafts: Record<string, Draft>): string {
  if (drafts.t2t !== false) return YFULL_T2T_SUFFIX;
  const scope = typeof drafts.y_scope === "string" && drafts.y_scope ? drafts.y_scope : "primary";
  return `_Y_MT${scope === "primary" ? "" : `_${scope}`}.bam`;
}

export function yfullOutputFilename(drafts: Record<string, Draft>, input?: string): string | undefined {
  const stem = yfullInputStem(input ?? (typeof drafts.input === "string" ? drafts.input : undefined));
  return stem !== undefined ? `${stem}${yfullOutputSuffix(drafts)}` : undefined;
}

export function yfullOutputPreview(drafts: Record<string, Draft>, input?: string): string {
  const file = yfullOutputFilename(drafts, input);
  if (file) {
    return drafts.t2t === false
      ? message("next.yfull.outputCurrentNamed", { file })
      : message("next.yfull.outputNamed", { file });
  }
  return drafts.t2t === false
    ? message("next.yfull.outputCurrent", { suffix: yfullOutputSuffix(drafts) })
    : message("next.yfull.output");
}

export function yfullSummary(drafts: Record<string, Draft>, input?: string): string {
  const file = yfullOutputFilename(drafts, input);
  if (file) {
    return drafts.t2t === false
      ? message("next.yfull.summaryCurrentNamed", { file })
      : message("next.yfull.summaryNamed", { file });
  }
  return drafts.t2t === false
    ? message("next.yfull.summaryCurrent", { suffix: yfullOutputSuffix(drafts) })
    : message("next.yfull.summary");
}

export function yfullT2tHelp(input?: string): string {
  const stem = yfullInputStem(input);
  return stem !== undefined
    ? message("next.yfull.t2tHelpNamed", { file: `${stem}${YFULL_T2T_SUFFIX}` })
    : message("next.yfull.t2tHelp");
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
