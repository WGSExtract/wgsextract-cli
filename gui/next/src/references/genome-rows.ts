import { matchesKeywordQuery, sortTableRows, type SortColumn, type TableSort } from "../components/table-sort.ts";
import { active, type Job } from "../jobs/api.ts";
import { jobsText as j, statusLabel } from "../jobs/text.ts";
import type { CatalogGenome, Inventory, LocalGenome } from "./api.ts";
import { namedReference, referenceBuild, referenceCatalog, transferSizes, type NeededReference } from "./model.ts";
import { referenceText as t } from "./strings.ts";

export type GenomeRowState = "downloading" | "installed" | "unindexed" | "incomplete" | "missing" | "unknown";
export type GenomeFilter = "all" | "installed" | "needed" | "not-installed";
export type GenomeSortColumn = "name" | "size" | "state";

export type GenomeRow = {
  file: string;
  code: string;
  name: string;
  build: string;
  summary: string;
  catalogDescription: string;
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
      .filter((row) => row.url && !/^(?:https?|ftp):\/\//i.test(row.url))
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
    const summary = catalog ? (t.referenceUses[catalog.code] ?? "") : "";
    const catalogDescription = catalog?.description && catalog.description !== summary ? catalog.description : "";
    const description = summary || catalogDescription;
    const hasLocalGenome = Boolean(local) || state === "installed" || state === "unindexed" || state === "incomplete";
    const diskBytes =
      local?.sizeBytes ?? (hasLocalGenome && catalog && catalog.size_bytes > 0 ? catalog.size_bytes : undefined);
    const downloadBytes = catalog ? (estimates.get(codeUpper) ?? null) : null;
    const isRequested =
      requestedUpper !== undefined && (codeUpper === requestedUpper || file.toUpperCase() === requestedUpper);

    rows.push({
      file,
      code,
      name,
      build,
      summary,
      catalogDescription,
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
  if (featured >= 0) return 5 + featured;
  if (row.catalog?.build === "hg18") return 21;
  return 20;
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

export function genomeStateLabel(row: GenomeRow): string {
  if (row.activeJob) {
    return row.activeJob.cancel_requested ? j.stopping : statusLabel[row.activeJob.status];
  }
  return t.status[row.state === "downloading" ? "missing" : row.state];
}

const genomeSortColumns: readonly SortColumn<GenomeRow, GenomeSortColumn>[] = [
  { id: "name", label: "name", value: (row) => row.name },
  {
    id: "size",
    label: "size",
    value: (row) => row.diskBytes || row.downloadBytes || null,
    tieBreak: (row) => row.name,
  },
  { id: "state", label: "state", value: genomeStateLabel, tieBreak: (row) => row.name },
];

export function sortGenomeRows(
  rows: readonly GenomeRow[],
  sort: TableSort<GenomeSortColumn> | null,
  locale?: string
): GenomeRow[] {
  return sortTableRows(rows, genomeSortColumns, sort, locale);
}

export function filterGenomeRows(rows: readonly GenomeRow[], filter: GenomeFilter, query: string): GenomeRow[] {
  return rows.filter((row) => {
    if (filter === "installed" && !isInstalledGenome(row) && row.state !== "downloading") return false;
    if (filter === "needed" && !row.needed) return false;
    if (filter === "not-installed" && (isInstalledGenome(row) || row.state === "downloading")) return false;
    return matchesKeywordQuery(
      [
        row.name,
        row.code,
        row.file,
        row.build,
        row.build.replace(/Build 36/g, "NCBI36").replace(/Build (37|38)/g, "GRCh$1"),
        row.summary,
        row.catalogDescription,
        row.description,
        genomeStateLabel(row),
        row.catalog?.tag,
        row.catalog?.source,
        ...(row.needed?.uses.flatMap(({ person, file }) => [person ?? "", file.name]) ?? []),
      ],
      query
    );
  });
}
