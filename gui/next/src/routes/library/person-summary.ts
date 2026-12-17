import { matchesKeywordQuery, sortTableRows, type SortColumn, type TableSort } from "../../components/table-sort.ts";
import { validDepth } from "../../coverage/model.ts";
import { active, type Job, type Progress } from "../../jobs/api.ts";
import { jobTitle } from "../../jobs/details.ts";
import { activeInputPaths } from "../../jobs/rail.ts";
import { pathKey } from "../../jobs/subjects.ts";
import type { GenomeFile, JobUpdate, Person } from "../../library.ts";
import { formatNumber, message, plural } from "../../locale.ts";
import { text } from "../../strings.ts";
import {
  buildName,
  copyIds,
  coverageDepth,
  fileIssue,
  fileUnverified,
  isAlignment,
  isVariant,
  sourceFolder,
} from "./model.ts";
import type { QuickFix } from "./repair-plan.ts";

export type LibraryFilter = "all" | "attention" | "running";
export type LibraryView = "people" | "files";
export type PersonSortColumn = "person" | "files" | "build" | "coverage" | "state";
export type SummaryTone = "ready" | "being_made" | "needs_fix" | "failed" | "neutral";

const fileKindOrder = ["CRAM", "BAM", "VCF", "gVCF", "BCF", "FASTQ", "dFASTA", "hFASTA", "MICROARRAY"] as const;

function canonicalFileKind(tag: string) {
  const upper = tag.trim().toUpperCase();
  if (upper === "RAW" || upper === "KIT") return "MICROARRAY";
  if (upper === "DFASTA" || upper === "DFNA") return "dFASTA";
  if (upper === "HFASTA" || upper === "HFNA") return "hFASTA";
  if (upper === "GVCF") return "gVCF";
  if (upper === "UNKNOWN") return "UNKNOWN";
  if (upper === "CRAM" || upper === "BAM" || upper === "VCF" || upper === "BCF" || upper === "FASTQ") return upper;
  return tag.trim() || upper;
}

export function countListedFiles(files: readonly GenomeFile[]) {
  const copies = copyIds([...files]);
  let total = 0;
  for (const file of files) {
    if (!copies.has(file.id)) total += 1;
  }
  return total;
}

export function summarizeFileTypes(files: readonly GenomeFile[]) {
  const copies = copyIds([...files]);
  const counts = new Map<string, number>();
  for (const file of files) {
    if (copies.has(file.id)) continue;
    const kind = canonicalFileKind(file.tag);
    counts.set(kind, (counts.get(kind) ?? 0) + 1);
  }
  const ordered = [
    ...fileKindOrder.filter((kind) => counts.has(kind)),
    ...[...counts.keys()]
      .filter((kind) => !(fileKindOrder as readonly string[]).includes(kind))
      .sort((a, b) => a.localeCompare(b)),
  ];
  return ordered
    .map((kind) => {
      const count = counts.get(kind) ?? 0;
      if (kind === "MICROARRAY") {
        return plural(
          { one: "next.library.summary.microarray.one", other: "next.library.summary.microarray.other" },
          count
        );
      }
      if (kind === "UNKNOWN") return `${formatNumber(count)} ${text.unknown}`;
      return `${formatNumber(count)} ${kind}`;
    })
    .join(" · ");
}

function buildPriority(file: GenomeFile) {
  if (isAlignment(file)) return 0;
  if (isVariant(file)) return 1;
  const upper = file.tag.toUpperCase();
  if (
    upper === "RAW" ||
    upper === "KIT" ||
    upper === "DFASTA" ||
    upper === "DFNA" ||
    upper === "HFASTA" ||
    upper === "HFNA"
  )
    return 2;
  return 3;
}

export function summarizeBuilds(files: readonly GenomeFile[]) {
  const seen = new Set<string>();
  const builds: string[] = [];
  const ranked = [...files].sort((a, b) => buildPriority(a) - buildPriority(b));
  for (const file of ranked) {
    const label = buildName(file.build)?.trim();
    if (!label || seen.has(label)) continue;
    seen.add(label);
    builds.push(label);
  }
  return builds;
}

function numericDepth(file: GenomeFile) {
  if (validDepth(file.coverage?.mean_depth)) return file.coverage.mean_depth;
  if (validDepth(file.depth) && (isAlignment(file) || file.depth > 0)) return file.depth;
  return undefined;
}

function coverageTier(file: GenomeFile) {
  const measured = validDepth(file.coverage?.mean_depth);
  const alignment = isAlignment(file);
  const usable = !fileIssue(file);
  if (alignment && usable && measured) return 0;
  if (alignment && usable) return 1;
  if (alignment && measured) return 2;
  if (alignment) return 3;
  return 4;
}

function primaryCoverageFile(files: readonly GenomeFile[]) {
  const candidates = files
    .filter((file) => file.status !== "being_made" && file.status !== "online_only" && numericDepth(file) !== undefined)
    .sort((a, b) => coverageTier(a) - coverageTier(b) || (numericDepth(b) ?? 0) - (numericDepth(a) ?? 0));
  return candidates[0];
}

export function summarizeCoverage(files: readonly GenomeFile[]) {
  const chosen = primaryCoverageFile(files);
  return chosen ? coverageDepth(chosen) : undefined;
}

export function summarizeCoverageDepth(files: readonly GenomeFile[]) {
  const chosen = primaryCoverageFile(files);
  return chosen ? numericDepth(chosen) : undefined;
}

export interface PersonSummary {
  person: Person;
  fileCount: number;
  fileSummary: string;
  builds: string[];
  coverage?: string;
  coverageDepth?: number;
  work?: Job;
  attentionJob?: Job;
  running: boolean;
  failedJob: boolean;
  fixes: GenomeFile[];
  quickFixCount: number;
  needsAttention: boolean;
  statusTone: SummaryTone;
  statusLabel: string;
  searchText: string;
}

export interface PersonSummaryContext {
  jobs: ReadonlyMap<string, Job>;
  liveWork: ReadonlyMap<string, Job>;
  attentionWork?: ReadonlyMap<string, Job>;
  activePaths?: ReadonlySet<string>;
  jobProgress: (job: Job) => Progress | undefined;
  progress: Record<string, JobUpdate>;
  quickFix?: QuickFix;
}

function hasProgressFields(update: JobUpdate | undefined): update is Progress {
  return Boolean(update && Object.values(update).some((value) => value !== undefined));
}

export function resolveJobProgress(
  job: Job,
  jobProgress: (job: Job) => Progress | undefined,
  progress: Record<string, JobUpdate>
): Progress | undefined {
  const sse = progress[job.id];
  return hasProgressFields(sse) ? sse : jobProgress(job);
}

function resolveWork(person: Person, { jobs, liveWork, jobProgress, progress }: PersonSummaryContext): Job | undefined {
  const fromRail = liveWork.get(person.id);
  const pendingFile = person.files.find((file) => file.status === "being_made" && file.job);
  const pendingJob = pendingFile?.job ? jobs.get(pendingFile.job) : undefined;
  const base = fromRail && active(fromRail) ? fromRail : pendingJob && active(pendingJob) ? pendingJob : undefined;
  if (!base) return undefined;
  const liveProgress = resolveJobProgress(base, jobProgress, progress);
  return liveProgress ? { ...base, progress: liveProgress } : base;
}

function resolveAttentionJob(person: Person, { liveWork, attentionWork }: PersonSummaryContext): Job | undefined {
  if (attentionWork) return attentionWork.get(person.id);
  const fallback = liveWork.get(person.id);
  return fallback && (fallback.status === "failed" || fallback.status === "interrupted") ? fallback : undefined;
}

function personStatus(options: {
  files: readonly GenomeFile[];
  fixes: readonly GenomeFile[];
  work?: Job;
  running: boolean;
  failedJob: boolean;
}): { tone: SummaryTone; label: string } {
  const { files, fixes, work, running, failedJob } = options;
  if (fixes.length > 0) {
    return {
      tone: "needs_fix",
      label: plural(
        { one: "next.library.summary.issues.one", other: "next.library.summary.issues.other" },
        fixes.length
      ),
    };
  }
  if (failedJob) return { tone: "failed", label: message("next.library.summary.jobAttention") };
  if (running) return { tone: "being_made", label: work?.status === "queued" ? text.queued : text.running };
  if (files.length === 0) return { tone: "neutral", label: message("next.library.summary.noFiles") };
  if (files.every((file) => file.status === "online_only")) return { tone: "neutral", label: text.onlineOnly };
  if (files.every((file) => file.tag === "FASTQ")) return { tone: "neutral", label: text.rawReads };
  const unverified = files.some((file) => fileUnverified(file) || file.status === "being_made");
  if (unverified) return { tone: "neutral", label: text.checkBeforeUse };
  return { tone: "ready", label: text.ready };
}

function ownerSearchText(person: Person) {
  return [person.name, person.relationship, person.note].filter(Boolean).join(" ");
}

function fileSearchTokens(file: GenomeFile) {
  return [
    file.name,
    file.tag,
    canonicalFileKind(file.tag) === "MICROARRAY" ? "microarray kit" : "",
    buildName(file.build) ?? "",
    file.build ?? "",
    file.ref ?? "",
    file.kit ?? "",
    file.caller ?? "",
    file.status === "online_only" ? text.onlineOnly : "",
    sourceFolder(file),
  ];
}

function jobSearchTokens(person: Person, job: Job) {
  const inputPaths = job.inputs?.paths ?? [];
  const inputKeys = new Set(inputPaths.map(pathKey));
  const inputFiles = inputKeys.size
    ? person.files.filter((file) => {
        const filePath = file.path ?? file.location;
        return Boolean(filePath && inputKeys.has(pathKey(filePath)));
      })
    : [];
  return [jobTitle(job, person.name), ...inputPaths, ...inputFiles.flatMap(fileSearchTokens)];
}

export function summarizePerson(person: Person, context: PersonSummaryContext): PersonSummary {
  const fileCount = countListedFiles(person.files);
  const fileSummary = summarizeFileTypes(person.files);
  const builds = summarizeBuilds(person.files);
  const coverageFile = primaryCoverageFile(person.files);
  const coverage = coverageFile ? coverageDepth(coverageFile) : undefined;
  const coverageNumeric = coverageFile ? numericDepth(coverageFile) : undefined;
  const work = resolveWork(person, context);
  const attentionJob = resolveAttentionJob(person, context);
  const runningPaths = context.activePaths ?? activeInputPaths(context.jobs.values());
  const running = Boolean(work || person.files.some((file) => fileIsRunning(file, context.jobs, runningPaths)));
  const failedJob = Boolean(attentionJob);
  const fixes = person.files.filter(fileIssue);
  const quickFixCount = context.quickFix && !context.quickFix.busy ? context.quickFix.count(person.id) : 0;
  const needsAttention = failedJob || fixes.length > 0;
  const { tone: statusTone, label: statusLabel } = personStatus({
    files: person.files,
    fixes,
    work,
    running,
    failedJob,
  });

  const searchTokens = [
    person.name,
    person.relationship,
    person.note,
    fileSummary,
    ...builds,
    coverage,
    statusLabel,
    failedJob ? message("next.library.summary.jobAttention") : "",
    ...(work ? jobSearchTokens(person, work) : []),
    ...(attentionJob ? jobSearchTokens(person, attentionJob) : []),
    ...person.files.flatMap(fileSearchTokens),
  ];

  return {
    person,
    fileCount,
    fileSummary,
    builds,
    coverage,
    coverageDepth: coverageNumeric,
    work,
    attentionJob,
    running,
    failedJob,
    fixes,
    quickFixCount,
    needsAttention,
    statusTone,
    statusLabel,
    searchText: searchTokens.filter(Boolean).join(" ").toLocaleLowerCase(),
  };
}

const personSortColumns: readonly SortColumn<PersonSummary, PersonSortColumn>[] = [
  { id: "person", label: "person", value: (row) => row.person.name },
  {
    id: "files",
    label: "files",
    value: (row) => (row.fileCount > 0 ? row.fileCount : null),
    tieBreak: (row) => row.person.name,
  },
  {
    id: "build",
    label: "build",
    value: (row) => (row.builds.length ? row.builds.join(" · ") : null),
    tieBreak: (row) => row.person.name,
  },
  { id: "coverage", label: "coverage", value: (row) => row.coverageDepth ?? null, tieBreak: (row) => row.person.name },
  { id: "state", label: "state", value: (row) => row.statusLabel, tieBreak: (row) => row.person.name },
];

export function sortPersonSummaries(
  rows: readonly PersonSummary[],
  sort: TableSort<PersonSortColumn> | null,
  locale?: string
): PersonSummary[] {
  return sortTableRows(rows, personSortColumns, sort, locale);
}

export function filterPersonSummaries(rows: readonly PersonSummary[], filter: LibraryFilter, query: string) {
  return rows.filter((row) => {
    if (filter === "attention" && !row.needsAttention) return false;
    if (filter === "running" && !row.running) return false;
    return matchesKeywordQuery([row.searchText], query);
  });
}

export function fileIsRunning(
  file: GenomeFile,
  jobs: ReadonlyMap<string, Job>,
  runningPaths: ReadonlySet<string> = activeInputPaths(jobs.values())
) {
  for (const jobId of [file.active_job, file.status === "being_made" ? file.job : undefined]) {
    const job = jobId ? jobs.get(jobId) : undefined;
    if (job && active(job)) return true;
  }
  const filePath = file.path ?? file.location;
  return Boolean(filePath && runningPaths.has(pathKey(filePath)));
}

export function filterLibraryFiles(
  files: readonly GenomeFile[],
  filter: LibraryFilter,
  query: string,
  jobs: ReadonlyMap<string, Job>,
  ownerText = "",
  runningPaths?: ReadonlySet<string>
) {
  const paths = filter === "running" ? (runningPaths ?? activeInputPaths(jobs.values())) : undefined;
  return files.filter((file) => {
    if (filter === "attention" && !fileIssue(file)) return false;
    if (filter === "running" && !fileIsRunning(file, jobs, paths)) return false;
    return matchesKeywordQuery([ownerText, ...fileSearchTokens(file)], query);
  });
}

export interface LibraryFileGroup {
  summary: PersonSummary;
  files: GenomeFile[];
}

export function filterLibraryFileGroups(
  summaries: readonly PersonSummary[],
  filter: LibraryFilter,
  query: string,
  jobs: ReadonlyMap<string, Job>,
  runningPaths?: ReadonlySet<string>
): LibraryFileGroup[] {
  const paths = filter === "running" ? (runningPaths ?? activeInputPaths(jobs.values())) : undefined;
  return summaries.flatMap((summary) => {
    const ownerText = ownerSearchText(summary.person);
    const matching = filterLibraryFiles(summary.person.files, filter, query, jobs, ownerText, paths);
    if (matching.length) return [{ summary, files: matching }];
    const keepEmptyPerson = !query.trim() && filter === "all" && summary.person.files.length === 0;
    if (keepEmptyPerson) return [{ summary, files: [] }];
    const groupJob = filter === "attention" ? summary.attentionJob : filter === "running" ? summary.work : undefined;
    if (!groupJob) return [];
    const jobStatus =
      filter === "attention"
        ? message("next.library.summary.jobAttention")
        : groupJob.status === "queued"
          ? text.queued
          : text.running;
    return matchesKeywordQuery([ownerText, jobStatus, ...jobSearchTokens(summary.person, groupJob)], query)
      ? [{ summary, files: [] }]
      : [];
  });
}
