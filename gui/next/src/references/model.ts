import { active, type Job } from "../jobs/api.ts";
import type { GenomeFile, Person } from "../library.ts";
import { formatList } from "../locale.ts";
import type { CatalogGenome, LocalGenome } from "./api.ts";
import { referenceText as t } from "./strings.ts";

type Use = { file: GenomeFile; person: string | null };
export type NeededReference = { file: string; row?: CatalogGenome; uses: Use[] };
export type UnmatchedReference = {
  key: string;
  person: string | null;
  personRef: Pick<Person, "id" | "name"> | null;
  build: string;
  uses: Use[];
  reference?: string;
};

type CanonicalBuild = "hg19" | "hg38" | "t2t";

const FASTA_SUFFIX = /\.(?:fa|fna|fasta)(?:\.(?:gz|bgz))?$/i;
const BUILD_PREFERRED_CODES: Record<CanonicalBuild, readonly string[]> = {
  t2t: ["T2Tv20", "T2Tv20u"],
  hg38: ["hs38DH", "hs38", "hg38", "hs38d1", "GRCh38-"],
  hg19: ["hs37d5", "hg19", "hs37", "GRCh37-"],
};

function referenceBasename(value: string): string {
  const trimmed = value.trim();
  const parts = trimmed.split(/[\\/]/);
  return parts[parts.length - 1] ?? trimmed;
}

function normalizeReferenceKey(value: string): string {
  return referenceBasename(value).replace(FASTA_SUFFIX, "").toLowerCase();
}

export function canonicalBuildKey(value?: string): CanonicalBuild | "" {
  const norm = value?.trim().toLowerCase() ?? "";
  if (!norm || norm === "unknown" || norm === "none") return "";
  if (/^(?:hg19|grch37|b37|build\s*37|37)$/.test(norm)) return "hg19";
  if (/^(?:hg38|grch38|b38|build\s*38|38)$/.test(norm)) return "hg38";
  if (/^(?:t2t|chm13|chm13v2(?:\.0)?|t2t[-_\s]?chm13(?:[-_\s]?v?2(?:\.0)?)?)$/.test(norm)) return "t2t";
  return "";
}

function preferredBuildGenomes(catalog: CatalogGenome[], local: Map<string, LocalGenome>) {
  const installed = new Map<CanonicalBuild, string>();
  const byCode = new Map<string, CatalogGenome>();
  for (const row of catalog) {
    if (!byCode.has(row.code.toUpperCase())) byCode.set(row.code.toUpperCase(), row);
  }
  const isInstalled = (row: CatalogGenome) =>
    local.has(row.file) || row.status === "installed" || row.status === "unindexed";

  for (const build of ["hg19", "hg38", "t2t"] as const) {
    const preferred = BUILD_PREFERRED_CODES[build]
      .map((code) => byCode.get(code.toUpperCase()))
      .filter((row): row is CatalogGenome => Boolean(row));
    const matching = catalog.filter((row) => canonicalBuildKey(row.build) === build);
    const ordered = [...preferred, ...matching];
    const firstInstalled = ordered.find(isInstalled);
    if (firstInstalled) installed.set(build, firstInstalled.file);
  }
  return { installed };
}

export function unmatchedReferences(
  people: Person[],
  unassigned: GenomeFile[],
  needed: NeededReference[],
  catalog: CatalogGenome[] = [],
  local: Map<string, LocalGenome> = new Map()
) {
  const matched = new Set(needed.flatMap(({ uses }) => uses.map(({ file }) => file.id)));
  const { installed } = preferredBuildGenomes(catalog, local);
  const groups: UnmatchedReference[] = [];
  const owners = people.map(({ id, name, files }) => ({ id, name, files }));
  for (const owner of [...owners, { id: null, name: null, files: unassigned }]) {
    for (const file of owner.files) {
      const kind = file.tag.toLowerCase();
      if (matched.has(file.id) || !["bam", "cram", "vcf", "gvcf", "bcf"].includes(kind)) continue;
      const build = file.build && !/^(?:unknown|none)$/i.test(file.build) ? file.build : "";
      const reference = file.ref && !/^(?:unknown|none)$/i.test(file.ref) ? file.ref : undefined;
      const refCanonicalBuild = reference ? canonicalBuildKey(reference) : "";
      const effectiveCanonicalBuild = reference ? refCanonicalBuild : canonicalBuildKey(build);
      // Non-CRAM files don't require an exact CRAM MD5 match: if they report only a build
      // (or a canonical build alias) and a compatible reference for that build is already
      // installed, exempt them here without fabricating an exact catalog usage match.
      if (kind !== "cram" && effectiveCanonicalBuild && installed.has(effectiveCanonicalBuild)) continue;
      const key = JSON.stringify([owner.id, file.id]);
      const personRef = owner.id && owner.name ? { id: owner.id, name: owner.name } : null;
      groups.push({
        key,
        person: owner.name,
        personRef,
        build,
        reference,
        uses: [{ file, person: owner.name }],
      });
    }
  }
  return groups;
}

export function referenceAttempt(jobs: readonly Job[], library: string, code: string) {
  const handled = new Set(jobs.map((job) => job.rerun_of));
  return [...jobs]
    .reverse()
    .find(
      (job) =>
        job.reference_download?.library === library &&
        job.reference_download.code.toUpperCase() === code.toUpperCase() &&
        !handled.has(job.id) &&
        (active(job) || job.status === "succeeded" || Boolean(job.started))
    );
}

export function referenceCatalog(rows: CatalogGenome[]) {
  const catalog = new Map<string, CatalogGenome>();
  for (const row of rows) if (!catalog.has(row.file)) catalog.set(row.file, row);
  return catalog;
}

export function referenceUsage(
  people: Person[],
  unassigned: GenomeFile[],
  catalog: CatalogGenome[],
  local: Map<string, LocalGenome>
) {
  const known = new Map<string, string>();
  const byStem = new Map<string, string>();
  const byFile = referenceCatalog(catalog);
  for (const file of local.keys()) {
    known.set(file.toUpperCase(), file);
    const stem = normalizeReferenceKey(file);
    if (stem && !byStem.has(stem)) byStem.set(stem, file);
  }
  for (const row of catalog) {
    const codeKey = row.code.toUpperCase();
    const fileKey = row.file.toUpperCase();
    if (!known.has(codeKey)) known.set(codeKey, row.file);
    if (!known.has(fileKey)) known.set(fileKey, row.file);
    const fileStem = normalizeReferenceKey(row.file);
    const codeStem = normalizeReferenceKey(row.code);
    if (fileStem && !byStem.has(fileStem)) byStem.set(fileStem, row.file);
    if (codeStem && !byStem.has(codeStem)) byStem.set(codeStem, row.file);
  }
  function resolveRefKey(file: GenomeFile): string | undefined {
    const raw = file.ref?.trim();
    if (!raw || /^(?:unknown|none)$/i.test(raw)) return undefined;
    const upper = raw.toUpperCase();
    const baseUpper = referenceBasename(raw).toUpperCase();
    return known.get(upper) ?? known.get(baseUpper) ?? byStem.get(normalizeReferenceKey(raw));
  }

  const groups = new Map<string, NeededReference>();
  function add(files: GenomeFile[], person: string | null) {
    for (const file of files) {
      const key = resolveRefKey(file);
      if (!key) continue;
      if (!groups.has(key)) groups.set(key, { file: key, row: byFile.get(key), uses: [] });
      groups.get(key)?.uses.push({ file, person });
    }
  }
  for (const person of people) add(person.files, person.name);
  add(unassigned, null);
  const rank = ({ file, row }: NeededReference) => (local.has(file) ? 0 : row?.status === "incomplete" ? 1 : 2);
  return [...groups.values()].sort((a, b) => rank(a) - rank(b));
}

export function transferSizes(catalog: CatalogGenome[]) {
  const sizes = new Map<string, number | null>();
  for (const row of catalog) {
    const key = row.code.toUpperCase();
    const prev = sizes.get(key);
    const bytes = row.remote_bytes;
    sizes.set(
      key,
      prev !== null && bytes != null && Number.isFinite(bytes) && bytes > 0 ? Math.max(prev ?? 0, bytes) : null
    );
  }
  return sizes;
}

export function namedReference(row?: CatalogGenome) {
  return row ? (t.referenceNames[row.code] ?? row.code) : "";
}

export function referenceIndexes(row?: LocalGenome) {
  return (
    [
      row?.faiIndex && "FASTA (.fai)",
      row?.gziIndex && "BGZF (.gzi)",
      row?.dictionary && "Dictionary",
      row?.bwaIndex && "bwa",
      row?.bwaMem2Index && "bwa-mem2",
      row?.bwaMem3Index && "bwa-mem3",
    ]
      .filter(Boolean)
      .join(" · ") || t.noIndexes
  );
}

export function referenceBuild(row?: CatalogGenome) {
  const build = row?.build;
  return build ? (t.buildLabel[build] ?? build) : "";
}

export function usedBy(uses: Use[], needed: boolean) {
  const people = [...new Set(uses.map(({ person, file }) => person ?? file.name))];
  const [one] = uses;
  if (uses.length === 1 && one?.person) {
    const { person, file } = one;
    return needed ? t.neededFile(person, file.name) : t.usedFile(person, file.name);
  }
  const names = formatList(people, { style: "long" });
  return needed ? t.neededBy(names) : t.usedBy(names);
}
