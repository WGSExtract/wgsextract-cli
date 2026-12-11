import type { BrowsePickerListing } from "../../app/shared/types.js";
import { isRecord } from "./json.ts";

/** Same-origin access with the existing desktop credential. Vite has no shell credential.
 * Responses skip the HTTP cache unless `init.cache` opts in. */
export function desktopFetch(path: `/api/${string}` | `/v1/${string}`, init: RequestInit = {}) {
  const url = new URL(path, location.origin);
  if (url.origin !== location.origin || !/^\/(?:api|v1)\//.test(url.pathname)) {
    throw new Error("Expected a same-origin API path");
  }

  const token =
    (window as Window & { __GFC_API_TOKEN__?: string }).__GFC_API_TOKEN__ ??
    document.querySelector<HTMLMetaElement>('meta[name="gfc-api-token"]')?.content;
  const headers = new Headers(init.headers);
  if (token) headers.set("x-gfc-token", token);
  return fetch(url, { ...init, headers, redirect: "error", cache: init.cache ?? "no-store" });
}

/** JSON from a successful, version-matched desktop or preview endpoint. */
export function desktopJson<T>(response: Response): Promise<T> {
  return response.json() as Promise<T>;
}

export async function desktopProblem(response: Response) {
  const body: unknown = await response.json().catch(() => undefined);
  const error = isRecord(body) && isRecord(body.error) ? body.error : undefined;
  return {
    code: typeof error?.code === "string" ? error.code : undefined,
    message: typeof error?.message === "string" ? error.message : undefined,
  };
}

export async function desktopBrowsePicker(url: `/v1/browse?${string}`, signal: AbortSignal) {
  const response = await desktopFetch(url, { signal });
  if (!response.ok) {
    await response.body?.cancel();
    throw new Error("Folder listing unavailable");
  }
  return desktopJson<BrowsePickerListing>(response);
}
