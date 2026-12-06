import { getContext, setContext } from "svelte";
import { isTauriRuntime } from "../../app/web/src/client/platform.ts";
import type { Network } from "./settings/api.ts";

export const desktopWebview = () => isTauriRuntime();

const locationKey = Symbol("desktop location");
type DesktopLocation = { remote: () => boolean; installed: boolean; network?: () => Network | undefined };

export function setDesktopLocation(location: DesktopLocation) {
  setContext(locationKey, location);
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
