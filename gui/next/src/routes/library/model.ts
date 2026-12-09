import type { Job } from "../../jobs/api.ts";
import { formatDepth } from "../../coverage/model.ts";
import { acceptsDna } from "../../guided/dna-test.ts";
import { formatList, message } from "../../locale.ts";
import { volumeName, type GenomeFile, type Person } from "../../library.ts";
import { fileLinkSlug, jobLinkSlug, personLinkSlug, routeHref } from "../../router.ts";
import { text } from "../../strings.ts";
import { compatibleFile } from "../../tools/context.ts";
import { parentPath, readGroups } from "./read-pairs.ts";

export type PersonRef = Pick<Person, "id" | "name"> | string;
export type FileRef = Pick<GenomeFile, "id" | "name"> | string;

export const personHref = (person: PersonRef) => routeHref(`people/${encodeURIComponent(personLinkSlug(person))}`);
export const guidedFileHref = (task: "convert" | "ancestry", person: PersonRef, file?: FileRef) =>
  routeHref(
    `${task}/${encodeURIComponent(personLinkSlug(person))}${file ? `/${encodeURIComponent(fileLinkSlug(file))}` : ""}`
  );
export const dnaTestHref = (person?: PersonRef) =>
  routeHref(person ? `dna-test/${encodeURIComponent(personLinkSlug(person))}` : "dna-test");
export const addHref = (person: PersonRef) => routeHref(`add/${encodeURIComponent(personLinkSlug(person))}`);
export const assignHref = (file: FileRef) => routeHref(`add/file/${encodeURIComponent(fileLinkSlug(file))}`);
export const referenceHref = (code: string) => routeHref("references/genomes", new URLSearchParams({ genome: code }));
export function toolHrefFor(
  slug: string,
  options?: {
    person?: PersonRef | null;
    file?: FileRef | null;
    personSegment?: string | null;
    fileSegment?: string | null;
    op?: string | null;
    callers?: string | null;
    receipt?: string | null;
    repair?: string | null;
  }
) {
  const segments = ["tools", slug];
  const personPart = options?.person
    ? encodeURIComponent(personLinkSlug(options.person))
    : options?.personSegment || undefined;
  const filePart = options?.file ? encodeURIComponent(fileLinkSlug(options.file)) : options?.fileSegment || undefined;
  if (personPart) {
    segments.push(personPart);
    if (filePart) segments.push(filePart);
  } else if (filePart) {
    segments.push("unassigned", filePart);
  }
  const query = new URLSearchParams();
  if (options?.op) query.set("op", options.op);
  if (options?.receipt) query.set("receipt", jobLinkSlug(options.receipt));
  if (options?.callers) query.set("callers", options.callers);
  if (options?.repair) query.set("repair", options.repair);
  return routeHref(segments.join("/"), query);
}
export function toolFileHref(slug: string, person: Person, candidates: GenomeFile[]) {
  return toolHrefFor(slug, { person, file: candidates.length === 1 ? candidates[0] : undefined });
}
export const jobFor = (file: GenomeFile, jobs: ReadonlyMap<string, Job>) =>
  file.job && file.person_sources_complete !== false ? jobs.get(file.job) : undefined;

export const isAlignment = ({ tag }: GenomeFile) => tag === "BAM" || tag === "CRAM";
export const isVariant = ({ tag }: GenomeFile) => tag === "VCF" || tag === "gVCF" || tag === "BCF";
export const isDfasta = ({ tag }: GenomeFile) => {
  const upper = tag.trim().toUpperCase();
  return upper === "DFASTA" || upper === "DFNA";
};
export const isGeneratedSubfolder = (file: GenomeFile) => Boolean(relativeFolder(file.folder));
export const isGeneratedFile = (file: GenomeFile) =>
  file.origin === "generated" || (file.origin === undefined && isGeneratedSubfolder(file));
export const fileUnverified = (file: GenomeFile) =>
  file.status !== "online_only" &&
  !isGeneratedFile(file) &&
  ((isAlignment(file) && file.readiness?.coordinate_sorted === undefined) ||
    Boolean(file.readiness?.variant_check_pending));

export function onlineOnlyReason(files: readonly GenomeFile[]) {
  const names = [...new Set(files.filter(({ status }) => status === "online_only").map(({ name }) => name))];
  return names.length ? text.makeAvailableFirst(formatList(names)) : undefined;
}

export const genomeGroups = (files: GenomeFile[]) =>
  readGroups(files, ({ tag, location, path, selection }) => {
    if (tag !== "FASTQ") return;
    const folder = parentPath(location ?? "") || parentPath(path ?? "");
    if (folder) return folder;
    if (selection) return JSON.stringify([selection.root, parentPath(selection.path)]);
  });

export function assignmentFiles(unassigned: GenomeFile[], selected?: GenomeFile) {
  if (!selected) return [];
  const group = genomeGroups(unassigned).find(({ files }) => files.includes(selected));
  return (
    group?.files.flatMap(({ selection, name, tag }) => (selection ? [{ ...selection, name, kind: tag }] : [])) ?? []
  );
}

export function referenceIssue(file: GenomeFile) {
  switch (file.readiness?.catalog_reference) {
    case "missing":
      return text.notInstalled;
    case "unindexed":
      return text.referenceUnindexed;
    case "incomplete":
      return text.referenceIncomplete;
  }
}

export function needsReferenceDownload(file: GenomeFile) {
  const status = file.readiness?.catalog_reference;
  return status === "missing" || status === "incomplete";
}

export function fileIssue(file: GenomeFile) {
  if (file.compressed_copy_id) return;
  if (isGeneratedFile(file)) return;
  if (file.readiness?.fastq_uncompressed) return message("next.files.fastqUncompressed");
  if (file.readiness?.possible_source_names?.length) return text.readySourceFiles;
  if (file.readiness?.variant_problem) return text.variantCannotUse;
  const index = file.readiness?.index;
  if (file.readiness?.coordinate_sorted === false) return text.needsSorting;
  if (index === "stale") return message("next.files.staleIndex");
  if (index === "missing") return text.needsIndex;
  if (file.readiness?.index_blocker) return text.needsFix;
  if (file.readiness?.quick_compress) return text.needsCompressedCopy;
  if (file.status === "needs_fix") return text.needsFix;
}

export function copyIds(files: GenomeFile[]) {
  return new Set(files.flatMap((file) => (file.compressed_copy_id ? [file.compressed_copy_id] : [])));
}

export function listedFileGroups(files: GenomeFile[]) {
  const copies = copyIds(files);
  const byId = new Map(files.map((file) => [file.id, file]));
  return genomeGroups(files.filter(({ id }) => !copies.has(id))).map((group) => {
    const copyId = group.files[0].compressed_copy_id;
    return { group, copy: copyId ? byId.get(copyId) : undefined };
  });
}

export function buildName(build: string | null | undefined) {
  const key = build?.toLowerCase();
  if (key === "hg38" || key === "b38") return "GRCh38";
  if (key === "hg19" || key === "hg37" || key === "b37") return "GRCh37";
  if (key === "t2t") return "T2T CHM13";
  return build;
}

export function canMakeDna(file: GenomeFile) {
  return file.status === "ready" && !file.compressed_copy_id && !fileIssue(file) && acceptsDna(file.name);
}

export function canMakeDfasta(file: GenomeFile) {
  return (
    file.status === "ready" &&
    !file.compressed_copy_id &&
    !fileIssue(file) &&
    !referenceIssue(file) &&
    compatibleFile(file, "raw/to-fasta", "input")
  );
}

export function canMakeYfull(file: GenomeFile) {
  return (
    file.status === "ready" &&
    !file.compressed_copy_id &&
    !fileIssue(file) &&
    (file.tag === "BAM" || !referenceIssue(file)) &&
    compatibleFile(file, "extract/y-mt-extract", "input")
  );
}

export function buildReference(file: GenomeFile) {
  const build = buildName(file.build);
  return [build, file.ref !== build ? file.ref : undefined].filter(Boolean).join(" · ");
}

export function relativeFolder(path: string | undefined) {
  if (!path || /^(?:[./\\]|[a-z]:)/i.test(path)) return "";
  const parts = path.split(/[/\\]/).filter(Boolean);
  return parts.some((part) => part === "." || part === "..") ? "" : parts.join("/");
}

export function sourceFolder(file: GenomeFile) {
  return (
    relativeFolder(file.selection && parentPath(file.selection.path)) ||
    relativeFolder(file.folder) ||
    (file.location ? volumeName(parentPath(file.location)) : "")
  );
}

export function fileKind(kind: string) {
  return ["BAM", "CRAM"].includes(kind)
    ? text.alignmentSource
    : kind === "RAW"
      ? text.chipSource
      : kind === "dFASTA"
        ? "dFASTA"
        : kind === "FASTQ"
          ? text.readsSource
          : kind === "unknown"
            ? text.unknown
            : text.callsSource;
}

export function fileDepth(file: GenomeFile | undefined) {
  return formatDepth(file?.depth, file?.depth_estimated);
}

export function coverageDepth(file: GenomeFile) {
  return file.coverage?.mean_depth === undefined
    ? fileDepth(file)
    : formatDepth(file.coverage.mean_depth, file.coverage.depth_method === "sampled_windows");
}

export function lineageEvidence(metrics: Record<string, unknown> | undefined, score?: string) {
  const marker = metrics?.haplogroup_marker;
  const quality = score === undefined ? undefined : metrics?.[score];
  return [
    ...(typeof marker === "string" && marker.trim() ? [text.lineageMarker(marker)] : []),
    ...(typeof quality === "number" && Number.isFinite(quality) ? [text.lineageQuality(String(quality))] : []),
  ];
}

export function derivedFiles(person: Person, inventory: GenomeFile[]) {
  const own = new Set(person.files.map(({ id }) => id));
  return inventory.filter(
    (file) => file.person_sources_complete && file.source_ids?.length && file.source_ids.every((id) => own.has(id))
  );
}
