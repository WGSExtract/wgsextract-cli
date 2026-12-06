import { getContext, setContext } from "svelte";
import { isTauriRuntime } from "../../app/web/src/client/platform.ts";
import type { PhoneSessionInfo } from "./settings/api.ts";
import { text } from "./strings.ts";

export const desktopWebview = () => isTauriRuntime();

const locationKey = Symbol("desktop location");
type DesktopLocation = {
  remote: () => boolean;
  installed: boolean;
  phone?: () => PhoneSessionInfo | undefined;
};

export function setDesktopLocation(location: DesktopLocation) {
  setContext(locationKey, location);
}

export function desktopLocation() {
  return getContext<DesktopLocation>(locationKey) ?? { remote: () => false, installed: false, phone: () => undefined };
}

export function sessionComputerLabel(
  remote: boolean,
  phone: PhoneSessionInfo | undefined,
  demo: boolean,
  realPreview: boolean
) {
  if (phone?.paired) return text.pairedPhone;
  if (remote) return text.remote;
  return demo && !realPreview ? text.preview : text.local;
}

export function needsInitialSetup(
  settings: { phoneSession?: PhoneSessionInfo; network: { consent: string } },
  initial: boolean,
  route: string
) {
  return initial && !settings.phoneSession && route === "library" && settings.network.consent === "pending";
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
