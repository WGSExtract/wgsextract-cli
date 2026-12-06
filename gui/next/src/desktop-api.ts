import { isRecord } from "./json.ts";
import { sessionAuthHeaders } from "./settings/api.ts";

/** Same-origin access with the existing desktop or phone credential. Vite has no shell credential. */
export function desktopFetch(path: `/api/${string}` | `/v1/${string}`, init: RequestInit = {}) {
  const url = new URL(path, location.origin);
  if (url.origin !== location.origin || !/^\/(?:api|v1)\//.test(url.pathname)) {
    throw new Error("Expected a same-origin API path");
  }

  const headers = new Headers(init.headers);
  for (const [name, value] of Object.entries(sessionAuthHeaders())) headers.set(name, value);
  return fetch(url, { ...init, headers, redirect: "error", cache: "no-store" });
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
