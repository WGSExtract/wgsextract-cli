import { getContext, setContext } from "svelte";
import { useTypesPolicy, type PolicyUseType } from "../../app/shared/policy.ts";
import { isTauriRuntime } from "../../app/web/src/client/platform.ts";
import type { DesktopSettings, Network } from "./settings/api.ts";
import { activeUseType } from "./use-type.ts";

export const desktopWebview = () => isTauriRuntime();

const locationKey = Symbol("desktop location");
type DesktopLocation = {
  remote: () => boolean;
  installed: boolean;
  useType: () => PolicyUseType;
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
    useType: () => activeUseType(settings()?.values.use_type),
    network: () => settings()?.network,
    patchSettings,
    hasJobs: jobs ? () => jobs.hasActive : undefined,
  });
}

export function desktopLocation() {
  return (
    getContext<DesktopLocation>(locationKey) ?? {
      remote: () => false,
      installed: false,
      useType: () => useTypesPolicy().default_use_type,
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
