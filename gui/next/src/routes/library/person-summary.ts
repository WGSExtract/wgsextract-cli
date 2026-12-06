import { active, type Job, type Progress } from "../../jobs/api.ts";
import type { GenomeFile, JobUpdate, Person } from "../../library.ts";
import { formatNumber, message, plural } from "../../locale.ts";
import { text } from "../../strings.ts";
import { buildName, copyIds, coverageDepth, fileIssue, isAlignment, isVariant, sourceFolder } from "./model.ts";
import type { QuickFix } from "./repair-plan.ts";

export type LibraryFilter = "all" | "attention" | "running";
export type LibraryView = "people" | "files";
export type SummaryTone = "ready" | "being_made" | "needs_fix" | "failed" | "neutral";

const fileKindOrder = ["CRAM", "BAM", "VCF", "gVCF", "BCF", "FASTQ", "MICROARRAY"] as const;

function canonicalFileKind(tag: string) {
  const upper = tag.trim().toUpperCase();
  if (upper === "RAW" || upper === "KIT") return "MICROARRAY";
  if (upper === "GVCF") return "gVCF";
  if (upper === "CRAM" || upper === "BAM" || upper === "VCF" || upper === "BCF" || upper === "FASTQ") return upper;
  return tag.trim() || upper;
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
      return `${formatNumber(count)} ${kind}`;
    })
    .join(" · ");
}

function buildPriority(file: GenomeFile) {
  if (isAlignment(file)) return 0;
  if (isVariant(file)) return 1;
  const upper = file.tag.toUpperCase();
  if (upper === "RAW" || upper === "KIT") return 2;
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
  if (typeof file.coverage?.mean_depth === "number" && Number.isFinite(file.coverage.mean_depth)) {
    return file.coverage.mean_depth;
  }
  if (typeof file.depth === "number" && Number.isFinite(file.depth) && file.depth > 0) {
    return file.depth;
  }
  return undefined;
}

function coverageTier(file: GenomeFile) {
  const measured = typeof file.coverage?.mean_depth === "number" && Number.isFinite(file.coverage.mean_depth);
  const alignment = isAlignment(file);
  const usable = !fileIssue(file);
  if (alignment && usable && measured) return 0;
  if (alignment && usable) return 1;
  if (alignment && measured) return 2;
  if (alignment) return 3;
  return 4;
}

export function summarizeCoverage(files: readonly GenomeFile[]) {
  const candidates = files
    .filter((file) => file.status !== "being_made" && numericDepth(file) !== undefined)
    .sort((a, b) => coverageTier(a) - coverageTier(b) || (numericDepth(b) ?? 0) - (numericDepth(a) ?? 0));
  return candidates[0] ? coverageDepth(candidates[0]) : undefined;
}

export interface PersonSummary {
  person: Person;
  fileSummary: string;
  builds: string[];
  coverage?: string;
  work?: Job;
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
  jobProgress: (job: Job) => Progress | undefined;
  progress: Record<string, JobUpdate>;
  quickFix?: QuickFix;
}

function resolveWork(person: Person, { jobs, liveWork, jobProgress, progress }: PersonSummaryContext): Job | undefined {
  const pendingFile = person.files.find((file) => file.status === "being_made" && file.job);
  const pendingJob = pendingFile?.job ? jobs.get(pendingFile.job) : undefined;
  const base = liveWork.get(person.id) ?? (pendingJob && active(pendingJob) ? pendingJob : undefined);
  if (!base) return undefined;
  const baseProgress = jobProgress(base);
  const sse = progress[base.id];
  const mergedProgress =
    sse?.fraction !== undefined || sse?.stage !== undefined
      ? {
          ...baseProgress,
          ...(sse.stage !== undefined ? { stage: sse.stage } : {}),
          ...(sse.fraction !== undefined ? { fraction: sse.fraction } : {}),
        }
      : baseProgress;
  return mergedProgress ? { ...base, progress: mergedProgress } : base;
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
  if (files.every((file) => file.tag === "FASTQ")) return { tone: "neutral", label: text.rawReads };
  const unverified = files.some(
    (file) =>
      (isAlignment(file) && file.readiness?.coordinate_sorted === undefined) ||
      Boolean(file.readiness?.variant_check_pending) ||
      file.status === "being_made"
  );
  if (unverified) return { tone: "neutral", label: text.checkBeforeUse };
  return { tone: "ready", label: text.ready };
}

export function summarizePerson(person: Person, context: PersonSummaryContext): PersonSummary {
  const fileSummary = summarizeFileTypes(person.files);
  const builds = summarizeBuilds(person.files);
  const coverage = summarizeCoverage(person.files);
  const work = resolveWork(person, context);
  const running = Boolean((work && active(work)) || person.files.some((file) => fileIsRunning(file, context.jobs)));
  const failedJob = work?.status === "failed" || work?.status === "interrupted";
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
    ...person.files.flatMap((file) => [
      file.name,
      file.tag,
      file.build ?? "",
      file.ref ?? "",
      file.kit ?? "",
      file.caller ?? "",
      sourceFolder(file),
    ]),
  ];

  return {
    person,
    fileSummary,
    builds,
    coverage,
    work,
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

function matchesQuery(haystack: string, query: string) {
  const terms = query.trim().toLocaleLowerCase().split(/\s+/).filter(Boolean);
  return terms.every((term) => haystack.includes(term));
}

export function filterPersonSummaries(rows: readonly PersonSummary[], filter: LibraryFilter, query: string) {
  return rows.filter((row) => {
    if (filter === "attention" && !row.needsAttention) return false;
    if (filter === "running" && !row.running) return false;
    return matchesQuery(row.searchText, query);
  });
}

export function fileIsRunning(file: GenomeFile, jobs: ReadonlyMap<string, Job>) {
  const jobId = file.active_job ?? (file.status === "being_made" ? file.job : undefined);
  const job = jobId ? jobs.get(jobId) : undefined;
  return Boolean(job && active(job));
}

export function filterLibraryFiles(
  files: readonly GenomeFile[],
  filter: LibraryFilter,
  query: string,
  jobs: ReadonlyMap<string, Job>,
  ownerText = ""
) {
  return files.filter((file) => {
    if (filter === "attention" && !fileIssue(file)) return false;
    if (filter === "running" && !fileIsRunning(file, jobs)) return false;
    const haystack = [
      ownerText,
      file.name,
      file.tag,
      canonicalFileKind(file.tag) === "MICROARRAY" ? "microarray kit" : "",
      buildName(file.build) ?? "",
      file.build ?? "",
      file.ref ?? "",
      file.kit ?? "",
      file.caller ?? "",
      sourceFolder(file),
    ]
      .filter(Boolean)
      .join(" ")
      .toLocaleLowerCase();
    return matchesQuery(haystack, query);
  });
}
