import type { LibraryReadDiagnostics } from "../../app/shared/generated/server-transport.ts";
import { DesktopApiError, desktopJson, desktopRequest, type ApiPath, type DesktopRequestInit } from "./desktop-api.ts";
import { HttpStatusError } from "./settings/api.ts";
import { readProgress as readJobProgress, type Progress } from "./jobs/api.ts";
import { isRecord } from "./json.ts";
import { syncPersonPhotoCache } from "./person-photo.ts";
import { pollWhileVisible } from "./poll-visible.ts";
import { watchServerEvents } from "./server-events.ts";
import type { SexEvidence } from "./sample-sex.ts";
import type { RepairHint } from "./repair.ts";
import type { CoverageSummary } from "./coverage/model.ts";

export interface GenomeFile {
  id: string;
  name: string;
  path?: string;
  tag: string;
  build?: string | null;
  ref?: string | null;
  depth?: number | null;
  depth_estimated?: boolean;
  coverage?: CoverageSummary;
  sex?: string;
  sex_evidence?: SexEvidence;
  y_sex_evidence?: SexEvidence;
  observed_sex?: SexEvidence;
  sex_pending?: boolean;
  sex_refreshing?: boolean;
  caller?: string;
  kit?: string;
  size_gb: number;
  status: "ready" | "needs_fix" | "being_made" | "online_only";
  job?: string;
  active_job?: string;
  location?: string;
  generation?: string;
  compressed_copy_id?: string;
  folder?: string;
  readiness?: {
    repairs?: RepairHint[];
    index?: "present" | "missing" | "stale";
    index_blocker?: string;
    variant_problem?: string;
    variant_check_pending?: boolean;
    plain_vcf?: boolean;
    fastq_uncompressed?: boolean;
    quick_compress?: boolean;
    quick_sort?: boolean;
    possible_source_names?: string[];
    coordinate_sorted?: boolean;
    catalog_reference?: "installed" | "missing" | "unindexed" | "incomplete";
    reference_download_bytes?: number;
  };
  selection?: { root: string; path: string; file_version: string };
  source_ids?: string[];
  sources_complete?: boolean;
  person_sources_complete?: boolean;
  result_ids?: string[];
  origin?: "lab" | "generated";
  primary?: boolean;
  ownership_conflict?: boolean;
}

export interface PersonAvatar {
  path: string;
  mtime: number;
  media_type: "image/jpeg" | "image/png" | "image/webp" | "image/gif" | "image/avif" | "image/heic" | "image/heif";
  etag?: string;
  removable?: boolean;
}

export interface Person {
  id: string;
  name: string;
  note?: string;
  relationship?: string;
  first_tested?: string;
  folder?: string;
  location?: string;
  removed?: boolean;
  sex_evidence?: SexEvidence;
  avatar?: PersonAvatar;
  catalog_unreadable?: boolean;
  read_defaults_unresolved?: boolean;
  read_diagnostics?: LibraryReadDiagnostics;
  files: GenomeFile[];
}

export interface RootDiagnostic {
  reason: "link" | "missing" | "unreadable";
  root?: string;
  suggested_folder?: string;
}

export interface Library {
  truncated?: boolean;
  root_diagnostics?: RootDiagnostic[];
  people: Person[];
  unassigned: GenomeFile[];
  unlisted: GenomeFile[];
  version?: string;
}

export interface Disk {
  id: string;
  name: string;
  free_gb: number;
  reserved_gb: number | null;
  known_reserved_gb: number;
}

type RealFile = Omit<GenomeFile, "tag" | "size_gb"> & { kind: string; size_bytes: number };
type WireFile = GenomeFile | RealFile;
type WireLibrary = {
  truncated?: boolean;
  root_diagnostics?: RootDiagnostic[];
  people: (Omit<Person, "files"> & { files: WireFile[] })[];
  unassigned: WireFile[];
  unlisted?: WireFile[];
  version?: string;
};
type WireDisk = Pick<Disk, "id" | "name"> &
  (
    | { free_gb: number; held_gb?: number }
    | { free_bytes: number; reserved_bytes?: number | null; known_reserved_bytes?: number }
  );

function displayFile(file: WireFile): GenomeFile {
  return "size_bytes" in file
    ? { ...file, path: file.location ?? file.path, tag: file.kind, size_gb: file.size_bytes / 1e9 }
    : file;
}

async function libraryRequest(path: ApiPath, init: DesktopRequestInit): Promise<Response> {
  try {
    return await desktopRequest(path, init);
  } catch (error) {
    if (error instanceof DesktopApiError) {
      throw new HttpStatusError(error.status, `Library request returned ${error.status}`, error.code);
    }
    throw error;
  }
}

let latestLibraryRead = 0;
const photoCleanupSignals = new WeakSet<AbortSignal>();

export interface ReadLibraryOptions {
  staleOk?: boolean;
}

export type LibraryReadResult = Library & {
  pickerScope?: string;
  disks: Disk[];
  stale: boolean;
};

export async function readLibrary(
  signal: AbortSignal,
  includeUnlisted = false,
  remote = false,
  options?: ReadLibraryOptions
): Promise<LibraryReadResult | null> {
  if (!photoCleanupSignals.has(signal)) {
    photoCleanupSignals.add(signal);
    signal.addEventListener("abort", () => syncPersonPhotoCache([]), { once: true });
  }
  const readId = ++latestLibraryRead;
  const endpoint: `/api/${string}` | `/v1/${string}` = remote
    ? "/api/next/library"
    : includeUnlisted
      ? "/v1/library?include_unlisted=1"
      : "/v1/library";
  // Signal stale-while-revalidate via header so the canonical library URL stays
  // unchanged and servers without stale-ok support simply ignore the header.
  const libraryResponse = await libraryRequest(endpoint, {
    signal,
    // Remote reads always scan. Even stale-ok local reads scan on a cold cache.
    timeoutMs: null,
    ...(options?.staleOk ? { headers: { "X-WGSE-Library-Stale-OK": "1" } } : {}),
  }).catch((error: unknown) => {
    if (error instanceof HttpStatusError && error.status === 404) return null;
    throw error;
  });
  if (!libraryResponse) return null;
  const stale = libraryResponse.headers?.get("x-wgse-library-stale") === "1";
  const library = await desktopJson<WireLibrary>(libraryResponse);
  const people = library.people
    .filter((person) => !person.removed)
    .map((person) => ({ ...person, files: person.files.map(displayFile) }));
  const disks = remote || stale ? [] : await readDisks(signal, true);
  if (readId === latestLibraryRead && !signal.aborted) {
    syncPersonPhotoCache(people);
  }
  return {
    people,
    unassigned: library.unassigned.map(displayFile),
    unlisted: (library.unlisted ?? []).map(displayFile),
    version: library.version,
    pickerScope: remote || stale ? undefined : (libraryResponse.headers?.get("x-wgse-picker-scope") ?? undefined),
    root_diagnostics: library.root_diagnostics,
    truncated: library.truncated === true,
    disks,
    stale,
  } satisfies LibraryReadResult;
}

export async function readDisks(signal: AbortSignal, optional = false): Promise<Disk[]> {
  const response = await libraryRequest("/v1/disks", { signal }).catch((error: unknown) => {
    if (optional && error instanceof HttpStatusError) return null;
    throw error;
  });
  if (!response) return [];
  const { disks } = await desktopJson<{ disks: WireDisk[] }>(response);
  return disks.map((disk) =>
    "free_bytes" in disk
      ? {
          id: disk.id,
          name: disk.name,
          free_gb: disk.free_bytes / 1e9,
          reserved_gb:
            disk.reserved_bytes == null || disk.known_reserved_bytes == null ? null : disk.reserved_bytes / 1e9,
          known_reserved_gb: (disk.known_reserved_bytes ?? 0) / 1e9,
        }
      : {
          id: disk.id,
          name: disk.name,
          free_gb: disk.free_gb,
          reserved_gb: disk.held_gb ?? null,
          known_reserved_gb: disk.held_gb ?? 0,
        }
  );
}

export type JobUpdate = Progress;

export type TerminalJobStatus = "succeeded" | "failed" | "cancelled" | "interrupted";

export function readProgress(data: string): JobUpdate {
  const value: unknown = JSON.parse(data);
  return readJobProgress(value) ?? {};
}

function terminalJobStatus(value: unknown): TerminalJobStatus | undefined {
  return value === "succeeded" || value === "failed" || value === "cancelled" || value === "interrupted"
    ? value
    : undefined;
}

function activeJobStatus(value: unknown): value is "running" | "queued" {
  return value === "running" || value === "queued";
}

const DEFAULT_STATUS_POLL_MS = 5_000;
const DEFAULT_MAX_POLL_FAILURES = 3;

export interface WatchJobOptions {
  onStopped?: () => void;
  baseDelayMs?: number;
  maxDelayMs?: number;
  maxAttempts?: number;
  pollIntervalMs?: number;
}

export function watchJob(
  id: string,
  update: (progress: JobUpdate) => void,
  finished: (status: TerminalJobStatus) => void,
  onStoppedOrOptions?: (() => void) | WatchJobOptions
) {
  const options: WatchJobOptions =
    typeof onStoppedOrOptions === "function" ? { onStopped: onStoppedOrOptions } : (onStoppedOrOptions ?? {});
  const pollIntervalMs = Math.max(0, options.pollIntervalMs ?? DEFAULT_STATUS_POLL_MS);
  const jobPath: `/v1/${string}` = `/v1/jobs/${encodeURIComponent(id)}`;
  const reconcileScope = new AbortController();
  let done = false;
  let reconciling = false;
  let pendingStopIfUnresolved = false;
  let confirmedActiveAfterStop = false;
  let pollFailures = 0;
  let stopFallbackPoll: (() => void) | undefined;
  let stopEvents: () => void = () => {};

  const teardown = () => {
    done = true;
    stopFallbackPoll?.();
    stopFallbackPoll = undefined;
    reconcileScope.abort();
    stopEvents();
  };

  const finish = (status: TerminalJobStatus) => {
    if (done) return;
    teardown();
    finished(status);
  };

  const cleanup = () => {
    if (done) return;
    teardown();
    options.onStopped?.();
  };

  const ensureFallbackPoll = () => {
    if (done || stopFallbackPoll) return;
    stopFallbackPoll = pollWhileVisible(
      async () => {
        await reconcile(true);
        return done ? null : pollIntervalMs;
      },
      pollIntervalMs,
      { signal: reconcileScope.signal, immediate: false }
    );
  };

  async function reconcile(stopIfUnresolved: boolean) {
    if (done) return;
    if (stopIfUnresolved) pendingStopIfUnresolved = true;
    if (reconciling) return;
    reconciling = true;
    try {
      const response = await desktopRequest(jobPath, { signal: reconcileScope.signal });
      if (done) return;
      const value: unknown = await response.json().catch(() => undefined);
      if (done) return;
      const status = isRecord(value) ? terminalJobStatus(value.status) : undefined;
      if (status) {
        finish(status);
        return;
      }
      if (isRecord(value) && activeJobStatus(value.status)) {
        if (isRecord(value.progress)) update(readJobProgress(value.progress) ?? {});
        if (pendingStopIfUnresolved) {
          confirmedActiveAfterStop = true;
          pollFailures = 0;
          ensureFallbackPoll();
        }
        return;
      }
      if (pendingStopIfUnresolved) cleanup();
    } catch (error) {
      if (!done && error instanceof DesktopApiError && error.status < 500) {
        cleanup();
      } else if (!done && pendingStopIfUnresolved) {
        if (confirmedActiveAfterStop && pollFailures < DEFAULT_MAX_POLL_FAILURES) {
          pollFailures += 1;
          ensureFallbackPoll();
        } else {
          cleanup();
        }
      }
    } finally {
      reconciling = false;
    }
  }

  stopEvents = watchServerEvents(
    `${jobPath}/events`,
    (event, data) => {
      try {
        if (event === "progress") update(readProgress(data));
        if (event === "status") {
          const value: unknown = JSON.parse(data);
          const status = isRecord(value) ? terminalJobStatus(value.status) : undefined;
          if (status) finish(status);
        }
      } catch (error) {
        if (!(error instanceof SyntaxError)) throw error;
      }
    },
    () => {
      update({});
      void reconcile(false);
    },
    {
      baseDelayMs: options.baseDelayMs,
      maxDelayMs: options.maxDelayMs,
      maxAttempts: options.maxAttempts,
      onStop: () => {
        void reconcile(true);
      },
    }
  );
  return teardown;
}

export function initials(name: string) {
  return name
    .trim()
    .split(/\s+/)
    .slice(0, 2)
    .map((part) => Array.from(part)[0] ?? "")
    .join("")
    .toLocaleUpperCase();
}

const familyRoles = [
  /^(self|me|proband|index case)$/,
  /^(son|daughter|child)( of .+)?$/,
  /^(father|dad|paternal parent)( of .+)?$/,
  /^(mother|mom|mum|maternal parent)( of .+)?$/,
  /^(parent|brother|sister|sibling|partner|spouse|husband|wife)( of .+)?$/,
  /^(grand(?:father|mother|parent|son|daughter|child)|aunt|uncle|cousin)( of .+)?$/,
];

export function orderPeople(people: Person[]) {
  const rank = ({ relationship }: Person) =>
    familyRoles.findIndex((role) => role.test(relationship?.trim().toLowerCase() ?? ""));
  return people
    .map((person) => ({ person, rank: rank(person) }))
    .sort(
      (a, b) =>
        (a.rank < 0 ? familyRoles.length : a.rank) - (b.rank < 0 ? familyRoles.length : b.rank) ||
        a.person.name.localeCompare(b.person.name)
    )
    .map(({ person }) => person);
}

export function volumeName(label: string) {
  const basename =
    label
      .split(/[/\\]+/)
      .filter(Boolean)
      .at(-1) ?? "";
  return Array.from(basename)
    .filter((char) => char.charCodeAt(0) >= 32)
    .join("")
    .trim();
}

export function diskSize(gb: number) {
  const [size, unit] = gb >= 1000 ? [gb / 1000, "TB"] : gb >= 1 ? [gb, "GB"] : [gb * 1000, "MB"];
  return formatNumber(size, {
    style: "unit",
    unit: { TB: "terabyte", GB: "gigabyte", MB: "megabyte" }[unit],
    maximumFractionDigits: 1,
  });
}
import { formatNumber } from "./locale.ts";
