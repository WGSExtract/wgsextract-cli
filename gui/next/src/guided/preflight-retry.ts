export const RETRY_DELAYS_MS = [2_000, 5_000, 15_000, 30_000] as const;
export const REFRESH_DEBOUNCE_MS = 150;

export type AttemptOutcome = "checked" | "rejected" | "unavailable" | "aborted";

export interface TimerApi {
  setTimeout(callback: () => void, ms: number): ReturnType<typeof setTimeout>;
  clearTimeout(id: ReturnType<typeof setTimeout> | undefined): void;
}

const defaultTimers: TimerApi = {
  setTimeout: (callback, ms) => globalThis.setTimeout(callback, ms),
  clearTimeout: (id) => globalThis.clearTimeout(id),
};

export function retryDelayMs(attempt: number, delays: readonly number[] = RETRY_DELAYS_MS): number {
  const index = Math.min(Math.max(0, attempt), delays.length - 1);
  return delays[index] ?? RETRY_DELAYS_MS[0];
}

export interface PreflightRetryOptions {
  attempt: (signal: AbortSignal) => Promise<AttemptOutcome>;
  initialDelayMs?: number;
  delays?: readonly number[];
  isVisible?: () => boolean;
  timers?: TimerApi;
}

export interface PreflightRetryHandle {
  cancel(): void;
  readonly signal: AbortSignal;
  readonly first: Promise<AttemptOutcome>;
}

/**
 * Runs a preflight check and retries transient ("unavailable") failures with
 * bounded backoff while the page is visible. Stops on success ("checked"),
 * client rejection ("rejected"), cancellation, or when the page is hidden.
 */
export function startPreflightRetry(options: PreflightRetryOptions): PreflightRetryHandle {
  const {
    attempt,
    initialDelayMs = 0,
    delays = RETRY_DELAYS_MS,
    isVisible = () => typeof document === "undefined" || document.visibilityState === "visible",
    timers = defaultTimers,
  } = options;
  const controller = new AbortController();
  let timer: ReturnType<typeof setTimeout> | undefined;
  let retries = 0;
  let settledFirst = false;
  let resolveFirst!: (outcome: AttemptOutcome) => void;
  const first = new Promise<AttemptOutcome>((resolve) => {
    resolveFirst = resolve;
  });

  const finishFirst = (outcome: AttemptOutcome) => {
    if (settledFirst) return;
    settledFirst = true;
    resolveFirst(outcome);
  };

  const schedule = (delayMs: number, isRetry: boolean) => {
    if (controller.signal.aborted) return;
    timer = timers.setTimeout(() => {
      timer = undefined;
      if (controller.signal.aborted) return;
      if (isRetry && !isVisible()) return;
      void run();
    }, delayMs);
  };

  const run = async () => {
    const outcome = await attempt(controller.signal);
    const effective: AttemptOutcome = controller.signal.aborted ? "aborted" : outcome;
    finishFirst(effective);
    if (effective !== "unavailable") return;
    if (!isVisible()) return;
    const delay = retryDelayMs(retries, delays);
    retries += 1;
    schedule(delay, true);
  };

  if (initialDelayMs > 0) {
    schedule(initialDelayMs, false);
  } else {
    void run();
  }

  return {
    signal: controller.signal,
    first,
    cancel() {
      timers.clearTimeout(timer);
      timer = undefined;
      controller.abort();
      finishFirst("aborted");
    },
  };
}

export interface DebouncedRefreshOptions {
  onRefresh: () => void;
  delayMs?: number;
  isVisible?: () => boolean;
  timers?: TimerApi;
}

export interface DebouncedRefresh {
  trigger(): void;
  cancel(): void;
}

/**
 * Coalesces rapid visibilitychange + focus events into a single refresh while
 * the page is visible.
 */
export function createDebouncedRefresh(options: DebouncedRefreshOptions): DebouncedRefresh {
  const {
    onRefresh,
    delayMs = REFRESH_DEBOUNCE_MS,
    isVisible = () => typeof document === "undefined" || document.visibilityState === "visible",
    timers = defaultTimers,
  } = options;
  let timer: ReturnType<typeof setTimeout> | undefined;

  const cancel = () => {
    timers.clearTimeout(timer);
    timer = undefined;
  };

  return {
    trigger() {
      cancel();
      if (!isVisible()) return;
      timer = timers.setTimeout(() => {
        timer = undefined;
        if (isVisible()) onRefresh();
      }, delayMs);
    },
    cancel,
  };
}
