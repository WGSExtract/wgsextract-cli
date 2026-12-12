import { untrack } from "svelte";
import { ApiError, estimate } from "../tools/api.ts";
import type { Parameters } from "./operations.ts";
import { dependencyRecheck } from "../settings/dependency-route.ts";
import type { GuidedEstimate } from "./estimate-format.ts";
import {
  createDebouncedRefresh,
  startPreflightRetry,
  type AttemptOutcome,
  type PreflightRetryHandle,
} from "./preflight-retry.ts";

export {
  availableBytes,
  estimatedBytes,
  estimatedTime,
  estimateParts,
  type GuidedEstimate,
} from "./estimate-format.ts";

type Check =
  | { key: string; state: "checking" | "unavailable" }
  | { key: string; state: "rejected"; error: ApiError }
  | { key: string; state: "checked"; estimate: GuidedEstimate };

export function usePreflight(
  getOp: () => string,
  getParams: () => Parameters | undefined,
  getJobId?: () => string | undefined
) {
  let result = $state.raw<Check>();
  let revision = $state(0);
  let downloadInteractions = 0;
  let activeRun: PreflightRetryHandle | undefined;
  $effect(() => {
    const recheck = () => {
      // A background refresh would unmount a prompt in use.
      if (!downloadInteractions && getParams()) revision += 1;
    };
    const refresh = createDebouncedRefresh({ onRefresh: recheck });
    const onVisibility = () => {
      if (document.visibilityState === "visible") refresh.trigger();
      else refresh.cancel();
    };
    const onFocus = () => {
      refresh.trigger();
    };
    window.addEventListener(dependencyRecheck, recheck);
    document.addEventListener("visibilitychange", onVisibility);
    window.addEventListener("focus", onFocus);
    return () => {
      refresh.cancel();
      window.removeEventListener(dependencyRecheck, recheck);
      document.removeEventListener("visibilitychange", onVisibility);
      window.removeEventListener("focus", onFocus);
    };
  });
  const key = $derived(JSON.stringify([getOp(), getParams(), getJobId?.(), revision]));

  async function runEstimate(
    currentKey: string,
    op: string,
    params: Parameters,
    id: string | undefined,
    signal: AbortSignal
  ): Promise<AttemptOutcome> {
    try {
      const response = await estimate(
        op,
        { ...params, network: "off" },
        AbortSignal.any([signal, AbortSignal.timeout(15_000)]),
        id ? { id, origin: { surface: "guided" } } : undefined
      );
      if (typeof response?.ready !== "boolean" || !Array.isArray(response.diagnostics)) {
        throw new Error("Missing preflight");
      }
      if (signal.aborted) return "aborted";
      result = { key: currentKey, state: "checked", estimate: response };
      return "checked";
    } catch (error: unknown) {
      if (signal.aborted) return "aborted";
      if (error instanceof ApiError && error.status >= 400 && error.status < 500) {
        result = { key: currentKey, state: "rejected", error };
        return "rejected";
      }
      if (result?.key !== currentKey || result.state !== "unavailable") {
        result = { key: currentKey, state: "unavailable" };
      }
      return "unavailable";
    }
  }

  $effect(() => {
    const currentKey = key;
    const [op, params, id] = untrack(() => [getOp(), getParams(), getJobId?.()] as const);
    activeRun?.cancel();
    activeRun = undefined;
    if (!params) {
      result = undefined;
      return;
    }
    result = { key: currentKey, state: "checking" };
    const handle = (activeRun = startPreflightRetry({
      initialDelayMs: 250,
      attempt: (signal) => runEstimate(currentKey, op, params, id, signal),
    }));
    return () => {
      handle.cancel();
      activeRun?.cancel();
    };
  });
  function currentResult(): Check | undefined {
    return result?.key === key ? result : undefined;
  }

  return {
    get current() {
      return currentResult();
    },
    get ready() {
      const current = currentResult();
      return current?.state === "checked" && current.estimate.ready;
    },
    downloadInteractionChanged(this: void, active: boolean) {
      downloadInteractions += active ? 1 : -1;
    },
    recheck() {
      revision += 1;
    },
    async verify(): Promise<boolean> {
      const currentKey = key;
      const op = getOp();
      const params = getParams();
      const id = getJobId?.();
      activeRun?.cancel();
      activeRun = undefined;
      if (!params) {
        result = undefined;
        return false;
      }
      result = { key: currentKey, state: "checking" };
      const handle = (activeRun = startPreflightRetry({
        attempt: (signal) => runEstimate(currentKey, op, params, id, signal),
      }));
      const outcome = await handle.first;
      const current = currentResult();
      return (
        outcome === "checked" &&
        !handle.signal.aborted &&
        key === currentKey &&
        current?.state === "checked" &&
        current.estimate.ready
      );
    },
  };
}

export type Preflight = ReturnType<typeof usePreflight>;
