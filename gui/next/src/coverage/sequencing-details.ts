import type { SavedResult } from "../guided/saved-results-fetch.ts";
import { isRecord } from "../json.ts";
import { formatNumber, message } from "../locale.ts";
import type glossary from "../routes/learn/content/glossary.json";
import { extractFileOrigin } from "../routes/library/file-origin.ts";
import { formatDepth, formatPercent, type CoverageSummary } from "./model.ts";

export interface SequencingFact {
  label: string;
  value: string;
  explanation?: string;
  term?: keyof typeof glossary;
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
  originJob?: SavedResult;
  showSex?: boolean;
  showReference?: boolean;
  summary?: CoverageSummary;
  reference?: string;
  depth?: number | null;
  estimated?: boolean;
}): SequencingGroup[] {
  const { job, summary } = input;
  const details = isRecord(job?.result?.details) ? job.result.details : {};
  const metrics = { ...(isRecord(details.metrics) ? details.metrics : {}), ...job?.result?.metrics };
  const health = isRecord(details.alignment_health) ? details.alignment_health : {};
  const originJob = input.originJob ?? job;
  const origin = originJob ? extractFileOrigin(originJob) : undefined;
  const scoped = summary ? summary.scope !== "whole_file" : Boolean(details.region);
  const groups: SequencingGroup[] = [];
  const addGroup = (label: string, facts: SequencingFact[]) => {
    if (facts.length) groups.push({ label: message(label), facts });
  };
  const fact = (
    key: string,
    value: string | undefined,
    explanation?: string,
    sex = false,
    term?: keyof typeof glossary
  ): SequencingFact[] =>
    value === undefined
      ? []
      : [
          {
            label: message(key),
            value,
            ...(explanation ? { explanation: message(explanation), term: term ?? "reads" } : term ? { term } : {}),
            ...(sex ? { sex } : {}),
          },
        ];
  const bp = (value: number | undefined) =>
    value === undefined ? undefined : `${formatNumber(value, { maximumFractionDigits: 1 })} bp`;
  const machine = origin?.machine;
  const length = origin?.readLength ?? summary?.read_length;
  const paired = origin?.paired ?? summary?.paired;
  addGroup("next.sequencing.platform", [
    ...fact("next.sequencing.sequencer", machine, "next.sequencing.sequencerHelp"),
    ...fact("next.fileOrigin.platform", origin?.platform),
    ...fact("next.sequencing.readLength", bp(length)),
    ...fact(
      "next.sequencing.layout",
      paired === undefined
        ? undefined
        : message(paired ? "next.fileOrigin.layoutPaired" : "next.fileOrigin.layoutSingle")
    ),
    ...fact("next.sequencing.insert", paired === false ? undefined : bp(origin?.insertSize)),
  ]);
  const sampledReceipt = details.depth_method === "depth of sampled 1 kb windows / effective genome length";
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
      gbases === undefined
        ? undefined
        : `${sampledReceipt ? "≈ " : ""}${formatNumber(gbases, { maximumFractionDigits: 2 })}`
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
  const receiptDepth = number(metrics.ard_mapped);
  const depth = summary ? summary.mean_depth : scoped ? undefined : (receiptDepth ?? input.depth);
  const estimated = summary
    ? summary.depth_method === "sampled_windows"
    : receiptDepth !== undefined
      ? sampledReceipt
      : input.estimated;
  addGroup("next.sequencing.alignment", [
    ...fact(
      "next.coverage.reference",
      input.showReference === false ? undefined : (origin?.reference ?? text(input.reference)),
      undefined,
      false,
      "reference"
    ),
    ...fact(
      "next.sequencing.nBases",
      nBases !== undefined && Number.isFinite(nBases) && nBases >= 0 ? formatNumber(nBases) : undefined,
      "next.sequencing.nBasesHelp",
      false,
      "reference"
    ),
    ...fact("next.coverage.meanDepth", formatDepth(depth, estimated), undefined, false, "depth"),
    ...fact("next.sequencing.coverage", breadth),
    ...fact(
      "next.coverage.mapped",
      summary?.mapped_pct === undefined ? undefined : formatPercent(summary.mapped_pct),
      undefined,
      false,
      "mapped"
    ),
    ...fact(
      "next.sequencing.duplicates",
      marked === false
        ? message("next.sequencing.notMarked")
        : duplicate === undefined
          ? marked === true
            ? message("next.sequencing.marked")
            : undefined
          : `≈ ${formatPercent(duplicate)}`,
      "next.sequencing.duplicatesHelp",
      false,
      "duplicate"
    ),
    ...fact(
      "next.sequencing.quality",
      levels === undefined || levels === 0
        ? undefined
        : message(levels <= 8 ? "next.sequencing.binned" : "next.sequencing.fullQuality", {
            count: formatNumber(levels),
          }),
      "next.sequencing.qualityHelp",
      false,
      "phred"
    ),
  ]);
  addGroup(
    "next.sequencing.sexGroup",
    fact(
      "next.sequencing.sex",
      scoped || input.showSex === false
        ? undefined
        : summary
          ? text(summary.sex_evidence?.value)
          : receiptSex(metrics, details),
      "next.sequencing.sexHelp",
      true
    )
  );
  return groups;
}

/** Match the receipt evidence constraints before displaying a fallback estimate. */
function receiptSex(metrics: Record<string, unknown>, details: Record<string, unknown>): string | undefined {
  const version = number(details.sex_inference_version);
  const sex = text(metrics.sex);
  const confidence = metrics.sex_confidence;
  if (
    version === undefined ||
    !Number.isInteger(version) ||
    version < 7 ||
    (confidence !== "high" && confidence !== "medium") ||
    (sex !== "Male" && sex !== "Female")
  )
    return undefined;
  const call = details.sex_call;
  if (Array.isArray(call) && (call[0] !== sex || call[2] !== confidence)) return undefined;
  const method: unknown =
    typeof metrics.sex_method === "string" ? metrics.sex_method : Array.isArray(call) ? call[1] : undefined;
  if (
    typeof method === "string" &&
    (!method.trim() ||
      method.trim().length > 255 ||
      /\p{C}/u.test(method) ||
      method.trim() === "non-PAR measurement unavailable")
  )
    return undefined;
  return sex;
}
