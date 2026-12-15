import { formatNumber, message } from "../locale.ts";
import type { SexEvidence } from "../sample-sex.ts";

export interface CoverageChromosome {
  name: string;
  depth?: number;
  breadth_pct?: number;
}

export interface CoverageSummary {
  job_id: string;
  scope: "whole_file" | "region" | "targets";
  region?: string;
  sampled: boolean;
  depth_method?: "read_counts" | "sampled_windows";
  breadth_method?: "exact" | "sampled_windows";
  n_gaps_excluded?: boolean;
  mean_depth?: number;
  mapped_pct?: number;
  read_length?: number;
  paired?: boolean;
  sex_evidence?: SexEvidence;
  chromosomes: CoverageChromosome[];
}

export interface CoverageBands {
  n_gaps_excluded: boolean;
  rows: { name: string; fractions: number[] }[];
}

export interface CoverageOutcome {
  summary: CoverageSummary;
  bands?: CoverageBands;
  bands_unavailable?: boolean;
}

export function isCoverageOp(op: string) {
  return op === "info/calculate-coverage" || op === "info/coverage-sample";
}

export function validDepth(depth: number | null | undefined): depth is number {
  return typeof depth === "number" && Number.isFinite(depth) && depth >= 0;
}

export function formatDepth(depth?: number | null, estimated = false) {
  if (!validDepth(depth)) return undefined;
  const shown =
    depth > 0 && depth < 0.1 ? `<${formatNumber(0.1)}×` : `${formatNumber(depth, { maximumFractionDigits: 1 })}×`;
  return estimated ? `≈ ${shown}` : shown;
}

export function formatPercent(percent: number, estimated = false) {
  const shown = formatNumber(percent / 100, { style: "percent", maximumFractionDigits: 2 });
  return estimated ? `≈ ${shown}` : shown;
}

export function measuredChromosomes(rows: readonly CoverageChromosome[]) {
  return rows.filter((row): row is CoverageChromosome & { depth: number } => validDepth(row.depth));
}

export function chromosomeDepthScale(rows: readonly CoverageChromosome[]) {
  const measured = measuredChromosomes(rows);
  const isMitochondrial = ({ name }: CoverageChromosome) => /^(?:chr)?mt?$/i.test(name);
  const mitochondrial = measured.filter(isMitochondrial);
  const nuclear = measured.filter((row) => !isMitochondrial(row));
  const positive = nuclear
    .map(({ depth }) => depth)
    .filter((depth) => depth > 0)
    .sort((a, b) => a - b);
  const max = positive.at(-1) ?? 0;
  // Leave headroom above typical coverage, but don't let a few contigs set the scale.
  const upperQuartile = (positive.length >= 4 ? positive[Math.floor((positive.length - 1) * 0.75)] : undefined) ?? max;
  const ceiling = Math.min(max, 2 * upperQuartile);
  return {
    ceiling,
    mitochondrial,
    nuclear: nuclear.map((row) => ({
      ...row,
      clipped: row.depth > ceiling,
      fraction: ceiling ? Math.min(1, row.depth / ceiling) : 0,
    })),
  };
}

export function coverageState(depth?: number | null, estimated = false) {
  return !validDepth(depth)
    ? message("next.coverage.notMeasured")
    : estimated
      ? message("next.coverage.sampled")
      : message("next.coverage.measured");
}

export function gapLabel(excluded: boolean | undefined) {
  return message(
    excluded === undefined ? "next.coverage.nUnknown" : excluded ? "next.coverage.nExcluded" : "next.coverage.nIncluded"
  );
}
