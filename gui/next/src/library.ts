import { desktopFetch, desktopJson } from "./desktop-api.ts";
import { HttpStatusError } from "./settings/api.ts";
import type { Progress } from "./jobs/api.ts";
import { isRecord } from "./json.ts";
import { syncPersonPhotoCache } from "./person-photo.ts";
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
  files: GenomeFile[];
}

export interface Library {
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

async function json<T>(response: Response): Promise<T> {
  if (!response.ok) throw new HttpStatusError(response.status, `Library request returned ${response.status}`);
  return desktopJson<T>(response);
}

let latestLibraryRead = 0;
const photoCleanupSignals = new WeakSet<AbortSignal>();

export interface ReadLibraryOptions {
  staleOk?: boolean;
}

export type LibraryReadResult = Library & {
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
  const baseEndpoint: `/api/${string}` | `/v1/${string}` = remote
    ? "/api/next/library"
    : includeUnlisted
      ? "/v1/library?include_unlisted=1"
      : "/v1/library";
  let libraryResponse: Response;
  if (options?.staleOk) {
    const staleEndpoint = (baseEndpoint.includes("?") ? `${baseEndpoint}&stale_ok=1` : `${baseEndpoint}?stale_ok=1`) as
      `/api/${string}` | `/v1/${string}`;
    libraryResponse = await desktopFetch(staleEndpoint, { signal });
    if (libraryResponse.status === 400 || libraryResponse.status === 404) {
      await libraryResponse.body?.cancel();
      libraryResponse = await desktopFetch(baseEndpoint, { signal });
    }
  } else {
    libraryResponse = await desktopFetch(baseEndpoint, { signal });
  }
  if (libraryResponse.status === 404) {
    await libraryResponse.body?.cancel();
    return null;
  }
  const stale = libraryResponse.headers?.get("x-wgse-library-stale") === "1";
  const library = await json<WireLibrary>(libraryResponse);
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
    disks,
    stale,
  } satisfies LibraryReadResult;
}

export async function readDisks(signal: AbortSignal, optional = false): Promise<Disk[]> {
  const response = await desktopFetch("/v1/disks", { signal });
  if (!response.ok && optional) {
    await response.body?.cancel();
    return [];
  }
  const { disks } = await json<{ disks: WireDisk[] }>(response);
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

const stepStatuses = new Set<NonNullable<Progress["step_status"]>>([
  "planned",
  "running",
  "skipped",
  "succeeded",
  "failed",
]);

function nonNegativeNumber(value: unknown): number | undefined {
  return typeof value === "number" && Number.isFinite(value) && value >= 0 ? value : undefined;
}

function readStepStatus(value: unknown): Progress["step_status"] {
  return typeof value === "string" && stepStatuses.has(value as NonNullable<Progress["step_status"]>)
    ? (value as NonNullable<Progress["step_status"]>)
    : undefined;
}

function readWorkingCopy(value: unknown): Progress["working_copy"] {
  if (!isRecord(value)) return undefined;
  const bytes = nonNegativeNumber(value.bytes);
  const idleHours = nonNegativeNumber(value.idle_hours);
  return bytes !== undefined && idleHours !== undefined ? { bytes, idle_hours: idleHours } : undefined;
}

function optionalString(value: unknown): string | undefined {
  return typeof value === "string" ? value : undefined;
}

function positiveNumber(value: unknown): number | undefined {
  return typeof value === "number" && Number.isFinite(value) && value > 0 ? value : undefined;
}

function parseProgressRecord(value: Record<string, unknown>): JobUpdate {
  const fraction = nonNegativeNumber(value.fraction);
  const scope = value.fraction_scope;
  const entries: Progress = {
    stage: optionalString(value.stage),
    step: optionalString(value.step),
    step_status: readStepStatus(value.step_status),
    message: optionalString(value.message),
    fraction: fraction !== undefined && fraction <= 1 ? fraction : undefined,
    fraction_scope: scope === "job" || scope === "step" ? scope : undefined,
    bytes_done: nonNegativeNumber(value.bytes_done),
    bytes_total: nonNegativeNumber(value.bytes_total),
    bytes_per_second: positiveNumber(value.bytes_per_second),
    eta_s: nonNegativeNumber(value.eta_s),
    working_copy: readWorkingCopy(value.working_copy),
  };
  return Object.fromEntries(Object.entries(entries).filter(([, entry]) => entry !== undefined));
}

export function readProgress(data: string): JobUpdate {
  const value: unknown = JSON.parse(data);
  if (!isRecord(value)) return {};
  return parseProgressRecord(value);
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
  let pollTimer: ReturnType<typeof setTimeout> | undefined;
  let stopEvents: () => void = () => {};

  const teardown = () => {
    done = true;
    clearTimeout(pollTimer);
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

  const scheduleStatusPoll = () => {
    if (done) return;
    clearTimeout(pollTimer);
    pollTimer = setTimeout(() => {
      if (!done) void reconcile(true);
    }, pollIntervalMs);
  };

  async function reconcile(stopIfUnresolved: boolean) {
    if (done) return;
    if (stopIfUnresolved) pendingStopIfUnresolved = true;
    if (reconciling) return;
    reconciling = true;
    clearTimeout(pollTimer);
    try {
      const response = await desktopFetch(jobPath, { signal: reconcileScope.signal });
      if (done) return;
      if (response.ok) {
        const value: unknown = await response.json().catch(() => undefined);
        if (done) return;
        const status = isRecord(value) ? terminalJobStatus(value.status) : undefined;
        if (status) {
          finish(status);
          return;
        }
        if (isRecord(value) && activeJobStatus(value.status)) {
          if (isRecord(value.progress)) update(parseProgressRecord(value.progress));
          if (pendingStopIfUnresolved) {
            confirmedActiveAfterStop = true;
            pollFailures = 0;
            scheduleStatusPoll();
          }
          return;
        }
        if (pendingStopIfUnresolved) cleanup();
      } else {
        await response.body?.cancel();
        if (done) return;
        if (response.status < 500) {
          cleanup();
        } else if (pendingStopIfUnresolved) {
          if (confirmedActiveAfterStop && pollFailures < DEFAULT_MAX_POLL_FAILURES) {
            pollFailures += 1;
            scheduleStatusPoll();
          } else {
            cleanup();
          }
        }
      }
    } catch {
      if (!done && pendingStopIfUnresolved) {
        if (confirmedActiveAfterStop && pollFailures < DEFAULT_MAX_POLL_FAILURES) {
          pollFailures += 1;
          scheduleStatusPoll();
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
