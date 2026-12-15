import { getContext, setContext } from "svelte";
import { useTypesPolicy } from "../../app/shared/policy.ts";
import { isTauriRuntime } from "../../app/web/src/client/platform.ts";
import type { DesktopSettings, Network } from "./settings/api.ts";
import { resolveUseTypeState, type UseTypeState } from "./use-type.ts";

export const desktopWebview = () => isTauriRuntime();

function isIPv4Loopback(host: string): boolean {
  const parts = host.split(".");
  if (parts.length !== 4 || parts[0] !== "127") return false;
  return parts.every((part) => /^(?:0|[1-9]\d{0,2})$/.test(part) && Number(part) <= 255);
}

export function isLocalDesktopHost(hostname?: string): boolean {
  const raw = hostname !== undefined ? hostname : typeof window !== "undefined" ? window.location?.hostname : undefined;
  if (typeof raw !== "string") return false;
  const host = raw.trim().toLowerCase();
  if (!host) return false;
  return host === "localhost" || host === "::1" || host === "[::1]" || isIPv4Loopback(host);
}

const locationKey = Symbol("desktop location");
type DesktopLocation = {
  remote: () => boolean;
  localDesktop: () => boolean;
  installed: boolean;
  useType: () => UseTypeState;
  network?: () => Network | undefined;
  patchSettings?: (patch: Partial<DesktopSettings>) => void;
  hasJobs?: () => boolean;
};

type DesktopLocationInput = {
  installed: boolean;
  remote?: () => boolean;
  settings: () => DesktopSettings | undefined;
  settingsStatus?: () => "loading" | "ready" | "error";
  settingsError?: () => boolean;
  patchSettings?: (patch: Partial<DesktopSettings>) => void;
  jobs?: { readonly hasActive: boolean };
};

export function setDesktopLocation({
  installed,
  remote,
  settings,
  settingsStatus,
  settingsError,
  patchSettings,
  jobs,
}: DesktopLocationInput) {
  const isRemote = () => Boolean(remote?.()) || settings()?.remote === true;
  setContext<DesktopLocation>(locationKey, {
    installed,
    remote: isRemote,
    localDesktop: () => !isRemote() && (desktopWebview() || isLocalDesktopHost()),
    useType: () =>
      resolveUseTypeState({
        installed,
        settings: settings(),
        settingsStatus: settingsStatus?.(),
        settingsError: settingsError?.() ?? false,
      }),
    network: () => settings()?.network,
    patchSettings,
    hasJobs: jobs ? () => jobs.hasActive : undefined,
  });
}

export function desktopLocation() {
  return (
    getContext<DesktopLocation>(locationKey) ?? {
      remote: () => false,
      localDesktop: () => desktopWebview() || isLocalDesktopHost(),
      installed: false,
      useType: () => ({ status: "ready" as const, useType: useTypesPolicy().default_use_type }),
    }
  );
}

export async function startDesktopReads(
  settings: (() => Promise<void>) | undefined,
  library: () => Promise<unknown>,
  jobs: () => void,
  signal: AbortSignal
) {
  await settings?.();
  if (signal.aborted) return;
  await library();
  if (!signal.aborted) jobs();
}
