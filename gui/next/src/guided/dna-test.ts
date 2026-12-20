import type { Draft } from "../tools/schema.ts";
import type { Job } from "../jobs/api.ts";
import type { GenomeFile, TerminalJobStatus } from "../library.ts";
import { message } from "../locale.ts";
import {
  AADR_FILES_PER_PANEL,
  AADR_SAMPLE_ID_PATTERN,
  aadrSampleIdError,
  filterEnabledFormats,
  formatDisplayName,
  hasAadrFormat,
  microarrayFormatSpecs,
  microarrayOutputPreview,
  microarrayResourceError,
  normalizeFormatKey,
  presetSelection,
  recommendedMicroarrayFormats,
  unavailableFormats,
  type FormatPreset,
  type MicroarrayFormatId,
  type MicroarrayOutputPreview,
} from "./microarray-formats.ts";
import { localPath, type Parameters } from "./operations.ts";

export {
  AADR_FILES_PER_PANEL,
  AADR_SAMPLE_ID_PATTERN,
  aadrSampleIdError,
  filterEnabledFormats,
  formatDisplayName,
  hasAadrFormat,
  microarrayFormatSpecs,
  microarrayOutputPreview,
  microarrayResourceError,
  normalizeFormatKey,
  presetSelection,
  recommendedMicroarrayFormats,
  unavailableFormats,
  type FormatPreset,
  type MicroarrayFormatId,
  type MicroarrayOutputPreview,
};

/**
 * Stable revision string of succeeded reference-modifying jobs, matching
 * `References.svelte`'s filter (excluding read-only `ref/status`, `ref/list`,
 * `data/status`, and `data/list` probes).
 */
export function referenceResourceRevision(jobs: readonly Pick<Job, "id" | "op" | "status">[]): string {
  return jobs
    .filter((job) => job.status === "succeeded" && /^(?:ref|data)\/(?!status$|list$)/.test(job.op))
    .map(({ id }) => id)
    .sort()
    .join(",");
}

export type AadrInstallOutcome =
  { kind: "succeeded" } | { kind: "status"; message: string } | { kind: "error"; message: string };

export function aadrInstallOutcome(terminal: TerminalJobStatus): AadrInstallOutcome {
  switch (terminal) {
    case "succeeded":
      return { kind: "succeeded" };
    case "cancelled":
      return { kind: "status", message: message("next.ui.guided.dnaTest.aadr-2m-install-cancelled") };
    case "interrupted":
      return { kind: "error", message: message("next.ui.guided.dnaTest.aadr-2m-install-interrupted") };
    case "failed":
      return { kind: "error", message: message("next.ui.guided.dnaTest.aadr-2m-install-failed") };
  }
}

export interface DnaOptions {
  input: string;
  selected: string[];
  strand: "" | "keep" | "no-call";
  quality?: number | null;
  depth?: number | null;
  reasons: boolean;
  sample: string;
  reference?: string;
  aadrSampleId?: string;
  aadrSex?: "" | "U" | "M" | "F";
  aadr2mInstalled?: boolean;
}

export type DnaExportOptions = Omit<DnaOptions, "input" | "aadr2mInstalled"> & { advanced?: Record<string, Draft> };
export const defaultDnaOptions: DnaExportOptions = {
  selected: [...recommendedMicroarrayFormats],
  strand: "",
  reasons: false,
  sample: "",
  reference: "",
  aadrSampleId: "",
  aadrSex: "",
};
export type DnaAttempt = { id: string; params: Parameters; options: DnaExportOptions };
export type DnaSubmission = { options: DnaExportOptions } & (
  | ({ state: "pending" | "uncertain" | "checking" | "resend" } & DnaAttempt)
  | { state: "submitted"; id: string; terminal?: TerminalJobStatus }
  | { state: "rejected"; pathNotAllowed: boolean; field?: string; path?: string }
);

export const isVcf = (path: string) => /\.(?:vcf(?:\.(?:gz|bgz))?|bcf)$/i.test(path.trim());
export const isCfasta = (path: string) => /\.(?:cfa|bfa)(?:\.(?:gz|bgz))?$/i.test(path.trim());
export const acceptsDna = (path: string) => isVcf(path) || isCfasta(path) || /\.(?:bam|cram)$/i.test(path.trim());
export const dnaSourcePath = (file: GenomeFile) => file.location ?? file.path;

export function dnaRequest(options: DnaOptions): Parameters | undefined {
  const { input, selected, strand, quality, depth, reasons, sample, reference, aadrSampleId, aadrSex } = options;
  const formats = filterEnabledFormats(selected, { aadr2mInstalled: options.aadr2mInstalled === true });
  if (!formats.length || !localPath(input) || !acceptsDna(input)) return;
  if (reference?.trim() && !localPath(reference)) return;
  if ([quality, depth].some((value) => value != null && (!Number.isSafeInteger(value) || value < 0))) return;
  const params: Parameters = {
    input: input.trim(),
    formats: formats.join(","),
    call_reasons: reasons,
  };
  if (strand) params.strand_ambiguous = strand;
  if (!isCfasta(input)) {
    if (quality != null) params.min_gq = quality;
    if (depth != null) params.min_dp = depth;
  }
  if (reference?.trim()) params.ref = reference.trim();
  if (sample.trim() && isVcf(input)) params.sample = sample.trim();
  if (hasAadrFormat(formats)) {
    if (aadrSampleIdError(aadrSampleId)) return;
    if (aadrSampleId?.trim()) params.aadr_sample_id = aadrSampleId.trim();
    if (aadrSex) params.aadr_sex = aadrSex;
  }
  return params;
}
