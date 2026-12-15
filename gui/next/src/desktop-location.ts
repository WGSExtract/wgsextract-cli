import { getContext, setContext } from "svelte";
import { useTypesPolicy } from "../../app/shared/policy.ts";
import { isTauriRuntime } from "../../app/web/src/client/platform.ts";
import type { DesktopSettings, Network } from "./settings/api.ts";
import { resolveUseTypeState, type UseTypeState } from "./use-type.ts";

export const desktopWebview = () => isTauriRuntime();

const locationKey = Symbol("desktop location");
type DesktopLocation = {
  remote: () => boolean;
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
  setContext<DesktopLocation>(locationKey, {
    installed,
    remote: () => Boolean(remote?.()) || settings()?.remote === true,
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
