import { untrack } from "svelte";
import { ApiError, estimate, type Estimate } from "../tools/api.ts";
import { bytes } from "../jobs/format.ts";
import type { Parameters } from "./operations.ts";
import { dependencyRecheck } from "../settings/dependency-route.ts";

type GuidedEstimate = Estimate & {
  wall_time_class?: "under_hour" | "one_to_four_hours" | "over_four_hours" | null;
  disk?: { paths: string[]; estimated_bytes: number | null; available_bytes: number | null }[] | null;
};

type Check =
  | { key: string; state: "checking" | "unavailable" }
  | { key: string; state: "rejected"; error: ApiError }
  | { key: string; state: "checked"; estimate: GuidedEstimate };

export function usePreflight(getOp: () => string, getParams: () => Parameters | undefined) {
  let result = $state.raw<Check>();
  let revision = $state(0);
  let activeController: AbortController | undefined;
  let activeTimer: ReturnType<typeof setTimeout> | undefined;
  $effect(() => {
    const recheck = () => {
      revision += 1;
    };
    window.addEventListener(dependencyRecheck, recheck);
    return () => window.removeEventListener(dependencyRecheck, recheck);
  });
  const key = $derived(JSON.stringify([getOp(), getParams(), revision]));

  async function runEstimate(currentKey: string, op: string, params: Parameters, controller: AbortController) {
    try {
      const response = await estimate(
        op,
        { ...params, network: "off" },
        AbortSignal.any([controller.signal, AbortSignal.timeout(15_000)])
      );
      if (typeof response?.ready !== "boolean" || !Array.isArray(response.diagnostics)) {
        throw new Error("Missing preflight");
      }
      if (!controller.signal.aborted) {
        result = { key: currentKey, state: "checked", estimate: response };
        return response.ready;
      }
    } catch (error: unknown) {
      if (!controller.signal.aborted) {
        result =
          error instanceof ApiError && error.status >= 400 && error.status < 500
            ? { key: currentKey, state: "rejected", error }
            : { key: currentKey, state: "unavailable" };
      }
    }
    return false;
  }

  $effect(() => {
    const currentKey = key;
    const [op, params] = untrack(() => [getOp(), getParams()] as const);
    clearTimeout(activeTimer);
    activeController?.abort();
    if (!params) {
      result = undefined;
      return;
    }
    const controller = (activeController = new AbortController());
    result = { key: currentKey, state: "checking" };
    activeTimer = setTimeout(() => {
      void runEstimate(currentKey, op, params, controller);
    }, 250);
    return () => {
      clearTimeout(activeTimer);
      controller.abort();
      activeController?.abort();
    };
  });
  return {
    get current() {
      return result?.key === key ? result : undefined;
    },
    get ready() {
      return result?.key === key && result.state === "checked" && result.estimate.ready;
    },
    recheck() {
      revision += 1;
    },
    async verify(): Promise<boolean> {
      const currentKey = key;
      const op = getOp();
      const params = getParams();
      clearTimeout(activeTimer);
      activeController?.abort();
      if (!params) {
        result = undefined;
        return false;
      }
      const controller = (activeController = new AbortController());
      result = { key: currentKey, state: "checking" };
      const ok = await runEstimate(currentKey, op, params, controller);
      return ok && !controller.signal.aborted && key === currentKey;
    },
  };
}

export type Preflight = ReturnType<typeof usePreflight>;

export function estimatedBytes(value: unknown) {
  return typeof value === "number" && Number.isFinite(value) && value >= 0 ? bytes(value) : "Unknown";
}

export function estimatedTime(value: GuidedEstimate["wall_time_class"]) {
  switch (value) {
    case "under_hour":
      return "Under an hour";
    case "one_to_four_hours":
      return "1–4 hours";
    case "over_four_hours":
      return "Over 4 hours";
    default:
      return "Unknown";
  }
}
