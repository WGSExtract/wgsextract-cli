import { getContext, setContext } from "svelte";

const locationKey = Symbol("desktop location");
type DesktopLocation = { remote: () => boolean; installed: boolean };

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
