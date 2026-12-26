import { matchesKeywordQuery, sortTableRows, type SortColumn, type TableSort } from "../components/table-sort.ts";
import { active, type Job } from "../jobs/api.ts";
import { jobsText as j, statusLabel } from "../jobs/text.ts";
import type { AnnotationResourceID, GnomadRelease, Inventory, ResourceID, ResourceState, VepInventory } from "./api.ts";
import { datasetMetadata, datasetPolicyLicenseId } from "./data-metadata.ts";
import { resourceText } from "./resource-text.ts";
import { referenceSize, referenceText as t } from "./strings.ts";

export type DataFilter = "all" | "installed" | "not-installed" | "viewer";
export type DataRowState = "downloading" | "installed" | "unindexed" | "update" | "missing";
export type AnnotationActionMode = "multi" | "build-select" | "release-select" | "single";
export type DataSortColumn = "name" | "build" | "size" | "state";

export type DataBuildState = {
  buildKey: string;
  buildLabel: string;
  state: ResourceState;
};

type RowMeta = {
  purpose: string;
  source: string;
  license: string;
  version: string;
  diskBytes?: number;
  buildDiskBytes?: Partial<Record<"hg38" | "hg19", number>>;
  estimatedSize: string;
  estimatedBytes?: number;
  note?: string;
};

export type DataRow = RowMeta &
  (
    | {
        kind: "bootstrap";
        id: "bootstrap";
        name: string;
        build: string;
        detail: string;
        required: true;
        viewer: false;
        state: "downloading" | "installed" | "update" | "missing";
        activeJob?: Job;
      }
    | {
        kind: "managed";
        id: string;
        resourceId: ResourceID;
        name: string;
        displayName?: string;
        build: string;
        scope: "build" | "shared" | "multi" | "release";
        buildKey?: string;
        releaseKey?: GnomadRelease;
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
        build: string;
        viewer: false;
        state: "downloading" | "installed" | "update" | "missing";
        activeJob?: Job;
      }
    | {
        kind: "vep";
        id: "vep";
        name: string;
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
        resourceId?: ResourceID;
        mode?: AnnotationActionMode;
        installedRelease?: GnomadRelease;
        releases?: Record<GnomadRelease, DataBuildState[]>;
        name: string;
        build: string;
        builds: DataBuildState[];
        viewer: boolean;
        state: "downloading" | ResourceState;
        activeJob?: Job;
      }
  );

const ANNOTATION_MODES: Record<AnnotationResourceID, AnnotationActionMode> = {
  clinvar: "multi",
  revel: "multi",
  gnomad: "release-select",
  cadd: "build-select",
  gerp: "build-select",
  phylop: "build-select",
  spliceai: "multi",
  alphamissense: "multi",
  pharmgkb: "single",
};

function isAnnotationResourceID(value: string): value is AnnotationResourceID {
  return Object.hasOwn(ANNOTATION_MODES, value);
}

function activeDataJob(jobs: readonly Job[], dataset: string): Job | undefined {
  return jobs.find(
    (job) => active(job) && job.lane === "download" && job.op === "data/get" && job.recipe_selector === dataset
  );
}

function combinedResourceState(states: ResourceState[]): ResourceState {
  if (states.some((item) => item === "unindexed")) return "unindexed";
  if (states.some((item) => item === "update")) return "update";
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

const BUILD_ORDER: Record<string, number> = {
  hg19: 0,
  grch37: 0,
  b37: 0,
  hg38: 1,
  grch38: 1,
  b38: 1,
  t2t: 2,
  chm13: 2,
  "chm13v2.0": 2,
  "t2t-chm13v2.0": 2,
  "t2t-chm13": 2,
  hg18: 3,
  ncbi36: 3,
  b36: 3,
  build36: 3,
};

export function compareBuildKey(a: string, b: string): number {
  const rankA = BUILD_ORDER[a.toLowerCase()] ?? 99;
  const rankB = BUILD_ORDER[b.toLowerCase()] ?? 99;
  if (rankA !== rankB) return rankA - rankB;
  return a.localeCompare(b, "en", { sensitivity: "base" });
}

function annotationBuilds(
  buildsMap: Record<string, { installed: boolean; file?: string; updateAvailable?: boolean }>
): DataBuildState[] {
  return Object.entries(buildsMap)
    .map(([buildKey, item]): DataBuildState => ({
      buildKey,
      buildLabel: t.buildLabel[buildKey] ?? buildKey,
      state: item.installed ? (item.updateAvailable ? "update" : "installed") : item.file ? "unindexed" : "missing",
    }))
    .sort((a, b) => compareBuildKey(a.buildKey, b.buildKey));
}

function gnomadReleases(inventory: Inventory): Record<GnomadRelease, DataBuildState[]> {
  const reported = inventory.status.gnomadReleases ?? {};
  return {
    "2.1.1": annotationBuilds(reported["2.1.1"] ?? {}),
    "4.1": annotationBuilds(reported["4.1"] ?? {}),
  };
}

function gnomadInstalledRelease(releases: Record<GnomadRelease, DataBuildState[]>): GnomadRelease | undefined {
  const installed = (release: GnomadRelease) => releases[release].some((item) => item.state === "installed");
  if (installed("4.1")) return "4.1";
  if (installed("2.1.1")) return "2.1.1";
  return undefined;
}

export function buildDataRows(inventory: Inventory, jobs: readonly Job[]): DataRow[] {
  const r = resourceText();
  const status = inventory.status;
  const sizes = status.resourceSizes ?? {};
  const rows: DataRow[] = [];

  if (status.bootstrap?.availableVersion || status.bootstrap?.installed) {
    const { installed, installedVersion, availableVersion, updateAvailable, downloadBytes } = status.bootstrap;
    const isInstalled = Boolean(installed || installedVersion);
    const meta = datasetMetadata("bootstrap");
    const bootstrapJob = activeDataJob(jobs, "bootstrap");
    const version =
      installedVersion && availableVersion && installedVersion !== availableVersion
        ? r.versionPair(`v${installedVersion}`, `v${availableVersion}`)
        : installedVersion
          ? `v${installedVersion}`
          : availableVersion
            ? `v${availableVersion}`
            : meta.version;
    rows.push({
      kind: "bootstrap",
      id: "bootstrap",
      name: r.bootstrap,
      build: t.allBuilds,
      detail:
        updateAvailable && installedVersion && availableVersion
          ? r.bootstrapUpdate(installedVersion, availableVersion)
          : installedVersion
            ? r.bootstrapVersion(installedVersion)
            : isInstalled
              ? r.installed
              : r.missing,
      required: true,
      viewer: false,
      state: bootstrapJob
        ? "downloading"
        : updateAvailable && installedVersion
          ? "update"
          : isInstalled
            ? "installed"
            : "missing",
      activeJob: bootstrapJob,
      ...meta,
      version,
      estimatedSize: downloadBytes && downloadBytes > 0 ? referenceSize(downloadBytes) : meta.estimatedSize,
      estimatedBytes: downloadBytes && downloadBytes > 0 ? downloadBytes : meta.estimatedBytes,
    });
  }

  const managed = status.managedResources;
  const resourceState = (id: ResourceID, build: string): ResourceState => managed?.[build]?.[id] ?? "missing";

  if (managed) {
    const pushMulti = (id: ResourceID, name: string, viewer: boolean, scopeNote?: string) => {
      const builds: DataBuildState[] = (["hg19", "hg38"] as const).map((buildKey) => ({
        buildKey,
        buildLabel: t.buildLabel[buildKey] ?? buildKey,
        state: resourceState(id, buildKey),
      }));
      const activeJob = activeDataJob(jobs, id);
      const meta = datasetMetadata(id);
      rows.push({
        kind: "managed",
        id,
        resourceId: id,
        name,
        build: builds.map((item) => item.buildLabel).join(" / "),
        scope: "multi",
        builds,
        scopeNote,
        viewer,
        state: activeJob ? "downloading" : combinedResourceState(builds.map((item) => item.state)),
        activeJob,
        ...meta,
        diskBytes: sizes[id],
      });
    };

    const pushSplitOrCombinedBuild = (
      id: ResourceID,
      name: string,
      viewer: boolean,
      builds: DataBuildState[],
      meta: ReturnType<typeof datasetMetadata>,
      activeJob?: Job,
      rowIdPrefix = ""
    ) => {
      const presentFlags = builds.map((b) => b.state !== "missing");
      const allSame = presentFlags.every((flag) => flag === presentFlags[0]);
      if (builds.length > 1 && !allSame) {
        const singleEst = meta.estimatedSize.replace(/\s*\/\s*build\b/i, "");
        for (const item of builds) {
          const buildKey = item.buildKey;
          const rowId = `${rowIdPrefix}${id}-${buildKey}`;
          const release =
            id === "dbsnp" && (item.state === "installed" || item.state === "update")
              ? status.dbsnpReleases?.[buildKey]
              : undefined;
          rows.push({
            kind: "managed",
            id: rowId,
            resourceId: id,
            name: `${name} · ${item.buildLabel}`,
            displayName: `${name} · ${item.buildLabel}`,
            build: item.buildLabel,
            scope: "build",
            buildKey,
            builds: [item],
            viewer,
            state: item.state,
            ...meta,
            version: release && release !== meta.version ? r.versionPair(release, meta.version) : meta.version,
            estimatedSize: singleEst,
            diskBytes: sizes[`${id}-${buildKey}`],
          });
        }
        return;
      }
      const totalDisk = (sizes[`${id}-hg38`] ?? 0) + (sizes[`${id}-hg19`] ?? 0);
      rows.push({
        kind: "annotation",
        id: `${rowIdPrefix}${id}`,
        resourceId: id,
        mode: "build-select",
        name,
        build: builds.map((item) => item.buildLabel).join(" / ") || "—",
        builds,
        viewer,
        state: activeJob ? "downloading" : combinedResourceState(builds.map((item) => item.state)),
        activeJob,
        ...meta,
        diskBytes: totalDisk > 0 ? totalDisk : sizes[id],
        buildDiskBytes: {
          hg38: sizes[`${id}-hg38`],
          hg19: sizes[`${id}-hg19`],
        },
      });
    };

    const dbsnpBuilds: DataBuildState[] = (["hg19", "hg38"] as const).map((buildKey) => ({
      buildKey,
      buildLabel: t.buildLabel[buildKey] ?? buildKey,
      state: resourceState("dbsnp", buildKey),
    }));
    const dbsnpMeta = datasetMetadata("dbsnp");
    pushSplitOrCombinedBuild("dbsnp", r.dbsnp, true, dbsnpBuilds, dbsnpMeta, activeDataJob(jobs, "dbsnp"));
    if (managed.t2t) {
      const t2tState = resourceState("dbsnp", "t2t");
      const t2tLabel = t.buildLabel.t2t ?? "T2T";
      const t2tRelease = t2tState === "installed" || t2tState === "update" ? status.dbsnpReleases?.t2t : undefined;
      rows.push({
        kind: "managed",
        id: "dbsnp-t2t",
        resourceId: "dbsnp",
        name: `${r.dbsnp} · ${t2tLabel}`,
        displayName: `${r.dbsnp} · ${t2tLabel}`,
        build: t2tLabel,
        scope: "build",
        buildKey: "t2t",
        builds: [{ buildKey: "t2t", buildLabel: t2tLabel, state: t2tState }],
        viewer: true,
        state: t2tState,
        ...dbsnpMeta,
        version:
          t2tRelease && t2tRelease !== dbsnpMeta.version
            ? r.versionPair(t2tRelease, dbsnpMeta.version)
            : dbsnpMeta.version,
        estimatedSize: dbsnpMeta.estimatedSize.replace(/\s*\/\s*build\b/i, ""),
        diskBytes: sizes["dbsnp-t2t"],
      });
    }
    const aadrState = managed.shared?.aadr;
    const microarrayBuilds: DataBuildState[] = [
      ...(["hg19", "hg38"] as const).map((buildKey) => ({
        buildKey,
        buildLabel: t.buildLabel[buildKey] ?? buildKey,
        state: resourceState("microarray-targets", buildKey),
      })),
      ...(aadrState ? [{ buildKey: "aadr", buildLabel: r.aadr, state: aadrState }] : []),
    ];
    const microarrayJob = activeDataJob(jobs, "microarray-targets");
    const microarrayMeta = datasetMetadata("microarray-targets");
    rows.push({
      kind: "managed",
      id: "microarray-targets",
      resourceId: "microarray-targets",
      name: r.microarray,
      build: `${t.buildLabel.hg19} / ${t.buildLabel.hg38}`,
      scope: "multi",
      builds: microarrayBuilds,
      scopeNote: r.sameScope,
      viewer: false,
      state: microarrayJob ? "downloading" : combinedResourceState(microarrayBuilds.map((item) => item.state)),
      activeJob: microarrayJob,
      ...microarrayMeta,
      diskBytes: sizes["microarray-targets"],
    });

    pushMulti("ybrowse", r.ybrowse, false, r.ybrowseScope);
  }

  if (status.ancestry) {
    const ancestryJob = activeDataJob(jobs, "ancestry");
    const ancestryMeta = datasetMetadata("ancestry");
    const ancestryVersion =
      status.ancestry.updateAvailable && status.ancestry.installedVersion && status.ancestry.availableVersion
        ? r.versionPair(status.ancestry.installedVersion, status.ancestry.availableVersion)
        : ancestryMeta.version;
    rows.push({
      kind: "ancestry",
      id: "ancestry",
      name: t.ancestryReference,
      build: t.allBuilds,
      viewer: false,
      state: ancestryJob
        ? "downloading"
        : status.ancestry.installed
          ? status.ancestry.updateAvailable
            ? "update"
            : "installed"
          : "missing",
      activeJob: ancestryJob,
      ...ancestryMeta,
      version: ancestryVersion,
      diskBytes: sizes.ancestry,
    });
  }

  const vepJob = activeDataJob(jobs, "vep");
  const vepMeta = datasetMetadata("vep");
  rows.push({
    kind: "vep",
    id: "vep",
    name: t.vep,
    build: `${t.buildLabel.hg19} / ${t.buildLabel.hg38}`,
    cache: status.vepCache,
    manageable: Boolean(managed),
    viewer: false,
    state: vepJob ? "downloading" : vepCacheState(status.vepCache),
    activeJob: vepJob,
    ...vepMeta,
    version: status.vepCache.versions.length
      ? r.versionPair(status.vepCache.versions.join(", "), vepMeta.version)
      : vepMeta.version,
  });

  const viewerAnnotations = new Set(["clinvar", "gnomad", "gerp", "phylop"]);
  for (const [resource, buildsMap] of Object.entries(status.annotations ?? {})) {
    const builds = annotationBuilds(buildsMap);
    const resourceId = isAnnotationResourceID(resource) ? resource : undefined;
    const mode = resourceId ? ANNOTATION_MODES[resourceId] : undefined;
    const activeJob = resourceId ? activeDataJob(jobs, resourceId) : undefined;
    const baseState = combinedResourceState(builds.map((item) => item.state));
    const releases = resourceId === "gnomad" ? gnomadReleases(inventory) : undefined;
    const installedRelease = releases ? gnomadInstalledRelease(releases) : undefined;
    const defaultRelease: GnomadRelease | undefined =
      resourceId === "gnomad" ? (installedRelease === "4.1" ? "4.1" : "2.1.1") : undefined;
    const meta = datasetMetadata(resource, defaultRelease ? { release: defaultRelease } : undefined);
    const version = installedRelease ? r.versionPair(`v${installedRelease}`, meta.version) : meta.version;

    // Split build-select annotations when one build is installed and the other is missing.
    if (resourceId && mode === "build-select") {
      const hg38 = builds.find((b) => b.buildKey === "hg38");
      const hg19 = builds.find((b) => b.buildKey === "hg19");
      const hg38Present = Boolean(hg38 && hg38.state !== "missing");
      const hg19Present = Boolean(hg19 && hg19.state !== "missing");
      if (hg38 && hg19 && hg38Present !== hg19Present) {
        const singleEst = meta.estimatedSize.replace(/\s*\/\s*build\b/i, "");
        for (const item of [hg38, hg19]) {
          rows.push({
            kind: "managed",
            id: `annotation-${resource}-${item.buildKey}`,
            resourceId,
            name: `${t.labels[resource] ?? resource} · ${item.buildLabel}`,
            displayName: `${t.labels[resource] ?? resource} · ${item.buildLabel}`,
            build: item.buildLabel,
            scope: "build",
            buildKey: item.buildKey,
            builds: [item],
            viewer: viewerAnnotations.has(resource),
            state: item.state,
            ...meta,
            version,
            estimatedSize: singleEst,
            diskBytes: sizes[`${resource}-${item.buildKey}`],
          });
        }
        continue;
      }
    }

    // Split gnomAD when one release (v2.1.1 vs v4.1) is installed and the other is missing.
    if (resourceId === "gnomad" && releases) {
      const r211 = releases["2.1.1"] ?? [];
      const r41 = releases["4.1"] ?? [];
      const r211Present = r211.some((b) => b.state !== "missing");
      const r41Present = r41.some((b) => b.state !== "missing");
      if (r211Present !== r41Present) {
        for (const rel of ["2.1.1", "4.1"] as const) {
          const relBuilds = releases[rel] ?? [];
          const relPresent = relBuilds.some((b) => b.state !== "missing");
          const relMeta = datasetMetadata("gnomad", { release: rel });
          rows.push({
            kind: "managed",
            id: `annotation-gnomad-${rel}`,
            resourceId: "gnomad",
            name: `${t.labels.gnomad ?? "gnomAD"} · v${rel}`,
            displayName: `${t.labels.gnomad ?? "gnomAD"} · v${rel}`,
            build: relBuilds.map((item) => item.buildLabel).join(" / ") || "—",
            scope: "release",
            releaseKey: rel,
            builds: relBuilds,
            viewer: true,
            state: relPresent ? combinedResourceState(relBuilds.map((b) => b.state)) : "missing",
            ...relMeta,
            version: `v${rel}`,
            estimatedSize: rel === "4.1" ? "~900 GB" : "~155 GB",
            diskBytes: relPresent ? sizes.gnomad : undefined,
          });
        }
        continue;
      }
    }

    rows.push({
      kind: "annotation",
      id: `annotation-${resource}`,
      resourceId,
      mode,
      installedRelease,
      releases,
      name: t.labels[resource] ?? resource,
      build: builds.map((item) => item.buildLabel).join(" / ") || "—",
      builds,
      viewer: viewerAnnotations.has(resource),
      state: activeJob ? "downloading" : baseState,
      activeJob,
      ...meta,
      version,
      diskBytes: sizes[resource],
      buildDiskBytes:
        mode === "build-select"
          ? {
              hg38: sizes[`${resource}-hg38`],
              hg19: sizes[`${resource}-hg19`],
            }
          : undefined,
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

export function dataRowPolicyId(row: DataRow, selectedRelease?: GnomadRelease, selectedBuild?: string): string {
  const datasetId =
    row.kind === "annotation"
      ? (row.resourceId ?? row.id.replace(/^annotation-/, ""))
      : row.kind === "managed"
        ? row.resourceId
        : row.id;
  const release =
    row.kind === "annotation" && row.resourceId === "gnomad"
      ? (selectedRelease ?? (row.installedRelease === "4.1" ? "4.1" : "2.1.1"))
      : undefined;
  const build =
    row.kind === "annotation" && row.mode === "build-select"
      ? selectedBuild
      : row.kind === "managed"
        ? row.buildKey
        : undefined;
  return datasetPolicyLicenseId(datasetId, { release, build });
}

export function dataRowLicense(row: DataRow, selectedRelease?: GnomadRelease): string {
  if (row.kind === "annotation" && row.resourceId === "gnomad") {
    const release = selectedRelease ?? (row.installedRelease === "4.1" ? "4.1" : "2.1.1");
    return datasetMetadata("gnomad", { release }).license;
  }
  return row.license;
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
  return t.status[row.state === "downloading" ? "missing" : row.state];
}

const dataSortColumns: readonly SortColumn<DataRow, DataSortColumn>[] = [
  { id: "name", label: "name", value: (row) => row.name },
  {
    id: "build",
    label: "build",
    value: (row) => (row.build && row.build !== "—" ? row.build : null),
    tieBreak: (row) => row.name,
  },
  {
    id: "size",
    label: "size",
    value: (row) => (row.diskBytes && row.diskBytes > 0 ? row.diskBytes : (row.estimatedBytes ?? null)),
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
    const scopeNote = row.kind === "managed" ? (row.scopeNote ?? "") : "";
    return matchesKeywordQuery(
      [
        row.name,
        row.purpose,
        row.source,
        row.license,
        row.version,
        row.build,
        row.build.replace(/Build 36/g, "NCBI36").replace(/Build (37|38)/g, "GRCh$1"),
        dataStateLabel(row),
        versions,
        detail,
        scopeNote,
        row.note ?? "",
      ],
      query
    );
  });
}
