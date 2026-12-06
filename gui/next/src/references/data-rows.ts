import { matchesKeywordQuery, sortTableRows, type SortColumn, type TableSort } from "../components/table-sort.ts";
import { active, type Job } from "../jobs/api.ts";
import { jobsText as j, statusLabel } from "../jobs/text.ts";
import type { Inventory, ResourceID, ResourceState, VepInventory } from "./api.ts";
import { resourceText } from "./resource-text.ts";
import { referenceText as t } from "./strings.ts";

export type DataFilter = "all" | "installed" | "not-installed" | "viewer";
export type DataRowState = "downloading" | "installed" | "unindexed" | "update" | "missing";
export type DataSortColumn = "name" | "build" | "state";

export type DataBuildState = {
  buildKey: string;
  buildLabel: string;
  state: ResourceState;
};

export type DataRow =
  | {
      kind: "bootstrap";
      id: "bootstrap";
      name: string;
      source: string;
      build: string;
      detail: string;
      viewer: false;
      state: "installed" | "update" | "missing";
      activeJob?: Job;
    }
  | {
      kind: "managed";
      id: string;
      resourceId: ResourceID;
      name: string;
      source: string;
      build: string;
      scope: "build" | "shared" | "multi";
      buildKey?: string;
      builds: DataBuildState[];
      scopeNote?: string;
      viewer: boolean;
      state: DataRowState;
      activeJob?: Job;
    }
  | {
      kind: "ancestry";
      id: "ancestry";
      name: string;
      source: string;
      build: string;
      viewer: false;
      state: "downloading" | "installed" | "missing";
      activeJob?: Job;
    }
  | {
      kind: "vep";
      id: "vep";
      name: string;
      source: string;
      build: string;
      cache: VepInventory;
      manageable: boolean;
      viewer: false;
      state: "downloading" | ResourceState;
      activeJob?: Job;
    }
  | {
      kind: "annotation";
      id: string;
      name: string;
      source: string;
      build: string;
      builds: DataBuildState[];
      viewer: boolean;
      state: ResourceState;
      activeJob?: Job;
    };

function activeDataJob(jobs: readonly Job[], op: string): Job | undefined {
  return jobs.find((job) => {
    if (!active(job) || job.lane !== "download") return false;
    if (op === "vep") return job.op.startsWith("vep/");
    return job.op === op;
  });
}

function combinedResourceState(states: ResourceState[]): ResourceState {
  if (states.some((item) => item === "unindexed")) return "unindexed";
  if (states.some((item) => item === "installed")) return "installed";
  return "missing";
}

function vepCacheState(cache: VepInventory): ResourceState {
  if (cache.states) {
    const reported = Object.values(cache.states);
    return reported.length > 0 ? combinedResourceState(reported) : "missing";
  }
  return cache.versions.length > 0 ? "installed" : "missing";
}

export function buildDataRows(inventory: Inventory, jobs: readonly Job[]): DataRow[] {
  const r = resourceText();
  const status = inventory.status;
  const rows: DataRow[] = [];

  if (status.bootstrap?.availableVersion) {
    const { installedVersion, availableVersion, updateAvailable } = status.bootstrap;
    rows.push({
      kind: "bootstrap",
      id: "bootstrap",
      name: r.bootstrap,
      source: "WGS Extract",
      build: t.allBuilds,
      detail:
        updateAvailable && installedVersion
          ? r.bootstrapUpdate(installedVersion, availableVersion)
          : installedVersion
            ? r.bootstrapVersion(installedVersion)
            : r.missing,
      viewer: false,
      state: updateAvailable && installedVersion ? "update" : installedVersion ? "installed" : "missing",
    });
  }

  const managed = status.managedResources;
  const resourceState = (id: ResourceID, build: string): ResourceState => managed?.[build]?.[id] ?? "missing";

  if (managed) {
    const pushMulti = (id: ResourceID, name: string, source: string, viewer: boolean, scopeNote?: string) => {
      const builds: DataBuildState[] = (["hg38", "hg19"] as const).map((buildKey) => ({
        buildKey,
        buildLabel: t.buildLabel[buildKey],
        state: resourceState(id, buildKey),
      }));
      const activeJob = activeDataJob(jobs, `ref/${id}`);
      rows.push({
        kind: "managed",
        id,
        resourceId: id,
        name,
        source,
        build: `${t.buildLabel.hg38} / ${t.buildLabel.hg19}`,
        scope: "multi",
        builds,
        scopeNote,
        viewer,
        state: activeJob ? "downloading" : combinedResourceState(builds.map((item) => item.state)),
        activeJob,
      });
    };

    const pushPerBuild = (id: ResourceID, name: string, source: string, viewer: boolean) => {
      for (const buildKey of ["hg38", "hg19"] as const) {
        const buildLabel = t.buildLabel[buildKey];
        const buildState = resourceState(id, buildKey);
        // Build-specific transfers (ref/dbsnp, ref/cytobands) lack explicit build metadata on Job,
        // so keep them in the ReferenceTransfers fallback list rather than mis-attaching to both rows.
        rows.push({
          kind: "managed",
          id: `${id}-${buildKey}`,
          resourceId: id,
          name: `${name} · ${buildLabel}`,
          source,
          build: buildLabel,
          scope: "build",
          buildKey,
          builds: [{ buildKey, buildLabel, state: buildState }],
          viewer,
          state: buildState,
        });
      }
    };

    pushMulti("gene-map", r.geneMap, "UCSC RefGene", true, r.sameScope);
    pushPerBuild("dbsnp", r.dbsnp, "NCBI", true);
    pushPerBuild("cytobands", r.cytobands, "UCSC", true);
    pushMulti("microarray-targets", r.microarray, "WGS Extract · UCSC liftOver", false, r.sameScope);

    const aadrState = resourceState("aadr", "shared");
    const aadrJob = activeDataJob(jobs, "ref/aadr");
    rows.push({
      kind: "managed",
      id: "aadr",
      resourceId: "aadr",
      name: r.aadr,
      source: "Harvard Dataverse · CC0",
      build: r.shared,
      scope: "shared",
      builds: [{ buildKey: "shared", buildLabel: r.shared, state: aadrState }],
      viewer: false,
      state: aadrJob ? "downloading" : aadrState,
      activeJob: aadrJob,
    });

    pushMulti("ybrowse", r.ybrowse, "YBrowse.org · GRCh38", false, r.ybrowseScope);
  }

  if (status.ancestry) {
    const ancestryJob = activeDataJob(jobs, "ref/ancestry");
    rows.push({
      kind: "ancestry",
      id: "ancestry",
      name: t.ancestryReference,
      source: "HGDP + 1000 Genomes · CC0",
      build: t.allBuilds,
      viewer: false,
      state: ancestryJob ? "downloading" : status.ancestry.installed ? "installed" : "missing",
      activeJob: ancestryJob,
    });
  }

  const vepJob = activeDataJob(jobs, "vep");
  rows.push({
    kind: "vep",
    id: "vep",
    name: t.vep,
    source: "Ensembl",
    build: `${t.buildLabel.hg38} / ${t.buildLabel.hg19}`,
    cache: status.vepCache,
    manageable: Boolean(managed),
    viewer: false,
    state: vepJob ? "downloading" : vepCacheState(status.vepCache),
    activeJob: vepJob,
  });

  const viewerAnnotations = new Set(["clinvar", "gnomad", "gerp", "phylop"]);
  for (const [resource, buildsMap] of Object.entries(status.annotations ?? {})) {
    const builds: DataBuildState[] = Object.entries(buildsMap).map(([buildKey, item]) => ({
      buildKey,
      buildLabel: t.buildLabel[buildKey] ?? buildKey,
      state: item.installed ? "installed" : item.file ? "unindexed" : "missing",
    }));
    const state = combinedResourceState(builds.map((item) => item.state));
    rows.push({
      kind: "annotation",
      id: `annotation-${resource}`,
      name: t.labels[resource] ?? resource,
      source: "",
      build: builds.map((item) => item.buildLabel).join(" / ") || "—",
      builds,
      viewer: viewerAnnotations.has(resource),
      state,
    });
  }

  return rows.sort(compareDataRows);
}

function dataRank(row: DataRow): number {
  if (row.state === "downloading") return 0;
  if (row.kind === "bootstrap") return 1;
  if (row.state === "installed" || row.state === "unindexed" || row.state === "update") return 2;
  if (row.kind !== "annotation") return 3;
  return 4;
}

function compareDataRows(a: DataRow, b: DataRow): number {
  const rankDiff = dataRank(a) - dataRank(b);
  if (rankDiff !== 0) return rankDiff;
  return a.name.localeCompare(b.name, "en", { sensitivity: "base" });
}

export function isInstalledData(row: DataRow): boolean {
  return row.state === "installed" || row.state === "unindexed" || row.state === "update";
}

export function dataStateLabel(row: DataRow): string {
  if (row.activeJob) {
    return row.activeJob.cancel_requested ? j.stopping : statusLabel[row.activeJob.status];
  }
  if (row.kind === "bootstrap") {
    return row.state === "update"
      ? t.updateAvailable
      : row.state === "installed"
        ? t.status.installed
        : t.status.missing;
  }
  if (row.kind === "annotation" || (row.kind === "managed" && row.scope === "multi")) {
    const firstState = row.builds[0]?.state;
    if (firstState && row.builds.every((item) => item.state === firstState)) return t.status[firstState];
    return row.builds.map((item) => `${item.buildLabel} · ${t.status[item.state]}`).join(" ");
  }
  return t.status[row.state === "installed" || row.state === "unindexed" ? row.state : "missing"];
}

const dataSortColumns: readonly SortColumn<DataRow, DataSortColumn>[] = [
  { id: "name", label: "name", value: (row) => row.name },
  {
    id: "build",
    label: "build",
    value: (row) => (row.build && row.build !== "—" ? row.build : null),
    tieBreak: (row) => row.name,
  },
  { id: "state", label: "state", value: dataStateLabel, tieBreak: (row) => row.name },
];

export function sortDataRows(
  rows: readonly DataRow[],
  sort: TableSort<DataSortColumn> | null,
  locale?: string
): DataRow[] {
  return sortTableRows(rows, dataSortColumns, sort, locale);
}

export function filterDataRows(rows: readonly DataRow[], filter: DataFilter, query: string): DataRow[] {
  return rows.filter((row) => {
    if (filter === "installed" && !isInstalledData(row) && row.state !== "downloading") return false;
    if (filter === "not-installed" && (isInstalledData(row) || row.state === "downloading")) return false;
    if (filter === "viewer" && !row.viewer) return false;
    const versions = row.kind === "vep" ? row.cache.versions.join(" ") : "";
    const detail = row.kind === "bootstrap" ? row.detail : "";
    return matchesKeywordQuery([row.name, row.source, row.build, dataStateLabel(row), versions, detail], query);
  });
}
