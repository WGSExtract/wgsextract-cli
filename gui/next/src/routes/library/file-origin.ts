import { localPath } from "../../guided/operations.ts";
import type { SavedResult } from "../../guided/saved-results.svelte.ts";
import { isRecord } from "../../json.ts";
import type { GenomeFile } from "../../library.ts";
import { formatNumber, message } from "../../locale.ts";
import { isAlignment, isVariant } from "./model.ts";

export type FileOriginOp = "info" | "fastq/info" | "vcf/info";
export type OriginSource = "header" | "read_name" | "sequence" | "filename";

export const fileOriginSavedOps: ReadonlySet<string> = new Set([
  "info",
  "fastq/info",
  "vcf/info",
  "info/calculate-coverage",
  "info/coverage-sample",
]);

const directInspectionOps: ReadonlySet<string> = new Set(["info", "fastq/info", "vcf/info"]);

export interface FileOriginFacts {
  jobId: string;
  op: string;
  finished?: string;
  structured: boolean;
  lab?: string;
  labSource?: OriginSource;
  machine?: string;
  machineSource?: OriginSource;
  platform?: string;
  platformSource?: OriginSource;
  aligner?: string;
  caller?: string;
  readLength?: number;
  paired?: boolean;
  insertSize?: number;
  reference?: string;
  flowcell?: string;
  runDate?: string;
  sampleId?: string;
  sampleCount?: number;
}

const PLATFORM_DISPLAY: Readonly<Record<string, string>> = {
  illumina: "Illumina",
  dnbseq: "DNBSEQ",
  bgiseq: "DNBSEQ",
  mgi: "DNBSEQ",
  pacbio: "PacBio",
  ont: "ONT",
  "oxford nanopore": "ONT",
  nanopore: "ONT",
  ultima: "Ultima",
  element: "Element",
  iontorrent: "Ion Torrent",
  complete: "Complete Genomics",
};

const PLACEHOLDERS = new Set(["", ".", "-", "none", "null", "na", "n/a", "unknown", "unspecified"]);

function cleanText(value: unknown): string | undefined {
  if (typeof value !== "string") return undefined;
  const trimmed = value.trim();
  if (!trimmed || PLACEHOLDERS.has(trimmed.toLowerCase())) return undefined;
  return trimmed;
}

function cleanReference(value: unknown): string | undefined {
  const text = cleanText(value);
  if (!text) return undefined;
  const lower = text.toLowerCase();
  if (lower.startsWith("unknown") || lower.startsWith("none:")) return undefined;
  return text;
}

function cleanNumber(value: unknown): number | undefined {
  return typeof value === "number" && Number.isFinite(value) && value > 0 ? value : undefined;
}

function cleanCount(value: unknown): number | undefined {
  return typeof value === "number" && Number.isInteger(value) && value >= 0 ? value : undefined;
}

const RECOGNIZED_CALLER_RE =
  /^(?:dragen|(?:google\s+)?deepvariant|clair3|freebayes|strelka\d*|octopus|gatk\s+(?:haplotypecaller|genotypegvcfs|mutect2|unifiedgenotyper)|sentieon\s+(?:haplotyper|dnascope|tnhaplotyper|tnscope)|parabricks\s+(?:haplotypecaller|deepvariant|mutectcaller)|bcftools\s+call|platypus|varscan\d*|lofreq|sniffles\d*|delly|manta|pbsv|cutesv|longshot|nanocaller|pepper)(?:\b|$)/i;

function cleanCaller(value: unknown): string | undefined {
  const text = cleanText(value);
  return text && RECOGNIZED_CALLER_RE.test(text) ? text : undefined;
}

function cleanSource(value: unknown): OriginSource | undefined {
  return value === "header" || value === "read_name" || value === "sequence" || value === "filename"
    ? value
    : undefined;
}

function formatPlatform(value: unknown): string | undefined {
  const text = cleanText(value);
  if (!text) return undefined;
  return PLATFORM_DISPLAY[text.toLowerCase()] ?? text;
}

function pairedFromLayout(layout: unknown): boolean | undefined {
  if (typeof layout !== "string") return undefined;
  const lower = layout.trim().toLowerCase();
  if (lower.startsWith("paired") || lower.includes("interleaved")) return true;
  if (lower === "single-end") return false;
  return undefined;
}

export function inspectOpForFile(file: Pick<GenomeFile, "tag">): FileOriginOp | undefined {
  if (isAlignment(file as GenomeFile)) return "info";
  if (file.tag === "FASTQ") return "fastq/info";
  if (isVariant(file as GenomeFile)) return "vcf/info";
  return undefined;
}

export function isInspectableFile(file: GenomeFile): boolean {
  return Boolean(inspectOpForFile(file) && file.status !== "being_made" && !file.compressed_copy_id);
}

export function canInspectFile(file: GenomeFile, installed: boolean, remote: boolean): boolean {
  return Boolean(
    installed &&
    !remote &&
    file.status === "ready" &&
    !file.compressed_copy_id &&
    file.path &&
    localPath(file.path) &&
    inspectOpForFile(file)
  );
}

export function extractFileOrigin(
  job: Pick<SavedResult, "id" | "op" | "finished" | "result">
): FileOriginFacts | undefined {
  const details = isRecord(job.result?.details) ? job.result.details : undefined;
  const metrics = isRecord(job.result?.metrics) ? job.result.metrics : undefined;
  const rawOrigin = isRecord(details?.file_origin) ? details.file_origin : undefined;
  const hasStructuredOrigin = rawOrigin !== undefined;

  // When structured `details.file_origin` is present on a receipt, treat it as
  // authoritative and never backfill omitted facts from legacy heuristics.
  const lab = cleanText(rawOrigin?.lab);
  const labSource = lab ? cleanSource(rawOrigin?.lab_source) : undefined;
  const machine = hasStructuredOrigin
    ? cleanText(rawOrigin?.machine)
    : (cleanText(details?.sequencer) ?? cleanText(metrics?.sequencer));
  const machineSource = machine ? cleanSource(rawOrigin?.machine_source) : undefined;
  const platform = hasStructuredOrigin
    ? formatPlatform(rawOrigin?.platform)
    : (formatPlatform(details?.platform) ?? formatPlatform(metrics?.platform));
  const platformSource = platform ? cleanSource(rawOrigin?.platform_source) : undefined;
  const aligner = cleanText(rawOrigin?.aligner);
  const legacyVcfSource =
    !hasStructuredOrigin && job.op === "vcf/info" && Array.isArray(details?.sources)
      ? details.sources.map(cleanCaller).find((entry): entry is string => Boolean(entry))
      : undefined;
  const caller = hasStructuredOrigin ? cleanCaller(rawOrigin?.caller) : legacyVcfSource;
  const readLength = hasStructuredOrigin
    ? cleanNumber(rawOrigin?.read_length)
    : (cleanNumber(details?.avg_read_len) ??
      cleanNumber(metrics?.avg_read_len) ??
      cleanNumber(details?.median_read_length) ??
      cleanNumber(metrics?.median_read_length));
  const paired = hasStructuredOrigin
    ? typeof rawOrigin?.paired === "boolean"
      ? rawOrigin.paired
      : undefined
    : typeof details?.is_paired === "boolean"
      ? details.is_paired
      : typeof metrics?.is_paired === "boolean"
        ? metrics.is_paired
        : pairedFromLayout(details?.layout ?? metrics?.layout);
  const insertSize = hasStructuredOrigin
    ? cleanNumber(rawOrigin?.insert_size)
    : (cleanNumber(details?.avg_insert_size) ?? cleanNumber(metrics?.avg_insert_size));
  const reference = hasStructuredOrigin
    ? (cleanReference(rawOrigin?.reference) ?? cleanReference(rawOrigin?.build))
    : (cleanReference(details?.ref_model_str) ??
      cleanReference(details?.reference_model) ??
      cleanReference(metrics?.reference_model) ??
      cleanReference(details?.reference_build));
  const flowcell = cleanText(rawOrigin?.flowcell);
  const runDate = cleanText(rawOrigin?.run_date);
  const sampleId = cleanText(rawOrigin?.sample_id);
  const sampleCount = hasStructuredOrigin
    ? cleanCount(rawOrigin?.sample_count)
    : (cleanCount(details?.sample_count) ?? (job.op === "vcf/info" ? cleanCount(metrics?.samples) : undefined));

  const hasFact = Boolean(
    lab ||
    machine ||
    platform ||
    aligner ||
    caller ||
    readLength !== undefined ||
    paired !== undefined ||
    reference ||
    flowcell ||
    runDate ||
    sampleId ||
    sampleCount !== undefined
  );
  if (!hasFact) return undefined;

  return {
    jobId: job.id,
    op: job.op,
    finished: job.finished,
    structured: Boolean(rawOrigin && Object.keys(rawOrigin).length > 0),
    ...(lab ? { lab } : {}),
    ...(labSource ? { labSource } : {}),
    ...(machine ? { machine } : {}),
    ...(machineSource ? { machineSource } : {}),
    ...(platform ? { platform } : {}),
    ...(platformSource ? { platformSource } : {}),
    ...(aligner ? { aligner } : {}),
    ...(caller ? { caller } : {}),
    ...(readLength !== undefined ? { readLength } : {}),
    ...(paired !== undefined ? { paired } : {}),
    ...(insertSize !== undefined ? { insertSize } : {}),
    ...(reference ? { reference } : {}),
    ...(flowcell ? { flowcell } : {}),
    ...(runDate ? { runDate } : {}),
    ...(sampleId ? { sampleId } : {}),
    ...(sampleCount !== undefined ? { sampleCount } : {}),
  };
}

export function pickBestOriginResult(
  jobs: readonly SavedResult[],
  preferredOp?: FileOriginOp
): FileOriginFacts | undefined {
  const candidates = jobs
    .filter(({ op, status }) => fileOriginSavedOps.has(op) && status === "succeeded")
    .flatMap((job) => {
      const facts = extractFileOrigin(job);
      return facts ? [facts] : [];
    });
  if (!candidates.length) return undefined;
  candidates.sort(
    (a, b) =>
      Number(b.structured) - Number(a.structured) ||
      Number(preferredOp ? b.op === preferredOp : directInspectionOps.has(b.op)) -
        Number(preferredOp ? a.op === preferredOp : directInspectionOps.has(a.op)) ||
      (b.finished ?? "").localeCompare(a.finished ?? "") ||
      b.jobId.localeCompare(a.jobId)
  );
  return candidates[0];
}

export function formatLabValue(lab: string, source?: OriginSource): string {
  if (source === "header") return message("next.fileOrigin.fromHeader", { value: lab });
  if (source === "read_name") return message("next.fileOrigin.fromReadName", { value: lab });
  if (source === "filename") return message("next.fileOrigin.fromFilename", { value: lab });
  return lab;
}

export function formatReadLayout(
  facts: Pick<FileOriginFacts, "readLength" | "paired" | "insertSize">
): string | undefined {
  const length =
    facts.readLength !== undefined
      ? formatNumber(Math.round(facts.readLength), { maximumFractionDigits: 0 })
      : undefined;
  const insert =
    facts.insertSize !== undefined
      ? formatNumber(Math.round(facts.insertSize), { maximumFractionDigits: 0 })
      : undefined;
  if (length && facts.paired === true && insert) {
    return message("next.fileOrigin.readsPairedInsert", { length, insert });
  }
  if (length && facts.paired === true) {
    return message("next.fileOrigin.readsPaired", { length });
  }
  if (length && facts.paired === false) {
    return message("next.fileOrigin.readsSingle", { length });
  }
  if (length) {
    return message("next.fileOrigin.readsLength", { length });
  }
  if (facts.paired === true) return message("next.fileOrigin.layoutPaired");
  if (facts.paired === false) return message("next.fileOrigin.layoutSingle");
  return undefined;
}
