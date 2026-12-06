import type { Network } from "./api.ts";
import { nativeUpdates, updatesEnabled, type UpdateResult } from "./updates.ts";

export function useUpdates(installed: boolean, network: () => Network | undefined) {
  let result = $state<UpdateResult>();
  let failed = $state(false);
  const native = installed
    ? nativeUpdates(
        (update) => (result = update),
        (value) => (failed = value)
      )
    : undefined;
  $effect(() => {
    if (updatesEnabled(network())) void native?.check();
  });
  return {
    get visible() {
      return updatesEnabled(network()) ? result : undefined;
    },
    get failed() {
      return failed;
    },
    retry: () => {
      if (updatesEnabled(network())) void native?.check(true);
    },
    checkManual: native?.checkManual,
    dispose: () => native?.dispose(),
  };
}
