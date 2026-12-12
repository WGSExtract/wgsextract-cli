import type { GenomeFile, Person } from "./library.ts";
import { historicYResultNotice, type YResultJob } from "./sample-sex.ts";
import { text } from "./strings.ts";

export type LineageSummary =
  | { value: string; note?: string; metrics?: Record<string, unknown>; notice?: never }
  | { notice: string; href: string; value?: never };

export function preferredLineage<T extends { job: YResultJob; file?: GenomeFile }>(
  entries: Iterable<T>,
  person?: Person,
  checking = false
) {
  let fallback: T | undefined;
  for (const entry of entries) {
    const { job, file } = entry;
    const call = job.result?.metrics?.haplogroup;
    if (typeof call !== "string" || !call.trim()) continue;
    if (!historicYResultNotice(job, person, file)) return entry;
    fallback ??= entry;
  }
  return checking ? undefined : fallback;
}

export function yHaplogroupDisplay(value: string) {
  const match = /^([^()]+?\*)\s*\(x([^)]+)\)$/.exec(value.trim());
  const haplogroup = match?.[1];
  const exclusions = match?.[2]?.split(",").map((part) => part.trim());
  const complete = Boolean(
    haplogroup && exclusions?.length && exclusions.every((branch) => branch && !/…|\.{3}/.test(branch))
  );
  const basal = /^(?:BT|CT|A)\*?$/i.test(haplogroup ?? value.trim());
  return {
    label:
      haplogroup && exclusions && complete && value.length > 56
        ? plural({ one: "next.shell.yExclusions.one", other: "next.shell.yExclusions.other" }, exclusions.length, {
            haplogroup,
          })
        : value,
    exclusions: haplogroup && exclusions && complete && value.length > 56 ? exclusions : undefined,
    basal,
  };
}

const asCount = (value: unknown) =>
  typeof value === "number" && Number.isSafeInteger(value) && value >= 0 ? value : undefined;

export function yMarkerEvidence(metrics?: Record<string, unknown>) {
  const pathDerived = asCount(metrics?.path_derived_markers);
  const pathAncestral = asCount(metrics?.path_ancestral_markers);
  const terminalDerived = asCount(metrics?.terminal_derived_markers);
  const terminalAncestral = asCount(metrics?.terminal_ancestral_markers);

  let summary: string;
  if (pathDerived !== undefined) {
    const support = text.yPathDerived(
      pathDerived,
      formatNumber(pathDerived),
      pathAncestral === undefined ? undefined : formatNumber(pathAncestral)
    );
    summary =
      terminalDerived === undefined ? `${support}.` : text.yPathAndBranch(support, formatNumber(terminalDerived));
  } else {
    summary = [
      pathAncestral === undefined ? undefined : text.yPathAncestral(formatNumber(pathAncestral)),
      terminalDerived === undefined
        ? undefined
        : text.yFinalBranchDerived(terminalDerived, formatNumber(terminalDerived)),
    ]
      .filter(Boolean)
      .join(" ");
  }

  return {
    summary,
    terminalAncestral:
      terminalAncestral === undefined ? undefined : text.yFinalBranchAncestral(formatNumber(terminalAncestral)),
    few: pathDerived !== undefined && pathDerived < 20,
    conflict:
      pathDerived !== undefined &&
      pathAncestral !== undefined &&
      pathAncestral > 0 &&
      pathAncestral / (pathDerived + pathAncestral) > 0.1,
  };
}

export function yQcDetails(metrics?: Record<string, unknown>) {
  const scores = [
    [metrics?.qc1_score, text.yQc1],
    [metrics?.qc2_score, text.yQc2],
    [metrics?.qc3_score, text.yQc3],
  ] as const;
  return scores.flatMap(([score, label]) =>
    typeof score === "number" && Number.isFinite(score) && score >= 0 && score <= 1
      ? [label(formatNumber(score, { maximumSignificantDigits: 17 }))]
      : []
  );
}
import { formatNumber, plural } from "./locale.ts";
