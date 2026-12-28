import type { LibraryRootDiagnostic, OnlineOnlyDisclosure } from "../../app/shared/generated/server-transport.ts";
import type { BrowsePickerListing } from "../../app/shared/types.js";
import { readDownloadConsent, type DownloadConsent } from "./jobs/consent.ts";
import { isRecord } from "./json.ts";

export const DEFAULT_REQUEST_TIMEOUT_MS = 20_000;

export type ApiPath = `/api/${string}` | `/v1/${string}`;

export interface DesktopFetchInit extends RequestInit {
  /** Override the shell token (`false` omits `x-gfc-token`, e.g. demo mode). */
  token?: string | false;
  /** Optional request timeout in milliseconds; pass `null` or `0` to disable (e.g. streams). */
  timeoutMs?: number | null;
}

export interface DesktopRequestInit extends DesktopFetchInit, DesktopResponseOptions {
  /** JSON body to serialize with `content-type: application/json`. */
  json?: unknown;
}

export interface DesktopProblem {
  code?: string;
  reason?: string;
  message?: string;
  field?: string;
  path?: string;
  deleted?: string[];
  consent?: DownloadConsent;
  onlineOnly?: OnlineOnlyDisclosure;
  folderDiagnostic?: LibraryRootDiagnostic;
}

interface DesktopResponseOptions {
  /** Override the registered global unauthorized hook for this request. */
  onUnauthorized?: () => void;
  errorFromProblem?: (status: number, problem: DesktopProblem) => DesktopApiError;
}

export class DesktopApiError extends Error {
  readonly status: number;
  readonly code?: string;
  readonly reason?: string;
  readonly field?: string;
  readonly path?: string;
  readonly deleted?: string[];
  readonly consent?: DownloadConsent;
  readonly onlineOnly?: OnlineOnlyDisclosure;
  readonly folderDiagnostic?: LibraryRootDiagnostic;

  constructor(status: number, options: DesktopProblem = {}) {
    super(options.message ?? `Request failed (${status})`);
    this.status = status;
    this.code = options.code;
    this.reason = options.reason;
    this.field = options.field;
    this.path = options.path;
    this.deleted = options.deleted;
    this.consent = options.consent;
    this.onlineOnly = options.onlineOnly;
    this.folderDiagnostic = options.folderDiagnostic;
  }
}

let unauthorizedHandler: (() => void) | undefined;

/** Register a single global 401 unauthorized hook for all desktop API requests. */
export function registerUnauthorizedHandler(handler: (() => void) | undefined): () => void {
  const previous = unauthorizedHandler;
  unauthorizedHandler = handler;
  return () => {
    if (unauthorizedHandler === handler) unauthorizedHandler = previous;
  };
}

export function notifyUnauthorized(onUnauthorized?: () => void) {
  if (onUnauthorized) {
    onUnauthorized();
    return;
  }
  unauthorizedHandler?.();
}

export function desktopToken(): string {
  const fromWindow =
    typeof window !== "undefined" ? (window as Window & { __GFC_API_TOKEN__?: string }).__GFC_API_TOKEN__ : undefined;
  const fromMeta =
    typeof document !== "undefined"
      ? document.querySelector<HTMLMetaElement>('meta[name="gfc-api-token"]')?.content
      : undefined;
  return fromWindow ?? fromMeta ?? "";
}

export function readOnlineOnlyDisclosure(value: unknown): OnlineOnlyDisclosure | undefined {
  if (!value || typeof value !== "object" || !("files" in value) || !("digest" in value)) return;
  const { files, digest } = value;
  const references: unknown = "references" in value ? value.references : [];
  const names = (list: unknown): list is string[] =>
    Array.isArray(list) && list.every((name) => typeof name === "string");
  if (names(files) && names(references) && typeof digest === "string" && /^[a-f0-9]{64}$/.test(digest))
    return { files, references, digest };
}

function combineSignalWithTimeout(signal: AbortSignal | null | undefined, timeoutMs: number | null | undefined) {
  if (!timeoutMs || timeoutMs <= 0 || typeof AbortSignal.timeout !== "function") return signal ?? undefined;
  const deadline = AbortSignal.timeout(timeoutMs);
  if (!signal) return deadline;
  return typeof AbortSignal.any === "function" ? AbortSignal.any([signal, deadline]) : signal;
}

/** Same-origin access with the existing desktop credential. Vite has no shell credential.
 * Responses skip the HTTP cache unless `init.cache` opts in. */
export function desktopFetch(path: ApiPath, init: DesktopFetchInit = {}) {
  const hasLocation = typeof location !== "undefined" && typeof location.origin === "string";
  const baseOrigin = hasLocation ? location.origin : "http://localhost";
  const url = new URL(path, baseOrigin);
  if (url.origin !== baseOrigin || !/^\/(?:api|v1)\//.test(url.pathname)) {
    throw new Error("Expected a same-origin API path");
  }

  const { token: tokenOption, timeoutMs, ...rest } = init;
  const token = tokenOption === false ? "" : (tokenOption ?? desktopToken());
  const headers = new Headers(rest.headers);
  if (token) headers.set("x-gfc-token", token);
  const signal = combineSignalWithTimeout(rest.signal, timeoutMs);
  return fetch(hasLocation ? url : path, {
    ...rest,
    headers,
    signal,
    redirect: "error",
    cache: rest.cache ?? "no-store",
  });
}

/** JSON from a successful, version-matched desktop or preview endpoint. */
export function desktopJson<T>(response: Response): Promise<T> {
  return response.json() as Promise<T>;
}

/** Parse a structured error payload from a failed `/api/*` or `/v1/*` response. */
export async function desktopProblem(response: Response): Promise<DesktopProblem> {
  const body: unknown = await response.json().catch(() => undefined);
  if (!isRecord(body)) return {};
  const nested = isRecord(body.error) ? body.error : undefined;
  const flatMessage = typeof body.error === "string" && body.error.trim() ? body.error.trim() : undefined;
  const flatCode = typeof body.code === "string" && body.code.trim() ? body.code.trim() : undefined;
  const nestedCode = typeof nested?.code === "string" && nested.code.trim() ? nested.code.trim() : undefined;
  const nestedMessage =
    typeof nested?.message === "string" && nested.message.trim() ? nested.message.trim() : undefined;
  const field = typeof nested?.field === "string" ? nested.field : undefined;
  const path = typeof nested?.path === "string" ? nested.path : undefined;
  const deleted = nested?.deleted ?? body.deleted;
  const rawOnlineOnly = body.online_only ?? nested?.online_only;
  const diagnostic = isRecord(body.folder_diagnostic) ? body.folder_diagnostic : undefined;
  const reason = diagnostic?.reason;
  const folderDiagnostic: LibraryRootDiagnostic | undefined =
    reason === "link" || reason === "missing" || reason === "unreadable"
      ? {
          reason,
          ...(typeof diagnostic?.root === "string" ? { root: diagnostic.root } : {}),
          ...(typeof diagnostic?.suggested_folder === "string"
            ? { suggested_folder: diagnostic.suggested_folder }
            : {}),
        }
      : undefined;
  return {
    code: nestedCode ?? flatCode,
    ...(typeof nested?.reason === "string" ? { reason: nested.reason } : {}),
    message: nestedMessage ?? flatMessage,
    field,
    path,
    ...(Array.isArray(deleted) && deleted.every((item) => typeof item === "string") ? { deleted } : {}),
    consent: readDownloadConsent(body.consent),
    onlineOnly: readOnlineOnlyDisclosure(rawOnlineOnly),
    folderDiagnostic,
  };
}

/** Check a response after the caller has handled any special statuses (such as 304 or 416). */
export async function checkDesktopResponse(
  response: Response,
  { onUnauthorized, errorFromProblem }: DesktopResponseOptions = {}
): Promise<Response> {
  if (!response.ok) {
    if (response.status === 401) notifyUnauthorized(onUnauthorized);
    const problem = await desktopProblem(response);
    throw errorFromProblem?.(response.status, problem) ?? new DesktopApiError(response.status, problem);
  }
  return response;
}

/** Canonical checked request helper with the default timeout. */
export async function desktopRequest(path: ApiPath, init: DesktopRequestInit = {}): Promise<Response> {
  const {
    json,
    onUnauthorized,
    errorFromProblem,
    timeoutMs = DEFAULT_REQUEST_TIMEOUT_MS,
    headers: rawHeaders,
    ...rest
  } = init;
  const headers = new Headers(rawHeaders);
  const body = json !== undefined ? JSON.stringify(json) : rest.body;
  if (json !== undefined && !headers.has("content-type")) {
    headers.set("content-type", "application/json");
  }
  const response = await desktopFetch(path, { ...rest, headers, body, timeoutMs });
  return checkDesktopResponse(response, { onUnauthorized, errorFromProblem });
}

let cachedManifest: { promise: Promise<unknown>; expiresAt: number } | undefined;
const MANIFEST_CACHE_TTL_MS = 10_000;

export function invalidateDesktopManifest() {
  cachedManifest = undefined;
}

/** Shared `/api/manifest` read so language, viewer labels, and state saves avoid duplicate fetches. */
export async function readDesktopManifest<T>(signal?: AbortSignal, options: { fresh?: boolean } = {}): Promise<T> {
  if (signal?.aborted) throw signal.reason ?? new DOMException("Aborted", "AbortError");
  const now = Date.now();
  if (options.fresh || !cachedManifest || cachedManifest.expiresAt <= now) {
    const promise: Promise<unknown> = desktopRequest("/api/manifest").then(desktopJson);
    promise.catch(() => {
      if (cachedManifest?.promise === promise) cachedManifest = undefined;
    });
    cachedManifest = { promise, expiresAt: now + MANIFEST_CACHE_TTL_MS };
  }
  const active = cachedManifest.promise as Promise<T>;
  if (!signal) return active;
  return new Promise<T>((resolve, reject) => {
    const onAbort = () =>
      reject(signal.reason instanceof Error ? signal.reason : new DOMException("Aborted", "AbortError"));
    signal.addEventListener("abort", onAbort, { once: true });
    active.then(
      (value) => {
        signal.removeEventListener("abort", onAbort);
        resolve(value);
      },
      (error: unknown) => {
        signal.removeEventListener("abort", onAbort);
        reject(error instanceof Error ? error : new Error(String(error)));
      }
    );
  });
}

export async function desktopBrowsePicker(url: `/v1/browse?${string}`, signal: AbortSignal) {
  const response = await desktopRequest(url, { signal });
  return desktopJson<BrowsePickerListing>(response);
}
