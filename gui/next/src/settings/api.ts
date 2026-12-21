import type { PolicyUseType } from "../../../app/shared/policy.ts";
import type { PathPickResponse } from "../../../app/shared/types.js";
import { openBrowserPathPicker } from "../../../app/web/src/client/browser-path-picker.ts";
import { message } from "../locale.ts";
import {
  DEFAULT_REQUEST_TIMEOUT_MS,
  DesktopApiError,
  desktopBrowsePicker,
  desktopFetch,
  desktopProblem,
  desktopToken,
  invalidateDesktopManifest,
  notifyUnauthorized,
  readDesktopManifest,
} from "../desktop-api.ts";
import { holdLocalWork } from "./local-work.ts";
import type { WorkingCopyPolicy } from "../working-copies.ts";
import type { FolderSetting, StoragePlacement } from "./folders.ts";
import type { RemoteSessionInfo } from "./remote-access-api.ts";

export type Theme = "system" | "light" | "dark";
export const bytesPerMiB = 1024 ** 2;
export type Mode = "automatic" | "full" | "low" | "off";
export type Network = {
  consent: "pending" | "accepted" | "deferred";
  mode: Mode;
  detectedCost: "constrained" | "unconstrained" | "unknown";
  allowUpdateChecks: boolean;
};
export type DesktopSettings = {
  path: string;
  target: string;
  displayPath?: string;
  values: Partial<Record<FolderSetting, string>> & {
    use_type?: PolicyUseType;
    atomic_outputs?: boolean;
    keep_awake: boolean;
    server_max_jobs?: number;
    server_job_history_min_jobs?: number;
    server_job_history_max_bytes?: number;
    working_copies?: WorkingCopyPolicy;
    working_copy_dir?: string;
    working_copy_max_size?: number;
    working_copy_idle_hours?: number;
  };
  jobHistoryLabels?: Record<string, string>;
  workingCopyLabels?: Record<string, string>;
  parityLabels?: Record<string, string>;
  workspace: string;
  workspaceLabel?: string;
  workspaceFreeBytes?: number;
  workspaceDefault?: string;
  bundleWorkspace: string;
  allowedRoots?: string[];
  allowedRootLabels?: string[];
  allowedRootsAccessOnly?: boolean;
  rootsRestartRequired?: boolean;
  workspaceRevision?: string;
  setupRevision?: number;
  bundleGeneration?: number;
  autoRunSetup?: boolean;
  setupLabels?: Record<string, string>;
  appVersion?: string;
  appVersionDev?: boolean;
  bundleVersion?: string;
  daemonVersion?: string;
  cliVersion?: string;
  hostName?: string;
  remote?: boolean;
  remoteSession?: RemoteSessionInfo;
  ui: "classic" | "next";
  colorTheme?: Theme;
  useNamesInLinks?: boolean;
  healthTasksAcknowledged?: boolean;
  healthTasksConsentVersion?: number;
  dismissedJobIDs?: string[];
  network: Network;
};

export { desktopToken };

function revisionHeaders(revision?: string): Record<string, string> {
  return {
    "content-type": "application/json",
    ...(revision !== undefined ? { "x-wgse-workspace-revision": revision } : {}),
  };
}

export class HttpStatusError extends DesktopApiError {
  constructor(status: number, message = `HTTP ${status}`, code?: string) {
    super(status, { message, code });
  }
}

export class DesktopResponseError extends DesktopApiError {
  constructor(message: string, status?: number, code?: string) {
    super(status ?? 0, { message, code });
  }
}

export function isAuthStatusError(error: unknown): boolean {
  return Boolean(
    error && typeof error === "object" && "status" in error && (error as { status?: unknown }).status === 401
  );
}

// Adding a settings endpoint requires choosing its lifetime. null leaves cancellation
// to the caller and daemon; a fetch deadline also aborts the response body.
export const desktopTimeoutMs = {
  "state/save": DEFAULT_REQUEST_TIMEOUT_MS,
  "ui-preference": DEFAULT_REQUEST_TIMEOUT_MS,
  "network-settings": DEFAULT_REQUEST_TIMEOUT_MS,
  "open-bundle-workspace": DEFAULT_REQUEST_TIMEOUT_MS,
  "next/setup": DEFAULT_REQUEST_TIMEOUT_MS,
  "next/setup/job-server": DEFAULT_REQUEST_TIMEOUT_MS,
  "next/settings": DEFAULT_REQUEST_TIMEOUT_MS,
  "next/settings/save": DEFAULT_REQUEST_TIMEOUT_MS,
  "next/problem-report/open": DEFAULT_REQUEST_TIMEOUT_MS,
  "next/problem-report/preview": null, // CLI preview has its own 30 s limit.
  "next/settings/allowed-roots": null, // Applying roots can restart the job server.
  "path/pick": null, // The native dialog waits for the user for up to five minutes.
  // Usage walks the workspace; placement only classifies paths.
  "next/settings/storage": (body: object) =>
    "usage" in body && body.usage === true ? null : DEFAULT_REQUEST_TIMEOUT_MS,
  // Only the history read skips the daemon's 45 s tool probe.
  "next/tools": (body: object) =>
    "cachedOnly" in body && body.cachedOnly === true ? DEFAULT_REQUEST_TIMEOUT_MS : null,
};

async function post(
  path: string,
  body: object,
  options: { timeoutMs: number | null; signal?: AbortSignal; revision?: string }
) {
  const { signal, revision, timeoutMs } = options;
  const response = await desktopFetch(`/api/${path}`, {
    method: "POST",
    headers: revisionHeaders(revision),
    body: JSON.stringify(body),
    signal,
    timeoutMs,
  });
  if (!response.ok) {
    if (response.status === 401) notifyUnauthorized();
    const problem = await desktopProblem(response);
    if (problem.message) throw new DesktopResponseError(problem.message, response.status, problem.code);
    throw new HttpStatusError(response.status, `HTTP ${response.status}`, problem.code);
  }
  return response;
}

export async function desktop<T>(
  path: keyof typeof desktopTimeoutMs,
  body: object = {},
  signal?: AbortSignal,
  revision?: string
): Promise<T> {
  const lifetime = desktopTimeoutMs[path];
  const timeoutMs = typeof lifetime === "function" ? lifetime(body) : lifetime;
  return (await post(path, body, { signal, revision, timeoutMs })).json() as Promise<T>;
}

export async function saveDesktopState<T = void>(
  state: Record<string, unknown>,
  bundleGeneration?: number,
  signal?: AbortSignal
): Promise<T> {
  let generation = bundleGeneration;
  if (generation === undefined) {
    try {
      const manifest = await readDesktopManifest<{ bundleGeneration?: unknown }>(signal, { fresh: true });
      if (typeof manifest.bundleGeneration === "number") generation = manifest.bundleGeneration;
    } catch (error) {
      if (signal?.aborted) throw error;
    }
  }
  try {
    const result = await desktop<T>("state/save", { bundleGeneration: generation ?? 0, state }, signal);
    invalidateDesktopManifest();
    return result;
  } catch (error) {
    if (error instanceof HttpStatusError && error.status === 412) {
      invalidateDesktopManifest();
    } else if (error instanceof DesktopResponseError && error.status === 412) {
      invalidateDesktopManifest();
    }
    throw error;
  }
}

let uiWrite = Promise.resolve();

export function saveUIPreference(ui: DesktopSettings["ui"]) {
  const write = uiWrite.then(async () => {
    await desktop("ui-preference", { ui });
  });
  uiWrite = write.catch(() => {});
  return write;
}

export async function pickFolder(title: string, defaultPath?: string) {
  return (await requestFolderPick(title, defaultPath, false))?.path;
}

export type AllowedFolderPick = { folder: string; confirmedCanonicalPath: string };

export async function pickAllowedFolder(
  title: string,
  defaultPath?: string,
  signal?: AbortSignal
): Promise<AllowedFolderPick | undefined> {
  const picked = await requestFolderPick(title, defaultPath, true, signal);
  if (!picked?.path) return;
  if (!picked.canonicalPath) throw new Error("Folder to confirm is missing");
  return { folder: picked.path, confirmedCanonicalPath: picked.canonicalPath };
}

async function requestFolderPick(
  title: string,
  defaultPath: string | undefined,
  newRoot: boolean,
  signal?: AbortSignal
) {
  const body = { kind: "directory", title, defaultPath, ...(newRoot ? { newRoot } : {}) };
  const result = await desktop<PathPickResponse>("path/pick", body, signal);
  if (!result.picker) return result.cancelled ? undefined : result;
  const selection = await openBrowserPathPicker(result.picker, {
    title,
    text: (key) => message(`app.${key}`),
    browse: desktopBrowsePicker,
    directory: true,
    signal,
  });
  if (!selection || signal?.aborted) return;
  const picked = await desktop<PathPickResponse>("path/pick", { ...body, selection }, signal);
  return picked.cancelled ? undefined : picked;
}

export async function candidatePlacement(candidate: string, revision?: string) {
  try {
    const result = await desktop<{ placement: { candidate: StoragePlacement } }>(
      "next/settings/storage",
      { candidate },
      AbortSignal.timeout(12_000),
      revision
    );
    return result.placement.candidate;
  } catch {
    return undefined;
  }
}

type MoveEvent =
  | { type: "progress"; percent: number }
  | { type: "error"; error: string }
  | { type: "complete"; remainingSource?: string };

export function moveWorkspace(
  folder: string | null,
  revision: string | undefined,
  progress: (percent: number) => void,
  setting?: { key: FolderSetting; expected: { path: string; target: string; value: string } }
) {
  return holdLocalWork(() => readWorkspaceMove(folder, revision, progress, setting));
}

async function readWorkspaceMove(
  folder: string | null,
  revision: string | undefined,
  progress: (percent: number) => void,
  setting?: { key: FolderSetting; expected: { path: string; target: string; value: string } }
) {
  const response = await post(
    "workspace-location/move",
    { folder, ...(setting && { controlID: "wgs_settings", ...setting }) },
    // Aborting the progress stream cancels the move and triggers rollback.
    { revision, timeoutMs: null }
  );
  if (!response.body) throw new Error("Missing workspace move status");
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  let result: Extract<MoveEvent, { type: "complete" }> | undefined;
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += value;
      const lines = buffer.split("\n");
      buffer = lines.pop() ?? "";
      for (const line of lines) {
        if (!line.trim()) continue;
        const event = JSON.parse(line) as MoveEvent;
        if (event.type === "progress") progress(event.percent);
        if (event.type === "error") throw new DesktopResponseError(event.error);
        if (event.type === "complete") result = event;
      }
    }
  } finally {
    await reader.cancel().catch(() => undefined);
    reader.releaseLock();
  }
  if (!result) throw new Error("Missing workspace move status");
  return result;
}

export const moveReceiptKey = "wgse-workspace-move-receipt";

export function rememberMoveReceipt(remainingSource?: string) {
  try {
    sessionStorage.setItem(moveReceiptKey, remainingSource ?? "");
    return true;
  } catch {
    return !remainingSource;
  }
}

export type ToolCheckProgress = {
  checked: number;
  total: number;
  group?: "mandatory" | "optional";
  fraction?: number;
};

type ToolCheckEvent = ({ type: "progress" } & ToolCheckProgress) | { type: "complete"; inventory: Inventory };

export async function checkToolInventory(
  diagnostics: boolean,
  signal?: AbortSignal,
  revision?: string,
  onProgress?: (progress: ToolCheckProgress) => void,
  force = false
): Promise<Inventory> {
  const response = await desktopFetch("/api/next/tools", {
    method: "POST",
    headers: {
      ...revisionHeaders(revision),
      accept: "application/x-ndjson, application/json",
    },
    body: JSON.stringify(force ? { diagnostics, force: true } : { diagnostics }),
    signal,
    timeoutMs: null,
  });
  if (!response.ok) {
    if (response.status === 401) notifyUnauthorized();
    const problem = await desktopProblem(response);
    if (problem.message) throw new DesktopResponseError(problem.message, response.status, problem.code);
    throw new HttpStatusError(response.status, `HTTP ${response.status}`, problem.code);
  }
  const contentType = response.headers.get("content-type")?.toLowerCase() ?? "";
  if (!contentType.includes("application/x-ndjson") || !response.body) {
    return (await response.json()) as Inventory;
  }
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  let inventory: Inventory | undefined;
  try {
    for (;;) {
      const { value, done } = await reader.read();
      const lines = (buffer + (value ?? "")).split("\n");
      buffer = done ? "" : (lines.pop() ?? "");
      for (const line of lines) {
        if (!line.trim()) continue;
        const event = JSON.parse(line) as ToolCheckEvent;
        if (event.type === "progress") {
          onProgress?.({
            checked: event.checked,
            total: event.total,
            group: event.group,
            fraction: event.fraction,
          });
        } else if (event.type === "complete") {
          inventory = event.inventory;
        }
      }
      if (done) break;
    }
  } finally {
    await reader.cancel().catch(() => undefined);
    reader.releaseLock();
  }
  return inventory ?? { status: "check_failed" };
}

export type Tool = {
  name: string;
  group: "mandatory" | "optional";
  status: "installed" | "missing" | "blocked" | "unavailable";
  version?: string;
  location?: string;
  note?: string;
  environment?: string;
  canInstall?: boolean;
  canUninstall?: boolean;
  licenseAcceptanceRequired?: boolean;
  license?: { name: string; terms: string; url: string };
  provenance?: { summary: string; source: string; organization: string; license: string };
  environmentTools?: string[];
  downloadSize?: string;
};
export type Inventory = { checkedAt?: string } & (
  | { status: "ok"; cliVersion?: string; tools: Tool[] }
  | { status: "runtime_unavailable" | "check_rejected" | "check_failed" | "check_timed_out" }
);

// Settings history is user-editable; do not render an unchecked saved record.
export function isLastToolsCheck(value: unknown): value is Inventory {
  if (!value || typeof value !== "object" || !("status" in value) || !("checkedAt" in value)) return false;
  if (
    typeof value.checkedAt !== "string" ||
    !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$/.test(value.checkedAt) ||
    !Number.isFinite(new Date(value.checkedAt).getTime())
  )
    return false;
  if (value.status === "ok") {
    return (
      "tools" in value &&
      Array.isArray(value.tools) &&
      value.tools.every(
        (tool: unknown) =>
          tool !== null &&
          typeof tool === "object" &&
          "name" in tool &&
          typeof tool.name === "string" &&
          "group" in tool &&
          (tool.group === "mandatory" || tool.group === "optional") &&
          "status" in tool &&
          typeof tool.status === "string" &&
          ["installed", "missing", "blocked", "unavailable"].includes(tool.status)
      )
    );
  }
  return (
    typeof value.status === "string" &&
    ["runtime_unavailable", "check_rejected", "check_failed", "check_timed_out"].includes(value.status)
  );
}

export const toolsInventoryChanged = "wgse:tools-inventory-changed";
let lastToolsCache: { token: string; inventory: Inventory } | undefined;

export function cachedToolsInventory(): Inventory | undefined {
  const token = desktopToken();
  return lastToolsCache?.token === token ? lastToolsCache.inventory : undefined;
}

export function rememberToolsInventory(inventory: Inventory) {
  lastToolsCache = { token: desktopToken(), inventory };
  if (typeof window !== "undefined") window.dispatchEvent(new Event(toolsInventoryChanged));
}
