import { ancestryRows, lineageOptions, percent } from "../../guided/ancestry.ts";
import { localPath } from "../../guided/operations.ts";
import { outputName, type ResultLookup, type SavedResult } from "../../guided/saved-results.svelte.ts";
import { active, userJobs, type Job } from "../../jobs/api.ts";
import { jobTitle } from "../../jobs/details.ts";
import { pathKey } from "../../jobs/subjects.ts";
import { isRecord } from "../../json.ts";
import type { GenomeFile } from "../../library.ts";
import { formatNumber, message } from "../../locale.ts";
import { text } from "../../strings.ts";
import type glossary from "../learn/content/glossary.json";
import type { Params } from "../../tools/schema.ts";
import { extractFileOrigin, formatLabValue } from "./file-origin.ts";
import { extractMicroarrayStatsSummary } from "./microarray-stats.ts";
import { buildName, fileIssue, lineageEvidence, onlineOnlyReason } from "./model.ts";

export type GlossaryTerm = keyof typeof glossary;
export type FastqcRole = "r1" | "r2";
export type QualityCardKind = "fastqc" | "vcf" | "dfasta" | "hfasta";

export interface FormatBadge {
  label: string;
  term?: GlossaryTerm;
}

export function fileFormatBadge(tag: string): FormatBadge {
  const upper = tag.trim().toUpperCase();
  if (upper === "BAM") return { label: "BAM", term: "bam" };
  if (upper === "CRAM") return { label: "CRAM", term: "cram" };
  if (upper === "FASTQ") return { label: "FASTQ", term: "fastq" };
  if (upper === "VCF") return { label: "VCF", term: "vcf" };
  if (upper === "GVCF") return { label: "gVCF", term: "gvcf" };
  if (upper === "BCF") return { label: "BCF", term: "vcf" };
  if (upper === "RAW") return { label: "MICROARRAY", term: "kit" };
  if (upper === "DFASTA" || upper === "DFNA") return { label: "dFASTA", term: "fasta" };
  if (upper === "HFASTA" || upper === "HFNA") return { label: "hFASTA", term: "fasta" };
  if (upper === "POD5") return { label: "POD5", term: "pod5" };
  if (upper === "UNKNOWN") return { label: text.unknown };
  return { label: tag };
}

function nonNegativeInt(value: unknown): number | undefined {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0 ? value : undefined;
}

function positiveFloat(value: unknown): number | undefined {
  return typeof value === "number" && Number.isFinite(value) && value > 0 ? value : undefined;
}

function nonNegativeFloat(value: unknown): number | undefined {
  return typeof value === "number" && Number.isFinite(value) && value >= 0 ? value : undefined;
}

function nonEmptyText(value: unknown): string | undefined {
  return typeof value === "string" && value.trim() ? value.trim() : undefined;
}

function hasHtmlOutput(job: Pick<SavedResult, "result">): boolean {
  return Boolean(
    job.result?.outputs?.some((output) => /\.html?$/i.test(output.path) || Boolean(output.role?.includes("html")))
  );
}

export interface FastqcSummary {
  totalSequences?: number;
  pass?: number;
  warn?: number;
  fail?: number;
  hasReport: boolean;
}

/** Determine whether `filePath` was the primary input (`r1`) or paired read 2 (`r2`)
 *  from the saved FastQC receipt's own input roles and parameters — never from
 *  current library pairing (which may have changed after unlisting or moving a mate). */
export function resolveFastqcRole(job: Pick<SavedResult, "params" | "result">, filePath?: string): FastqcRole {
  const targetKey = filePath?.trim() ? pathKey(filePath.trim()) : undefined;
  if (!targetKey) return "r1";
  const matches = (candidate: unknown) =>
    typeof candidate === "string" && Boolean(candidate.trim()) && pathKey(candidate.trim()) === targetKey;

  const resultInputs = Array.isArray(job.result?.inputs) ? job.result.inputs : [];
  for (const entry of resultInputs) {
    if (matches(entry.path) || matches(entry.canonical_path)) {
      if (entry.role === "fastq_r2" || entry.role === "r2") return "r2";
      if (entry.role === "input" || entry.role === "fastq_r1" || entry.role === "r1") return "r1";
    }
  }

  const params = job.params ?? job.result?.provenance?.params;
  if (params) {
    const primaryParam = params.input ?? params.r1;
    const r2Param = params.r2;
    if (matches(r2Param) && !matches(primaryParam)) return "r2";
    if (matches(primaryParam)) return "r1";
  }

  const hasExplicitR2Input = resultInputs.some((entry) => entry.role === "fastq_r2" || entry.role === "r2");
  if (hasExplicitR2Input && resultInputs.length >= 2) {
    const second = resultInputs[1];
    if (second && (matches(second.path) || matches(second.canonical_path))) return "r2";
  }
  return "r1";
}

export function extractFastqcSummary(job: Pick<SavedResult, "params" | "result">, filePath?: string): FastqcSummary {
  const metrics = isRecord(job.result?.metrics) ? job.result.metrics : undefined;
  const role = resolveFastqcRole(job, filePath);
  const useR2 = role === "r2";
  const totalSequences = nonNegativeInt(useR2 ? metrics?.r2_total_sequences : metrics?.total_sequences);
  const pass = nonNegativeInt(useR2 ? metrics?.r2_modules_pass : metrics?.modules_pass);
  const warn = nonNegativeInt(useR2 ? metrics?.r2_modules_warn : metrics?.modules_warn);
  const fail = nonNegativeInt(useR2 ? metrics?.r2_modules_fail : metrics?.modules_fail);
  return {
    ...(totalSequences !== undefined ? { totalSequences } : {}),
    ...(pass !== undefined ? { pass } : {}),
    ...(warn !== undefined ? { warn } : {}),
    ...(fail !== undefined ? { fail } : {}),
    hasReport: hasHtmlOutput(job),
  };
}

/** Whether a FileQualityCard can launch its one-click check. For a recognized FASTQ pair,
 *  BOTH members must be ready with usable local paths so a being_made or unusable mate is
 *  never submitted or silently dropped into single-end QC. */
export function canLaunchQualityCard(input: {
  kind: QualityCardKind;
  file: GenomeFile;
  inputFile: GenomeFile;
  mate?: GenomeFile;
  installed: boolean;
  remote: boolean;
}): boolean {
  const { kind, file, inputFile, mate, installed, remote } = input;
  if (!installed || remote) return false;
  const members = kind === "fastqc" && mate ? [inputFile, mate] : [inputFile];
  if (onlineOnlyReason(members)) return false;
  if (file.status !== "ready" || inputFile.status !== "ready" || fileIssue(inputFile)) return false;
  if (!inputFile.path || !localPath(inputFile.path)) return false;
  if (kind === "fastqc" && mate) {
    if (mate.status !== "ready" || fileIssue(mate) || !mate.path || !localPath(mate.path)) return false;
  }
  return true;
}

/** Extra launch parameters for a FileQualityCard's one-click run.
 *  hFASTA cards request detailed inspection so single-contig N-count (`unread_bases`) is populated. */
export function qualityCardExtraParams(kind: QualityCardKind, mate?: GenomeFile): Params | undefined {
  if (kind === "fastqc" && mate?.path && localPath(mate.path)) return { r2: mate.path };
  if (kind === "hfasta") return { detailed: true };
  return undefined;
}

export interface VcfQcSummary {
  samples?: number;
  variants?: number;
  snps?: number;
  indels?: number;
  tstv?: number;
  hasReport: boolean;
}

export function extractVcfQcSummary(job: Pick<SavedResult, "result">): VcfQcSummary {
  const metrics = isRecord(job.result?.metrics) ? job.result.metrics : undefined;
  const samples = nonNegativeInt(metrics?.samples);
  const variants = nonNegativeInt(metrics?.records) ?? nonNegativeInt(metrics?.variants);
  const snps = nonNegativeInt(metrics?.snps);
  const indels = nonNegativeInt(metrics?.indels);
  const tstv = nonNegativeFloat(metrics?.tstv) ?? nonNegativeFloat(metrics?.ti_tv) ?? nonNegativeFloat(metrics?.ts_tv);
  return {
    ...(samples !== undefined ? { samples } : {}),
    ...(variants !== undefined ? { variants } : {}),
    ...(snps !== undefined ? { snps } : {}),
    ...(indels !== undefined ? { indels } : {}),
    ...(tstv !== undefined ? { tstv } : {}),
    hasReport: hasHtmlOutput(job),
  };
}

export interface DfastaInfoSummary {
  build?: string;
  contigs?: number;
  totalBases?: number;
  calledBases?: number;
  unreadBases?: number;
  hetSnvs?: number;
  homDels?: number;
  insertions?: number;
  sex?: string;
  indexState?: string;
  integrityIssues?: number;
  hasReport: boolean;
}

export function extractDfastaInfoSummary(job: Pick<SavedResult, "result">): DfastaInfoSummary {
  const metrics = isRecord(job.result?.metrics) ? job.result.metrics : undefined;
  const details = isRecord(job.result?.details) ? job.result.details : undefined;
  const rawBuild = nonEmptyText(metrics?.build) ?? nonEmptyText(details?.build);
  const build = rawBuild ? (buildName(rawBuild) ?? rawBuild) : undefined;
  const contigs = nonNegativeInt(metrics?.contig_count);
  const totalBases = nonNegativeInt(metrics?.total_bases);
  const calledBases = nonNegativeInt(metrics?.called_bases);
  const unreadBases = nonNegativeInt(metrics?.unread_bases);
  const hetSnvs = nonNegativeInt(metrics?.het_snvs);
  const homDels = nonNegativeInt(metrics?.hom_dels);
  const insertions = nonNegativeInt(metrics?.insertions);
  const sex = nonEmptyText(metrics?.inferred_sex) ?? nonEmptyText(details?.inferred_sex);
  const indexState = nonEmptyText(metrics?.index_state) ?? nonEmptyText(details?.index_state);
  const integrityIssues = nonNegativeInt(metrics?.integrity_issues);
  return {
    ...(build ? { build } : {}),
    ...(contigs !== undefined ? { contigs } : {}),
    ...(totalBases !== undefined ? { totalBases } : {}),
    ...(calledBases !== undefined ? { calledBases } : {}),
    ...(unreadBases !== undefined ? { unreadBases } : {}),
    ...(hetSnvs !== undefined ? { hetSnvs } : {}),
    ...(homDels !== undefined ? { homDels } : {}),
    ...(insertions !== undefined ? { insertions } : {}),
    ...(sex ? { sex } : {}),
    ...(indexState ? { indexState } : {}),
    ...(integrityIssues !== undefined ? { integrityIssues } : {}),
    hasReport: hasHtmlOutput(job),
  };
}

export function dedupeSavedResults(lookups: readonly ResultLookup[]): SavedResult[] {
  const byId = new Map<string, SavedResult>();
  for (const lookup of lookups) {
    if (lookup.state !== "ready") continue;
    for (const job of lookup.jobs) {
      if (!byId.has(job.id)) byId.set(job.id, job);
    }
  }
  return [...byId.values()].sort((a, b) => (b.finished ?? "").localeCompare(a.finished ?? ""));
}

export function latestSavedJobForOp(jobs: readonly SavedResult[], op: string): SavedResult | undefined {
  let best: SavedResult | undefined;
  for (const job of jobs) {
    if (job.op !== op || job.status !== "succeeded") continue;
    if (!best || (job.finished ?? "").localeCompare(best.finished ?? "") > 0) best = job;
  }
  return best;
}

/** Match active and lineage-linked jobs for this file. Completed `succeeded` jobs are
 *  NEVER attributed by path alone (a replaced file at the same path must not inherit an
 *  old unverified receipt); completed results require verified library lineage or
 *  fingerprint-verified `/v1/jobs?source=` lookup. */
export function matchFileJobs(
  jobs: Iterable<Job>,
  related: readonly GenomeFile[],
  inventory: readonly GenomeFile[]
): Job[] {
  const targetIds = new Set(related.map((item) => item.id));
  const lineageJobIds = new Set<string>();
  const provisionalActiveJobIds = new Set<string>();
  const targetPathKeys = new Set<string>();

  for (const item of related) {
    if (item.job) lineageJobIds.add(item.job);
    if (item.active_job) provisionalActiveJobIds.add(item.active_job);
    if (item.coverage?.job_id) lineageJobIds.add(item.coverage.job_id);
    if (item.path) targetPathKeys.add(pathKey(item.path));
    if (item.location) targetPathKeys.add(pathKey(item.location));
  }
  for (const candidate of inventory) {
    if (
      candidate.job &&
      candidate.person_sources_complete !== false &&
      candidate.source_ids?.some((id) => targetIds.has(id))
    ) {
      lineageJobIds.add(candidate.job);
    }
  }

  const matched: Job[] = [];
  for (const job of userJobs(jobs)) {
    const byLineage = lineageJobIds.has(job.id);
    if (job.status === "succeeded") {
      if (byLineage) matched.push(job);
      continue;
    }
    const byActive = active(job) && provisionalActiveJobIds.has(job.id);
    const byPath =
      targetPathKeys.size > 0 && Boolean(job.inputs?.paths.some((path) => path && targetPathKeys.has(pathKey(path))));
    if (byLineage || byActive || byPath) matched.push(job);
  }
  return matched.sort((left, right) => {
    const activeDiff = Number(active(right)) - Number(active(left));
    if (activeDiff !== 0) return activeDiff;
    return (right.finished ?? right.created).localeCompare(left.finished ?? left.created);
  });
}

export function savedResultTitle(job: Pick<Job, "op" | "reference_download" | "recipe_selector">): string {
  return jobTitle(job);
}

export function savedResultSnippet(
  job: SavedResult,
  filePath?: string
): { value: string; evidence?: string; isY?: boolean } | undefined {
  const metrics = isRecord(job.result?.metrics) ? job.result.metrics : undefined;
  const lineage = lineageOptions.find(({ op }) => op === job.op);
  if (lineage && typeof metrics?.haplogroup === "string" && metrics.haplogroup.trim()) {
    return {
      value: metrics.haplogroup.trim(),
      evidence: lineageEvidence(metrics, lineage.key === "mt" ? lineage.score : undefined).join(" · ") || undefined,
      isY: lineage.key === "y",
    };
  }
  if (job.op === "ancestry/admixture" && metrics) {
    const shares = ancestryRows(metrics, 7)
      .filter(({ share }) => share > 0)
      .slice(0, 3);
    if (shares.length) {
      return { value: shares.map(({ label, share }) => `${label} ${percent.format(share)}`).join(" · ") };
    }
  }
  if (job.op === "microarray/identify") {
    const summary = extractMicroarrayStatsSummary(job);
    const parts = [
      summary.chip,
      summary.markers !== undefined
        ? `${formatNumber(summary.markers)} ${message("next.microarrayStats.markers").toLowerCase()}`
        : undefined,
      summary.callRate !== undefined
        ? formatNumber(summary.callRate, { style: "percent", maximumFractionDigits: 1 })
        : undefined,
    ].filter(Boolean);
    if (parts.length) return { value: parts.join(" · ") };
  }
  if (job.op === "qc/coverage") {
    const depth = positiveFloat(metrics?.mean_depth);
    if (depth !== undefined) {
      return { value: `${formatNumber(depth, { maximumFractionDigits: 1 })}×` };
    }
  }
  if (job.op === "qc/fastqc") {
    const summary = extractFastqcSummary(job, filePath);
    const parts = [
      summary.totalSequences !== undefined
        ? `${formatNumber(summary.totalSequences)} ${message("next.fileDetail.fastqQcReads").toLowerCase()}`
        : undefined,
      summary.pass !== undefined && summary.warn !== undefined && summary.fail !== undefined
        ? message("next.fileDetail.fastqQcModulesValue", {
            pass: formatNumber(summary.pass),
            warn: formatNumber(summary.warn),
            fail: formatNumber(summary.fail),
          })
        : undefined,
    ].filter(Boolean);
    if (parts.length) return { value: parts.join(" · ") };
  }
  if (job.op === "qc/vcf") {
    const summary = extractVcfQcSummary(job);
    const parts = [
      summary.variants !== undefined
        ? `${formatNumber(summary.variants)} ${message("next.fileDetail.vcfQcVariants").toLowerCase()}`
        : undefined,
      summary.snps !== undefined ? `${formatNumber(summary.snps)} ${message("next.fileDetail.vcfQcSnps")}` : undefined,
    ].filter(Boolean);
    if (parts.length) return { value: parts.join(" · ") };
  }
  if (job.op === "inspect") {
    const origin = extractFileOrigin(job);
    if (origin) {
      const parts = [
        origin.lab ? formatLabValue(origin.lab, origin.labSource) : undefined,
        origin.machine,
        origin.aligner ?? origin.caller,
      ].filter(Boolean);
      if (parts.length) return { value: parts.join(" · ") };
    }
    const summary = extractDfastaInfoSummary(job);
    const parts = [
      summary.build,
      summary.contigs !== undefined
        ? `${formatNumber(summary.contigs)} ${message("next.fileDetail.dfastaContigs").toLowerCase()}`
        : undefined,
      summary.sex,
    ].filter(Boolean);
    if (parts.length) return { value: parts.join(" · ") };
  }
  const outputs = (job.result?.outputs ?? []).map(({ path }) => outputName(path)).filter(Boolean);
  if (outputs.length) return { value: outputs.join(", ") };
  return undefined;
}
