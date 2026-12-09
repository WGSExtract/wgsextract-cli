import { desktopFetch, desktopJson } from "../desktop-api.ts";
import { desktopToken, HttpStatusError } from "./api.ts";

export const MIN_REMOTE_PASSWORD_LENGTH = 8;
export const MAX_REMOTE_PASSWORD_LENGTH = 256;

/** A refused remote-access settings change, with the server's error code when it sent one. */
export class RemoteAccessConfigError extends HttpStatusError {
  readonly code: string | undefined;
  constructor(status: number, message: string, code: string | undefined) {
    super(status, message);
    this.code = code;
  }
}

export interface RemoteSessionInfo {
  id: string;
  device: string;
  createdAt: string;
  lastSeenAt: string;
  expiresAt: string;
}

export interface RemoteAccessUrl {
  url: string;
  kind: "tailscale" | "lan" | "hostname";
}

export interface RemoteSignOutControl {
  signOut: (ended?: boolean) => void;
  busy: boolean;
  error: boolean;
}

export interface DesktopRemoteAccessStatus {
  enabled: boolean;
  hasPassword: boolean;
  remote: false;
  hostName?: string;
  sessions: RemoteSessionInfo[];
  /** A sign-out removed a device here but couldn't be saved yet; Sign out all retries the save. */
  pendingRevocations?: boolean;
  /** The signed-in devices file can't be read, so its devices aren't listed; Sign out all replaces it. */
  sessionsUnreadable?: boolean;
  remoteListening?: boolean;
  remotePort?: number;
  remoteUrls?: RemoteAccessUrl[];
  remoteError?: string;
}

export interface ClientRemoteAccessStatus {
  enabled: boolean;
  authenticated: boolean;
  remote: true;
  hostName?: string;
  session?: RemoteSessionInfo;
}

export type RemoteLoginOutcome =
  | { ok: true; session: RemoteSessionInfo }
  | { ok: false; kind: "wrong_password" | "rate_limited" | "disabled" | "failed"; retryAfterSeconds?: number };

export function isRemoteAccessClient(): boolean {
  if (desktopToken()) return false;
  return document.querySelector<HTMLMetaElement>('meta[name="wgse-remote-access"]')?.content === "1";
}

export async function readDesktopRemoteAccessStatus(signal?: AbortSignal): Promise<DesktopRemoteAccessStatus> {
  const response = await desktopFetch("/api/remote-access/status", { signal });
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return desktopJson<DesktopRemoteAccessStatus>(response);
}

export async function readClientRemoteAccessStatus(
  signal?: AbortSignal
): Promise<ClientRemoteAccessStatus | { disabled: true }> {
  const response = await desktopFetch("/api/remote-access/status", { signal });
  if (response.status === 403) {
    await response.body?.cancel();
    return { disabled: true };
  }
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return desktopJson<ClientRemoteAccessStatus>(response);
}

export async function loginRemoteAccess(password: string, signal?: AbortSignal): Promise<RemoteLoginOutcome> {
  try {
    const response = await desktopFetch("/api/remote-access/login", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ password }),
      signal,
    });
    if (response.ok) {
      const data = await desktopJson<{ authenticated?: boolean; session?: RemoteSessionInfo }>(response);
      if (data.authenticated && data.session) return { ok: true, session: data.session };
      return { ok: false, kind: "failed" };
    }
    if (response.status === 401) {
      await response.body?.cancel();
      return { ok: false, kind: "wrong_password" };
    }
    if (response.status === 403) {
      await response.body?.cancel();
      return { ok: false, kind: "disabled" };
    }
    if (response.status === 429) {
      const body = (await response.json().catch(() => undefined)) as { retryAfterSeconds?: unknown } | undefined;
      const headerRetry = Number(response.headers.get("retry-after"));
      const retryAfterSeconds =
        typeof body?.retryAfterSeconds === "number"
          ? body.retryAfterSeconds
          : Number.isFinite(headerRetry) && headerRetry > 0
            ? headerRetry
            : 60;
      return { ok: false, kind: "rate_limited", retryAfterSeconds };
    }
    await response.body?.cancel();
    return { ok: false, kind: "failed" };
  } catch {
    return { ok: false, kind: "failed" };
  }
}

export async function logoutRemoteAccess(): Promise<void> {
  const response = await desktopFetch("/api/remote-access/logout", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({}),
  });
  if (!response.ok) {
    await response.body?.cancel();
    throw new HttpStatusError(response.status);
  }
}

export async function updateRemoteAccessConfig(
  payload:
    { action: "enable"; password: string } | { action: "change_password"; password: string } | { action: "disable" }
): Promise<{
  enabled: boolean;
  hasPassword: boolean;
  sessions: RemoteSessionInfo[];
  remoteListening?: boolean;
  remotePort?: number;
  remoteUrls?: RemoteAccessUrl[];
  remoteError?: string;
}> {
  const response = await desktopFetch("/api/remote-access/config", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    const body = (await response.json().catch(() => undefined)) as { error?: unknown; code?: unknown } | undefined;
    throw new RemoteAccessConfigError(
      response.status,
      typeof body?.error === "string" && body.error.trim() ? body.error : `HTTP ${response.status}`,
      typeof body?.code === "string" ? body.code : undefined
    );
  }
  return desktopJson(response);
}

export async function revokeRemoteSession(
  target: { id: string } | { all: true }
): Promise<{ sessions: RemoteSessionInfo[]; pendingRevocations?: boolean; sessionsUnreadable?: boolean }> {
  const response = await desktopFetch("/api/remote-access/sessions/revoke", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(target),
  });
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return desktopJson(response);
}
