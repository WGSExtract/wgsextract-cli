import { message } from "../locale.ts";
import { ref, tableFormat } from "./recipe-shared.ts";
import { choice, field, segments, toggle, type Recipe } from "./recipe-types.ts";
import type { Draft } from "./schema.ts";
import { isVariantInput } from "./multi-sources.ts";

export type TaskRecipeOperation =
  | "report/hirisplex-s"
  | "report/diff"
  | "vcf/compare"
  | "lookup/variant"
  | "reads/archive"
  | "reads/restore"
  | "annotate/gtex"
  | "annotate/regulatory"
  | "methylation/regions"
  | "health/paralogs"
  | "health/target-cnv"
  | "health/panel/check"
  | "lineage/y-private"
  | "ancestry/roh"
  | "qc/segments";

const filled = (value: Draft | undefined) => typeof value === "string" && Boolean(value.trim());
const COMPARE_LABEL = /^[A-Za-z][A-Za-z0-9_-]*$/;

function draftLines(value: Draft | undefined): string[] {
  return typeof value === "string" ? value.split(/\r?\n/).filter((line) => line.trim()) : [];
}

function parseLabelledLines(lines: readonly string[]): {
  labels: Set<string>;
  invalid: boolean;
  duplicate?: string;
} {
  const labels = new Set<string>();
  for (const line of lines) {
    const separator = line.indexOf("=");
    const label = separator > 0 ? line.slice(0, separator) : "";
    const value = separator > 0 ? line.slice(separator + 1) : "";
    if (!label || !value || !COMPARE_LABEL.test(label)) return { labels, invalid: true };
    if (labels.has(label)) return { labels, invalid: false, duplicate: label };
    labels.add(label);
  }
  return { labels, invalid: false };
}

export const taskRecipes: Readonly<Record<TaskRecipeOperation, Recipe>> = {
  "report/hirisplex-s": {
    action: "next.guided.hirisplex.action",
    output: "next.guided.hirisplex.localOutput",
    topic: "files",
    summary: "next.tasks.hirisplex.about",
    lesson: "next.data.run.hirisplex.lesson",
    caveat: "next.guided.hirisplex.disclosure",
    rows: [
      {
        name: "build",
        control: "select",
        unset: "next.data.recipe.use-detected-build",
        choices: [
          choice("GRCh37", "next.data.recipe.grch37"),
          choice("GRCh38", "next.data.recipe.grch38"),
          choice("CHM13v2.0", "next.data.recipe.t2t-chm13-v2"),
        ],
      },
      "min_dp",
      "sample",
      ref,
    ],
  },
  "report/diff": {
    action: "next.data.run.report-diff.action",
    output: "next.data.run.report-diff.output",
    topic: "health",
    summary: "next.data.run.report-diff.summary",
    lesson: "next.data.run.report-diff.lesson",
    rows: ["before", "after"],
  },
  "vcf/compare": {
    action: "next.data.run.vcf-compare.action",
    output: "next.data.run.vcf-compare.output",
    topic: "variants",
    bedScope: true,
    singleRegion: true,
    summary: "next.data.run.vcf-compare.summary",
    lesson: "next.data.run.vcf-compare.lesson",
    rows: [
      "callset",
      segments("mode", "next.data.field.comparison-mode"),
      "include",
      "exclude",
      field("region", "next.data.recipe.region", "next.data.field.compare-region-help"),
      field("bed", "next.data.field.bed", "next.data.field.compare-bed-help"),
      tableFormat,
    ],
  },
  "lookup/variant": {
    action: "next.data.run.lookup.action",
    output: "next.data.run.lookup.output",
    topic: "variants",
    summary: "next.data.run.lookup.summary",
    lesson: "next.data.run.lookup.lesson",
    rows: ["rsid", "gene", "locus", "sample", "gvcf"],
  },
  "reads/archive": {
    action: "next.data.run.reads-archive.action",
    output: "next.data.run.reads-archive.output",
    topic: "files",
    summary: "next.data.run.reads-archive.summary",
    lesson: "next.data.run.reads-archive.lesson",
    rows: ["r1", "r2", "output"],
  },
  "reads/restore": {
    action: "next.data.run.reads-restore.action",
    output: "next.data.run.reads-restore.output",
    topic: "files",
    summary: "next.data.run.reads-restore.summary",
    lesson: "next.data.run.reads-restore.lesson",
    rows: ["input", "output", "output_r2"],
  },
  "annotate/gtex": {
    action: "next.data.run.annotate-gtex.action",
    output: "next.data.run.annotate-gtex.output",
    topic: "variants",
    summary: "next.data.run.annotate-gtex.summary",
    lesson: "next.data.run.annotate-gtex.lesson",
    rows: ["pairs", ref],
  },
  "annotate/regulatory": {
    action: "next.data.run.annotate-regulatory.action",
    output: "next.data.run.annotate-regulatory.output",
    topic: "variants",
    summary: "next.data.run.annotate-regulatory.summary",
    lesson: "next.data.run.annotate-regulatory.lesson",
    rows: [ref],
  },
  "methylation/regions": {
    action: "next.data.run.methylation-regions.action",
    output: "next.data.run.methylation-regions.output",
    topic: "sequencing",
    summary: "next.data.run.methylation-regions.summary",
    lesson: "next.data.run.methylation-regions.lesson",
    rows: [
      segments("build", "next.data.recipe.reference-build"),
      segments("preset", "next.data.field.region-set"),
      "ref",
      toggle("partition_hp", "next.data.field.partition-hp"),
      toggle("hydroxymethyl", "next.data.recipe.include-hydroxymethylation"),
      tableFormat,
    ],
  },
  "health/paralogs": {
    action: "next.data.run.health-paralogs.action",
    output: "next.data.run.health-paralogs.output",
    topic: "variants",
    summary: "next.data.run.health-paralogs.summary",
    lesson: "next.data.run.health-paralogs.lesson",
    caveat: "next.data.run.health-paralogs.caveat",
    rows: ["genes", ref],
  },
  "health/target-cnv": {
    action: "next.data.run.health-target-cnv.action",
    output: "next.data.run.health-target-cnv.output",
    topic: "variants",
    summary: "next.data.run.health-target-cnv.summary",
    lesson: "next.data.run.health-target-cnv.lesson",
    caveat: "next.data.run.health-target-cnv.caveat",
    rows: ["bed", ref],
  },
  "health/panel/check": {
    action: "next.data.run.panel-check.action",
    output: "next.data.run.panel-check.output",
    topic: "health",
    summary: "next.data.run.panel-check.summary",
    lesson: "next.data.run.panel-check.lesson",
    rows: ["panel", segments("build", "next.data.recipe.reference-build")],
  },
  "lineage/y-private": {
    action: "next.data.run.lineage-y-private.action",
    output: "next.data.run.lineage-y-private.output",
    topic: "ancestry",
    summary: "next.data.run.lineage-y-private.summary",
    lesson: "next.data.run.lineage-y-private.lesson",
    rows: [segments("build", "next.data.recipe.reference-build"), "sample", ref],
  },
  "ancestry/roh": {
    action: "next.data.run.ancestry-roh.action",
    output: "next.data.run.ancestry-roh.output",
    topic: "ancestry",
    summary: "next.data.run.ancestry-roh.summary",
    lesson: "next.data.run.ancestry-roh.lesson",
    rows: ["af_file", segments("build", "next.data.recipe.reference-build"), "sample", "regions"],
  },
  "qc/segments": {
    action: "next.data.run.qc-segments.action",
    output: "next.data.run.qc-segments.output",
    topic: "ancestry",
    summary: "next.data.run.qc-segments.summary",
    lesson: "next.data.run.qc-segments.lesson",
    sourceRoles: {
      input: "next.data.recipe.first-person",
      input2: "next.data.recipe.second-person",
    },
    rows: [
      field("input", "next.data.recipe.first-persons-file"),
      field("input2", "next.data.recipe.second-persons-file"),
      field("sites", "next.data.recipe.marker-panel", "next.data.recipe.segments-panel-help"),
      "min_cm",
    ],
  },
};

export function taskRecipeErrors(op: string, drafts: Record<string, Draft>): Record<string, string> {
  const errors: Record<string, string> = {};
  if (op === "lookup/variant") {
    const hasRsid = filled(drafts.rsid);
    const hasGene = filled(drafts.gene);
    const hasLocus = filled(drafts.locus);
    if (!hasRsid && !hasGene && !hasLocus) errors.rsid = message("next.tools.errors.lookupQuery");
    else if (hasRsid && hasGene) errors.gene = message("next.tools.errors.lookupExclusive");
  }
  if (op === "vcf/compare") {
    const callsetLines = draftLines(drafts.callset);
    const parsedCallsets = parseLabelledLines(callsetLines);
    const callsetLabels = parsedCallsets.labels;
    if (callsetLines.length) {
      if (parsedCallsets.invalid) errors.callset = message("next.tools.errors.compareCallsetFormat");
      else if (parsedCallsets.duplicate)
        errors.callset = message("next.tools.errors.compareDuplicateLabel", { label: parsedCallsets.duplicate });
      else if (callsetLabels.size < 2) errors.callset = message("next.tools.errors.compareCallsetMin");
    }
    const checkUnknown = (names: Iterable<string>) =>
      [...new Set(names)].filter((label) => !callsetLabels.has(label)).sort();

    for (const fieldName of ["sample", "gvcf"] as const) {
      const lines = draftLines(drafts[fieldName]);
      if (!lines.length) continue;
      const parsed = parseLabelledLines(lines);
      if (parsed.invalid) errors[fieldName] = message("next.tools.errors.compareEntryFormat");
      else if (parsed.duplicate)
        errors[fieldName] = message("next.tools.errors.compareDuplicateLabel", { label: parsed.duplicate });
      else if (!errors.callset && callsetLabels.size) {
        const unknown = checkUnknown(parsed.labels);
        if (unknown.length)
          errors[fieldName] = message("next.tools.errors.compareUnknownLabels", { labels: unknown.join(", ") });
      }
    }
    if (draftLines(drafts.gvcf).length && drafts.reference_evidence !== "gvcf" && !errors.gvcf) {
      errors.gvcf = message("next.tools.errors.compareGvcfNeedsEvidence");
    }
    const mode = typeof drafts.mode === "string" && drafts.mode ? drafts.mode : "concordance";
    if (mode === "shared" || mode === "unique") {
      const includeLines = draftLines(drafts.include);
      const excludeLines = draftLines(drafts.exclude);
      const includeSet = new Set(includeLines);
      const excludeSet = new Set(excludeLines);
      if (mode === "shared" && includeSet.size < 2) {
        errors.include = message("next.tools.errors.compareSharedMinInclude");
      } else if (mode === "unique") {
        if (!includeSet.size) errors.include = message("next.tools.errors.compareUniqueNeedInclude");
        if (!excludeSet.size) errors.exclude = message("next.tools.errors.compareUniqueNeedExclude");
      }
      if (!errors.callset && callsetLabels.size) {
        const unknownInclude = checkUnknown(includeSet);
        if (unknownInclude.length && !errors.include)
          errors.include = message("next.tools.errors.compareUnknownLabels", { labels: unknownInclude.join(", ") });
        const unknownExclude = checkUnknown(excludeSet);
        if (unknownExclude.length && !errors.exclude)
          errors.exclude = message("next.tools.errors.compareUnknownLabels", { labels: unknownExclude.join(", ") });
      }
      if ([...includeSet].some((label) => excludeSet.has(label)) && !errors.exclude) {
        errors.exclude = message("next.tools.errors.compareLabelOverlap");
      }
    }
    if (drafts.atomize === true && !filled(drafts.ref)) errors.ref = message("next.tools.errors.compareAtomizeRef");
    if (
      drafts.emit_partition_vcfs === true &&
      (mode !== "concordance" || (callsetLines.length > 0 && callsetLabels.size !== 2))
    ) {
      errors.emit_partition_vcfs = message("next.tools.errors.comparePartitionTwo");
    }
  }
  if (op === "qc/segments") {
    const inputs = [drafts.input, drafts.input2];
    if (inputs.every(filled) && drafts.input === drafts.input2)
      errors.input2 = message("next.tools.errors.segmentsSameFile");
    if (!filled(drafts.sites) && inputs.some((path) => typeof path === "string" && isVariantInput(path)))
      errors.sites = message("next.tools.errors.segmentsPanel");
  }
  if (op === "methylation/regions") {
    if (drafts.preset === "imprinted-dmrs" && filled(drafts.build) && drafts.build !== "hg38") {
      errors.preset = message("next.tools.errors.methylationImprintedBuild");
    }
    if (filled(drafts.input)) {
      const alignment = /\.(?:bam|cram)$/i.test(String(drafts.input).trim());
      if (alignment && drafts.partition_hp !== true)
        errors.partition_hp = message("next.tools.errors.methylationAlignmentNeedsHp");
      else if (!alignment && drafts.partition_hp === true)
        errors.partition_hp = message("next.tools.errors.methylationHpNeedsAlignment");
    }
  }
  return errors;
}
