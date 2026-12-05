import { tick } from "svelte";
import type { BatchPlan } from "./plan.ts";
import type { createBatchRun } from "./run.svelte.ts";

type BatchRun = ReturnType<typeof createBatchRun>;

export function createBatchReview(main: () => HTMLElement, analysis: BatchRun, callers: BatchRun) {
  let plan = $state.raw<BatchPlan>();
  let opener: HTMLElement | undefined;
  const runner = (next: BatchPlan) => (next.durableCallers ? callers : analysis);

  return {
    get plan() {
      return plan;
    },
    open: (next: BatchPlan, origin: HTMLElement) => {
      if (plan || runner(next).busy) return;
      opener = origin;
      plan = next;
    },
    close: async () => {
      const origin = opener;
      opener = undefined;
      plan = undefined;
      await tick();
      if (!plan) (origin?.isConnected && !origin.matches(":disabled") ? origin : main()).focus({ preventScroll: true });
    },
    submit: (consent: boolean) => {
      if (plan) void runner(plan).submit(plan, consent);
    },
  };
}
