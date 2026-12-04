import { active, type Job } from "../../jobs/api.ts";
import { acceptsDna } from "../../guided/dna-test.ts";
import type { GenomeFile, Person } from "../../library.ts";
import { text } from "../../strings.ts";

export const personHref = (id: string) => `#person/${encodeURIComponent(id)}`;
export const guidedFileHref = (task: "convert" | "ancestry", person: string, file?: string) =>
  `#${task}/${encodeURIComponent(person)}${file ? `/${encodeURIComponent(file)}` : ""}`;
export const addHref = (id: string) => `#add/${encodeURIComponent(id)}`;
export const assignHref = (id: string) => `#add/file/${encodeURIComponent(id)}`;
export const referenceHref = (code: string) => `#references?genome=${encodeURIComponent(code)}`;
export const jobFor = (file: GenomeFile, jobs: ReadonlyMap<string, Job>) =>
  file.job && file.person_sources_complete !== false ? jobs.get(file.job) : undefined;

export function referenceIssue(file: GenomeFile) {
  switch (file.readiness?.catalog_reference) {
    case "missing": return text.notInstalled;
    case "unindexed": return text.referenceUnindexed;
    case "incomplete": return text.referenceIncomplete;
  }
}

export function needsReferenceDownload(file: GenomeFile) {
  const status = file.readiness?.catalog_reference;
  return status === "missing" || status === "incomplete";
}

export function fileIssue(file: GenomeFile) {
  const index = file.readiness?.index === "missing";
  const reference = referenceIssue(file);
  if (file.readiness?.coordinate_sorted === false) return text.needsSorting;
  if (index && reference) return text.needsIndexReference;
  if (index) return text.needsIndex;
  if (reference) return text.needsReference;
  if (file.status === "needs_fix") return text.needsFix;
}

export function buildName(build: string | null | undefined) {
  const key = build?.toLowerCase();
  if (key === "hg38" || key === "b38") return "GRCh38";
  if (key === "hg19" || key === "hg37" || key === "b37") return "GRCh37";
  if (key === "t2t") return "T2T CHM13";
  return build;
}

export function canMakeDna(file: GenomeFile) {
  return file.status === "ready" && !fileIssue(file) && acceptsDna(file.name);
}

export function personJob(person: Person, jobs: ReadonlyMap<string, Job>) {
  for (const file of person.files) {
    const job = jobFor(file, jobs);
    if (job && active(job)) return job;
  }
}

export function derivedFiles(person: Person, inventory: GenomeFile[]) {
  const own = new Set(person.files.map(({ id }) => id));
  return inventory.filter((file) => file.person_sources_complete && file.source_ids?.length
    && file.source_ids.every((id) => own.has(id)));
}

export function jobTitle(job: Job) {
  switch (job.op) {
    case "realign": return text.realignJob;
    case "align": return text.alignJob;
    case "microarray": return text.makeDna;
    case "bam/index": case "vcf/index": return text.indexJob;
    case "ref/library": return text.referenceJob;
    default: return job.op;
  }
}
