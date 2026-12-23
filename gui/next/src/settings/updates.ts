import { networkAllowed } from "../../../app/shared/network-settings.ts";
import { desktopRequest, desktopJson } from "../desktop-api.ts";
import type { Network } from "./api.ts";

export type UpdateResult = { currentVersion: string; availableVersion?: string | null; body?: string | null };
type NativeUpdate = UpdateResult & { updateRid?: number | null };
type NativeAPI = {
  core?: { invoke: <T>(name: string, args?: Record<string, unknown>) => Promise<T> };
  event?: { listen: <T>(name: string, handler: (event: { payload: T }) => void) => Promise<() => void> };
};
const tauri = () => (window as Window & { __TAURI__?: NativeAPI }).__TAURI__;
export const updatesEnabled = (settings?: Network) => !!settings && networkAllowed(settings, "startup-update");

export function nativeUpdates(receive: (result: UpdateResult) => void, failed: (value: boolean) => void) {
  const native = tauri();
  const scope = new AbortController();
  let previousResource: number | null = null;
  let pending = false;
  let checked = false;
  let unlisten: (() => void) | undefined;
  const checkManual = () => {
    failed(false);
    void tauri()
      ?.core?.invoke("gfc_update_check_from_menu")
      .catch(() => failed(true));
  };
  const menu = "wgsextract-gui-check-for-updates";
  window.addEventListener(menu, checkManual, { signal: scope.signal });
  void native?.event
    ?.listen<UpdateResult>("gfc-update-menu-check", ({ payload }) => {
      if (!scope.signal.aborted) receive(payload);
    })
    .then((dispose) => {
      if (scope.signal.aborted) dispose();
      else unlisten = dispose;
    })
    .catch(() => {});

  return {
    checkManual,
    async check(force = false) {
      const core = tauri()?.core;
      if (!core || (checked && !force) || pending || scope.signal.aborted) return;
      pending = true;
      try {
        const response = await desktopRequest("/api/network-settings", { signal: scope.signal });
        const settings = await desktopJson<Network>(response);
        if (!updatesEnabled(settings) || scope.signal.aborted) return;
        checked = true;
        // Refresh the cached remote data-catalog.json quietly alongside the startup app update check.
        void desktopRequest("/api/data-catalog/refresh", {
          method: "POST",
          json: {},
          signal: scope.signal,
        }).catch(() => {});
        const result = await core.invoke<NativeUpdate>("gfc_update_check", {
          priorUpdateRid: previousResource,
          priorBytesRid: null,
        });
        previousResource = result.updateRid ?? null;
        if (!scope.signal.aborted) receive(result);
      } catch {
        // Launch checks are quiet when offline, as in Classic.
      } finally {
        pending = false;
      }
    },
    dispose() {
      scope.abort();
      unlisten?.();
    },
  };
}
