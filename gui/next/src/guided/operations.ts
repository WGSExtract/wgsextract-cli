export type Parameters = Record<string, string | number | boolean>;

export function guidedRoute(route: string): { personId?: string } | undefined {
  const [task, personId, extra] = route.split("/");
  if (extra !== undefined || task !== "dna-test") return;
  return { personId };
}

export function localPath(value: string) {
  return /^(?:\/(?![/\\])|[a-z]:[/\\](?![/\\]))/i.test(value.trim());
}

function headers(): Record<string, string> {
  const token = (window as Window & { __GFC_API_TOKEN__?: string }).__GFC_API_TOKEN__
    ?? document.querySelector<HTMLMetaElement>('meta[name="gfc-api-token"]')?.content;
  return token ? { "content-type": "application/json", "x-gfc-token": token } : { "content-type": "application/json" };
}

export class RequestError extends Error {
  readonly status: number;
  readonly code?: string;

  constructor(status: number, code?: string) {
    super(`Request failed (${status})`);
    this.status = status;
    this.code = code;
  }
}

export async function request(path: string, init?: RequestInit): Promise<unknown> {
  const response = await fetch(path, { ...init, headers: headers(), redirect: "error", cache: "no-store" });
  const value: unknown = await response.json().catch(() => undefined);
  if (!response.ok) {
    const body = value as { error?: { code?: string } } | undefined;
    throw new RequestError(response.status, body?.error?.code);
  }
  return value;
}

export async function offersOperation(op: string, signal: AbortSignal): Promise<boolean> {
  try {
    const value = await request(`/v1/ops/${op}`, { signal }) as { op?: string; params?: { properties?: unknown } } | undefined;
    if (value?.op === op && value.params?.properties) return true;
    throw new Error("Missing operation schema");
  } catch (error) {
    if (error instanceof RequestError && error.status === 404) return false;
    throw error;
  }
}

export async function startOperation(op: string, params: Parameters): Promise<string> {
  const value = await request(`/v1/ops/${op}`, { method: "POST", body: JSON.stringify(params) });
  if (!value || typeof value !== "object" || !("id" in value) || typeof value.id !== "string" || !value.id) {
    throw new Error("Missing job ID");
  }
  return value.id;
}

export const jobLink = (id: string) => `#jobs/${encodeURIComponent(id)}`;
