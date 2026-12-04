import { active, type Job } from "../jobs/api.ts";
import type { GenomeFile, Person } from "../library.ts";
import type { CatalogGenome, LocalGenome } from "./api.ts";
import { referenceText as t } from "./strings.ts";

type Use = { file: GenomeFile; person: string | null };
export type NeededReference = { file: string; row?: CatalogGenome; uses: Use[] };

export function referenceAttempt(jobs: readonly Job[], library: string, code: string) {
  const handled = new Set(jobs.map((job) => job.rerun_of));
  return [...jobs].reverse().find((job) => job.reference_download?.library === library &&
    job.reference_download.code.toUpperCase() === code.toUpperCase() && !handled.has(job.id) &&
    (active(job) || job.status === "succeeded" || Boolean(job.started)));
}

export function referenceCatalog(rows: CatalogGenome[]) {
  const catalog = new Map<string, CatalogGenome>();
  for (const row of rows) if (!catalog.has(row.file)) catalog.set(row.file, row);
  return catalog;
}

export function referenceUsage(people: Person[], unassigned: GenomeFile[], catalog: CatalogGenome[], local: Map<string, LocalGenome>) {
  const known = new Map<string, string>();
  const byFile = referenceCatalog(catalog);
  for (const row of catalog) {
    known.set(row.code.toUpperCase(), row.file);
    known.set(row.file.toUpperCase(), row.file);
  }
  for (const file of local.keys()) known.set(file.toUpperCase(), file);
  const groups = new Map<string, NeededReference>();
  function add(files: GenomeFile[], person: string | null) {
    for (const file of files) {
      if (!file.ref) continue;
      const key = known.get(file.ref.toUpperCase());
      if (!key) continue;
      if (!groups.has(key)) groups.set(key, { file: key, row: byFile.get(key), uses: [] });
      groups.get(key)?.uses.push({ file, person });
    }
  }
  for (const person of people) add(person.files, person.name);
  add(unassigned, null);
  const rank = ({ file, row }: NeededReference) => local.has(file) ? 0 : row?.status === "incomplete" ? 1 : 2;
  return [...groups.values()].sort((a, b) => rank(a) - rank(b));
}

export function transferSizes(catalog: CatalogGenome[]) {
  const sizes = new Map<string, number | null>();
  for (const row of catalog) {
    const key = row.code.toUpperCase();
    const prev = sizes.get(key);
    const bytes = row.remote_bytes;
    sizes.set(key, prev !== null && bytes != null && Number.isFinite(bytes) && bytes > 0
      ? Math.max(prev ?? 0, bytes) : null);
  }
  return sizes;
}

export function namedReference(row?: CatalogGenome) {
  return row ? t.referenceNames[row.code] ?? row.code : "";
}

export function referenceBuild(row?: CatalogGenome) {
  const build = row?.build;
  return build ? t.buildLabel[build] ?? build : "";
}

export function usedBy(uses: Use[], needed: boolean) {
  const people = [...new Set(uses.map(({ person, file }) => person ?? file.name))];
  const [one] = uses;
  if (uses.length === 1 && one.person) {
    const { person, file } = one;
    return needed ? t.neededFile(person, file.name) : t.usedFile(person, file.name);
  }
  const names = new Intl.ListFormat(undefined, { style: "long" }).format(people);
  return needed ? t.neededBy(names) : t.usedBy(names);
}
