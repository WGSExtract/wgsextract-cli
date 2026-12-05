/** Same-origin access with the existing desktop credential. Vite has no shell credential. */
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
  return fetch(url, { ...init, headers, redirect: "error", cache: "no-store" });
}
