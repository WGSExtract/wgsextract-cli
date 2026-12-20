import type { SavedResult } from "../guided/saved-results-fetch.ts";
import { isRecord } from "../json.ts";
import { formatNumber, message } from "../locale.ts";
import { extractFileOrigin } from "../routes/library/file-origin.ts";
import { formatDepth, formatPercent, type CoverageSummary } from "./model.ts";

export interface SequencingFact {
  label: string;
  value: string;
  explanation: string;
  sex?: boolean;
}
export interface SequencingGroup {
  label: string;
  facts: SequencingFact[];
}

function number(value: unknown): number | undefined {
  return typeof value === "number" && Number.isFinite(value) && value >= 0 ? value : undefined;
}
function text(value: unknown): string | undefined {
  if (typeof value !== "string") return undefined;
  const clean = value.trim();
  return clean && !/^(?:unknown|none|null|n\/a|unspecified|[.-])$/i.test(clean) ? clean : undefined;
}

/** Present stored facts only. Alignment segment counts are not unique read counts. */
export function sequencingGroups(input: {
  job?: SavedResult;
  summary?: CoverageSummary;
  reference?: string;
  depth?: number | null;
  estimated?: boolean;
}): SequencingGroup[] {
  const { job, summary } = input;
  const details = isRecord(job?.result?.details) ? job.result.details : {};
  const metrics = { ...(isRecord(details.metrics) ? details.metrics : {}), ...job?.result?.metrics };
  const health = isRecord(details.alignment_health) ? details.alignment_health : {};
  const origin = job ? extractFileOrigin(job) : undefined;
  const scoped = summary ? summary.scope !== "whole_file" : Boolean(details.region);
  const groups: SequencingGroup[] = [];
  const addGroup = (label: string, facts: SequencingFact[]) => {
    if (facts.length) groups.push({ label: message(label), facts });
  };
  const fact = (key: string, value: string | undefined, explanation: string, sex = false): SequencingFact[] =>
    value === undefined
      ? []
      : [{ label: message(key), value, explanation: message(explanation), ...(sex ? { sex } : {}) }];
  const bp = (value: number | undefined) =>
    value === undefined ? undefined : `${formatNumber(value, { maximumFractionDigits: 1 })} bp`;
  const machine = origin?.machine ?? origin?.platform;
  const length = origin?.readLength ?? summary?.read_length;
  const paired = origin?.paired ?? summary?.paired;
  addGroup("next.sequencing.platform", [
    ...fact("next.sequencing.sequencer", machine, "next.sequencing.sequencerHelp"),
    ...fact("next.sequencing.readLength", bp(length), "next.sequencing.readLengthHelp"),
    ...fact(
      "next.sequencing.layout",
      paired === undefined
        ? undefined
        : message(paired ? "next.fileOrigin.layoutPaired" : "next.fileOrigin.layoutSingle"),
      "next.sequencing.layoutHelp"
    ),
    ...fact("next.sequencing.insert", bp(origin?.insertSize), "next.sequencing.insertHelp"),
  ]);
  const count = number(metrics.reads_raw_m);
  const gbases = number(metrics.gbases_raw);
  addGroup("next.sequencing.yield", [
    ...fact(
      "next.sequencing.segments",
      count === undefined ? undefined : formatNumber(Math.round(count * 1e6)),
      "next.sequencing.segmentsHelp"
    ),
    ...fact(
      "next.sequencing.gigabases",
      gbases === undefined ? undefined : formatNumber(gbases, { maximumFractionDigits: 2 }),
      "next.sequencing.gigabasesHelp"
    ),
  ]);
  const total: unknown = Array.isArray(details.chromosomes)
    ? details.chromosomes.find((row) => isRecord(row) && row["Seq Name"] === "Total")
    : undefined;
  const breadthText = isRecord(total) ? text(total["Breadth Coverage"]) : undefined;
  const breadth =
    !scoped && breadthText && /^~?\s*\d+(?:\.\d+)?%$/.test(breadthText) ? breadthText.replace(/^~/, "≈ ") : undefined;
  const nText = isRecord(total) ? text(total["Model N Len"]) : undefined;
  const nBases = nText && /^\d+$/.test(nText) ? Number(nText) : undefined;
  const duplicate = number(metrics.duplicate_pct ?? health.duplicate_pct);
  const marked = metrics.duplicates_marked ?? health.duplicates_marked;
  const levels = number(health.quality_levels);
  const depth = summary ? summary.mean_depth : scoped ? undefined : (number(metrics.ard_mapped) ?? input.depth);
  addGroup("next.sequencing.alignment", [
    ...fact("next.coverage.reference", origin?.reference ?? text(input.reference), "next.sequencing.referenceHelp"),
    ...fact(
      "next.sequencing.nBases",
      nBases !== undefined && Number.isFinite(nBases) && nBases >= 0 ? formatNumber(nBases) : undefined,
      "next.sequencing.nBasesHelp"
    ),
    ...fact(
      "next.coverage.meanDepth",
      formatDepth(
        depth,
        summary
          ? summary.depth_method === "sampled_windows"
          : input.estimated || details.depth_method === "depth of sampled 1 kb windows / effective genome length"
      ),
      "next.sequencing.depthHelp"
    ),
    ...fact("next.sequencing.coverage", breadth, "next.sequencing.coverageHelp"),
    ...fact(
      "next.coverage.mapped",
      summary?.mapped_pct === undefined ? undefined : formatPercent(summary.mapped_pct),
      "next.sequencing.mappedHelp"
    ),
    ...fact(
      "next.sequencing.duplicates",
      marked === false
        ? message("next.sequencing.notMarked")
        : duplicate === undefined
          ? marked === true
            ? message("next.sequencing.marked")
            : undefined
          : formatPercent(duplicate),
      "next.sequencing.duplicatesHelp"
    ),
    ...fact(
      "next.sequencing.quality",
      levels === undefined || levels === 0
        ? undefined
        : message(levels <= 8 ? "next.sequencing.binned" : "next.sequencing.fullQuality", {
            count: formatNumber(levels),
          }),
      "next.sequencing.qualityHelp"
    ),
  ]);
  addGroup(
    "next.sequencing.sexGroup",
    fact(
      "next.sequencing.sex",
      scoped ? undefined : (text(summary?.sex_evidence?.value) ?? text(metrics.sex ?? details.gender)),
      "next.sequencing.sexHelp",
      true
    )
  );
  return groups;
}
