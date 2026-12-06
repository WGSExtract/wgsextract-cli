import { active, type Job } from "../jobs/api.ts";
import type { CatalogGenome, Inventory, LocalGenome } from "./api.ts";
import { namedReference, referenceBuild, referenceCatalog, transferSizes, type NeededReference } from "./model.ts";
import { referenceText as t } from "./strings.ts";

export type GenomeRowState = "downloading" | "installed" | "unindexed" | "incomplete" | "missing" | "unknown";
export type GenomeFilter = "all" | "installed" | "needed" | "not-installed";

export type GenomeRow = {
  file: string;
  code: string;
  name: string;
  build: string;
  description: string;
  catalog?: CatalogGenome;
  local?: LocalGenome;
  needed?: NeededReference;
  activeJob?: Job;
  state: GenomeRowState;
  diskBytes?: number;
  downloadBytes?: number | null;
  supportedDownload: boolean;
  requested: boolean;
};

const featuredCodes = ["T2Tv20", "hs38DH", "hg38", "hg19", "hs37"];

export function activeGenomeDownloads(jobs: readonly Job[], library?: string): Map<string, Job> {
  const byCode = new Map<string, Job>();
  if (!library) return byCode;
  for (const job of jobs) {
    if (!active(job) || job.lane !== "download") continue;
    const download = job.reference_download;
    if (download && download.library === library) {
      byCode.set(download.code.toUpperCase(), job);
    }
  }
  return byCode;
}

export function buildGenomeRows(
  inventory: Inventory,
  needed: readonly NeededReference[],
  jobs: readonly Job[],
  requested: string | null
): GenomeRow[] {
  const byFile = referenceCatalog(inventory.listing.genomes);
  const localByFile = new Map(inventory.status.genomes.map((row) => [row.name, row]));
  const neededByFile = new Map(needed.map((entry) => [entry.file, entry]));
  const estimates = transferSizes(inventory.listing.genomes);
  const unsupported = new Set(
    inventory.listing.genomes
      .filter((row) => row.url && !/^https?:\/\//i.test(row.url))
      .map((row) => row.code.toUpperCase())
  );
  const activeByCode = activeGenomeDownloads(jobs, inventory.status.referenceLibrary.path);
  const requestedUpper = requested?.toUpperCase();

  const allFiles = new Set<string>([...localByFile.keys(), ...byFile.keys()]);
  const rows: GenomeRow[] = [];

  for (const file of allFiles) {
    const catalog = byFile.get(file);
    const local = localByFile.get(file);
    const need = neededByFile.get(file);
    const code = catalog?.code ?? file;
    const codeUpper = code.toUpperCase();
    const activeJob = catalog ? activeByCode.get(codeUpper) : undefined;
    const indexed = local?.faiIndex && (!/\.(?:gz|bgz)$/i.test(file) || local.gziIndex);
    const state: GenomeRowState = activeJob
      ? "downloading"
      : local
        ? indexed
          ? "installed"
          : "unindexed"
        : (catalog?.status ?? "unknown");
    const name = namedReference(catalog) || file;
    const build = referenceBuild(catalog) || (local && !catalog ? t.custom : "");
    const description = catalog ? (t.referenceUses[catalog.code] ?? catalog.description ?? "") : "";
    const diskBytes = local?.sizeBytes ?? (catalog && catalog.size_bytes > 0 ? catalog.size_bytes : undefined);
    const downloadBytes = catalog ? (estimates.get(codeUpper) ?? null) : null;
    const isRequested =
      requestedUpper !== undefined && (codeUpper === requestedUpper || file.toUpperCase() === requestedUpper);

    rows.push({
      file,
      code,
      name,
      build,
      description,
      catalog,
      local,
      needed: need,
      activeJob,
      state,
      diskBytes,
      downloadBytes,
      supportedDownload: catalog ? !unsupported.has(codeUpper) : false,
      requested: isRequested,
    });
  }

  return rows.sort(compareGenomeRows);
}

function rowRank(row: GenomeRow): number {
  if (row.requested) return 0;
  if (row.state === "downloading") return 1;
  if (row.needed && row.state !== "installed") return 2;
  if (row.local?.configured) return 3;
  if (row.state === "installed" || row.state === "unindexed" || row.state === "incomplete") return 4;
  const featured = featuredCodes.indexOf(row.code);
  return featured >= 0 ? 5 + featured : 20;
}

function compareGenomeRows(a: GenomeRow, b: GenomeRow): number {
  const rankDiff = rowRank(a) - rowRank(b);
  if (rankDiff !== 0) return rankDiff;
  if (Boolean(a.needed) !== Boolean(b.needed)) return a.needed ? -1 : 1;
  return a.name.localeCompare(b.name, "en", { sensitivity: "base" });
}

export function isInstalledGenome(row: GenomeRow): boolean {
  return row.state === "installed" || row.state === "unindexed" || row.state === "incomplete";
}

export function filterGenomeRows(rows: readonly GenomeRow[], filter: GenomeFilter, query: string): GenomeRow[] {
  const term = query.trim().toLocaleLowerCase();
  return rows.filter((row) => {
    if (filter === "installed" && !isInstalledGenome(row) && row.state !== "downloading") return false;
    if (filter === "needed" && !row.needed) return false;
    if (filter === "not-installed" && (isInstalledGenome(row) || row.state === "downloading")) return false;
    if (!term) return true;
    const haystack = [
      row.name,
      row.code,
      row.file,
      row.build,
      row.description,
      row.catalog?.tag,
      row.catalog?.source,
      ...(row.needed?.uses.flatMap(({ person, file }) => [person ?? "", file.name]) ?? []),
    ]
      .filter(Boolean)
      .join(" ")
      .toLocaleLowerCase();
    return haystack.includes(term);
  });
}
