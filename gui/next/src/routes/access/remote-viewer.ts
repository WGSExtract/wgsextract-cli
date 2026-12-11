import { openBrowserPathPicker, viewerConnectionFile } from "../../../../app/web/src/client/browser-path-picker.ts";
import type { LibraryViewerSession } from "../../../../app/shared/genome-viewer.js";
import { desktopBrowsePicker, desktopFetch } from "../../desktop-api.ts";
import { isRecord } from "../../json.ts";
import { message } from "../../locale.ts";
import { accessText } from "./text.ts";

export type RemoteViewerAction = "status" | "import" | "forget" | "open";
export type RemoteViewerStatus = { id?: string; destination?: string };
export type RemoteViewerProblem =
  | "remoteConfigurationInvalid"
  | "remoteConsentRequired"
  | "remotePathInvalid"
  | "remoteConnectionChanged"
  | "remoteGrantExpired"
  | "remoteUnavailable"
  | "remoteOffline"
  | "invalidLocus"
  | "unsupportedFile"
  | "referenceMissing"
  | "remoteFileChanged";

export type RemoteViewerFailure = { problem: RemoteViewerProblem; networkBlocked?: boolean };
export type RemoteViewerStatusResult = RemoteViewerStatus | RemoteViewerFailure;
export type RemoteViewerOpenPayload = {
  requestID: string;
  id: string;
  path: string;
  index: string;
  reference: string;
  locus: string;
  confirmed: boolean;
};
export type RemoteViewerOpenResult = LibraryViewerSession | { cancelled: true } | RemoteViewerFailure;

const knownProblems = new Set<string>([
  "remoteConfigurationInvalid",
  "remoteConsentRequired",
  "remotePathInvalid",
  "remoteConnectionChanged",
  "remoteGrantExpired",
  "remoteUnavailable",
  "remoteOffline",
  "invalidLocus",
  "unsupportedFile",
  "referenceMissing",
  "remoteFileChanged",
]);

function isRemoteViewerProblem(value: string): value is RemoteViewerProblem {
  return knownProblems.has(value);
}

function isLibraryViewerSession(value: unknown): value is LibraryViewerSession {
  return (
    isRecord(value) &&
    typeof value.id === "string" &&
    value.id.length > 0 &&
    typeof value.locus === "string" &&
    isRecord(value.files) &&
    isRecord(value.files.reference) &&
    Array.isArray(value.files.tracks)
  );
}

function parseFailure(status: number, body: unknown): RemoteViewerFailure {
  const errorText = isRecord(body) && typeof body.error === "string" ? body.error : "";
  const code = isRecord(body) && typeof body.code === "string" ? body.code : "";
  const problem = isRecord(body) && typeof body.problem === "string" ? body.problem : "";
  if (status === 403 && (code === "network_off" || problem === "remoteOffline" || /network mode/i.test(errorText))) {
    return { problem: "remoteOffline", networkBlocked: true };
  }
  for (const candidate of [problem, errorText, code]) {
    if (isRemoteViewerProblem(candidate)) {
      return { problem: candidate, ...(candidate === "remoteOffline" ? { networkBlocked: true } : {}) };
    }
  }
  return { problem: "remoteUnavailable" };
}

async function postRemote(
  action: RemoteViewerAction,
  body: Record<string, unknown>,
  signal?: AbortSignal
): Promise<{ ok: true; data: unknown } | { ok: false; failure: RemoteViewerFailure }> {
  let response: Response;
  let raw: string;
  try {
    response = await desktopFetch(`/api/viewer/remote/${action}`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(body),
      signal,
    });
    raw = await response.text();
  } catch (error) {
    if (signal?.aborted || (!signal && error instanceof DOMException && error.name === "AbortError")) throw error;
    return { ok: false, failure: { problem: "remoteUnavailable" } };
  }
  let data: unknown = {};
  if (raw.trim()) {
    try {
      data = JSON.parse(raw);
    } catch {
      return { ok: false, failure: { problem: "remoteUnavailable" } };
    }
  }
  if (!response.ok) return { ok: false, failure: parseFailure(response.status, data) };
  if (isRecord(data) && typeof data.problem === "string") {
    return { ok: false, failure: parseFailure(response.status, data) };
  }
  return { ok: true, data };
}

function parseStatus(data: unknown): RemoteViewerStatus {
  if (!isRecord(data)) return {};
  const id = typeof data.id === "string" && data.id ? data.id : undefined;
  const destination = typeof data.destination === "string" && data.destination ? data.destination : undefined;
  return id && destination ? { id, destination } : {};
}

export async function remoteViewerStatus(signal?: AbortSignal): Promise<RemoteViewerStatusResult> {
  const result = await postRemote("status", {}, signal);
  return result.ok ? parseStatus(result.data) : result.failure;
}

export async function remoteViewerImport(
  requestID: string,
  title: string,
  signal?: AbortSignal
): Promise<RemoteViewerStatusResult> {
  const body = { requestID, title };
  const result = await postRemote("import", body, signal);
  if (!result.ok) return result.failure;
  if (isRecord(result.data) && (result.data.picker === "browse" || result.data.picker === "manual")) {
    const selection = await openBrowserPathPicker(result.data.picker, {
      title,
      text: (key) => message(`app.${key}`),
      browse: desktopBrowsePicker,
      matchesFile: viewerConnectionFile,
      signal,
    });
    if (!selection || signal?.aborted) return remoteViewerStatus(signal);
    const imported = await postRemote("import", { ...body, selection }, signal);
    return imported.ok ? parseStatus(imported.data) : imported.failure;
  }
  return parseStatus(result.data);
}

export async function remoteViewerForget(signal?: AbortSignal): Promise<RemoteViewerStatusResult> {
  const result = await postRemote("forget", {}, signal);
  return result.ok ? parseStatus(result.data) : result.failure;
}

export async function remoteViewerOpen(
  payload: RemoteViewerOpenPayload,
  signal?: AbortSignal
): Promise<RemoteViewerOpenResult> {
  const result = await postRemote("open", payload, signal);
  if (!result.ok) return result.failure;
  if (isRecord(result.data) && result.data.cancelled === true) return { cancelled: true };
  if (isLibraryViewerSession(result.data)) return result.data;
  return { problem: "remoteUnavailable" };
}

export function remoteTrackName(remotePath: string) {
  const trimmed = remotePath.trim();
  const segments = trimmed.split(/[\\/]/).filter(Boolean);
  return segments.at(-1) ?? trimmed;
}

export function isPlaintextHttpDestination(destination: string | undefined) {
  return Boolean(destination?.trim().toLowerCase().startsWith("http:"));
}

export function remoteViewerProblemMessage(problem: string) {
  const remote = accessText.viewer.remote;
  switch (problem) {
    case "remoteConfigurationInvalid":
      return message("viewer.remoteConfigurationInvalid");
    case "remoteConsentRequired":
      return remote.consentRequired;
    case "remotePathInvalid":
      return remote.pathInvalid;
    case "remoteConnectionChanged":
      return remote.connectionChanged;
    case "remoteGrantExpired":
      return remote.grantExpired;
    case "remoteOffline":
      return remote.offline;
    case "invalidLocus":
      return message("viewer.invalidLocus");
    case "unsupportedFile":
      return accessText.viewer.problems.unsupportedFile;
    case "referenceMissing":
      return remote.referenceInvalid;
    default:
      return message("viewer.remoteUnavailable");
  }
}
