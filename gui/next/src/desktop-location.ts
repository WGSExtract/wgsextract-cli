import { getContext, setContext } from "svelte";
import { isTauriRuntime } from "../../app/web/src/client/platform.ts";
import type { DesktopSettings, Network } from "./settings/api.ts";

export const desktopWebview = () => isTauriRuntime();

const locationKey = Symbol("desktop location");
type DesktopLocation = {
  remote: () => boolean;
  installed: boolean;
  network?: () => Network | undefined;
  patchSettings?: (patch: Partial<DesktopSettings>) => void;
  hasJobs?: () => boolean;
};

type DesktopLocationInput = {
  installed: boolean;
  settings: () => DesktopSettings | undefined;
  patchSettings?: (patch: Partial<DesktopSettings>) => void;
  jobs?: { readonly hasActive: boolean };
};

export function setDesktopLocation({ installed, settings, patchSettings, jobs }: DesktopLocationInput) {
  setContext<DesktopLocation>(locationKey, {
    installed,
    remote: () => settings()?.remote === true,
    network: () => settings()?.network,
    patchSettings,
    hasJobs: jobs ? () => jobs.hasActive : undefined,
  });
}

export function desktopLocation() {
  return getContext<DesktopLocation>(locationKey) ?? { remote: () => false, installed: false };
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
