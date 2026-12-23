export interface PollWhileVisibleOptions {
  /** External abort signal that stops polling when aborted. */
  signal?: AbortSignal;
  /** Run immediately when started while visible (default: true). */
  immediate?: boolean;
  /** Also refresh on window focus when this predicate permits (e.g. a transient failure). */
  refreshOnFocus?: () => boolean;
}

/** Return true when running in a browser document that is currently hidden. */
export function isDocumentHidden(): boolean {
  return typeof document !== "undefined" && Boolean(document.hidden);
}

function documentEvents(): Pick<Document, "addEventListener" | "removeEventListener"> | undefined {
  if (
    typeof document !== "undefined" &&
    typeof document.addEventListener === "function" &&
    typeof document.removeEventListener === "function"
  ) {
    return document;
  }
  return undefined;
}

/**
 * Run an async or sync polling task only while the window/tab is visible.
 *
 * - Pauses scheduling whenever `document.hidden` is true.
 * - Refreshes once immediately on `visibilitychange` when returning to visible.
 * - The callback may return the next delay in milliseconds, `undefined` to use
 *   `defaultIntervalMs`, `"pause"` to wait for focus/visibility, or `null` to stop.
 */
export function pollWhileVisible(
  task: (
    signal: AbortSignal
  ) => Promise<number | "pause" | null | undefined | void> | number | "pause" | null | undefined | void,
  defaultIntervalMs: number,
  options: PollWhileVisibleOptions = {}
): () => void {
  const scope = new AbortController();
  const immediate = options.immediate ?? true;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let inFlight = false;
  let refreshWhenSettled = false;
  let stopped = false;

  const clearTimer = () => {
    clearTimeout(timer);
    timer = undefined;
  };

  const stop = () => {
    if (stopped) return;
    stopped = true;
    clearTimer();
    scope.abort();
    documentEvents()?.removeEventListener("visibilitychange", onVisibilityChange);
    options.signal?.removeEventListener("abort", stop);
    if (typeof window !== "undefined") window.removeEventListener?.("focus", onFocus);
  };

  const schedule = (delayMs: number) => {
    if (stopped || scope.signal.aborted || isDocumentHidden()) return;
    clearTimer();
    timer = setTimeout(
      () => {
        timer = undefined;
        void tick();
      },
      Math.max(0, delayMs)
    );
  };

  const tick = async () => {
    if (stopped || scope.signal.aborted || isDocumentHidden()) return;
    if (inFlight) {
      refreshWhenSettled = true;
      return;
    }
    clearTimer();
    inFlight = true;
    let nextDelay: number | "pause" | null | undefined | void = defaultIntervalMs;
    try {
      nextDelay = await task(scope.signal);
    } catch {
      /* Task handles its own error state; keep polling unless stopped. */
    } finally {
      inFlight = false;
    }
    if (stopped || scope.signal.aborted) return;
    if (nextDelay === null) {
      stop();
      return;
    }
    if (refreshWhenSettled) {
      refreshWhenSettled = false;
      if (!isDocumentHidden()) {
        void tick();
        return;
      }
    }
    if (nextDelay !== "pause") schedule(typeof nextDelay === "number" ? nextDelay : defaultIntervalMs);
  };

  const onVisibilityChange = () => {
    if (stopped || scope.signal.aborted) return;
    if (isDocumentHidden()) {
      clearTimer();
      return;
    }
    void tick();
  };

  const onFocus = () => {
    if (options.refreshOnFocus?.()) onVisibilityChange();
  };

  if (options.signal?.aborted) {
    stop();
    return stop;
  }
  options.signal?.addEventListener("abort", stop, { once: true });
  documentEvents()?.addEventListener("visibilitychange", onVisibilityChange);
  if (options.refreshOnFocus && typeof window !== "undefined") window.addEventListener?.("focus", onFocus);

  if (!isDocumentHidden()) {
    if (immediate) void tick();
    else schedule(defaultIntervalMs);
  }

  return stop;
}

/** Run a lightweight periodic callback (such as an elapsed-time clock) only while visible. */
export function tickWhileVisible(onTick: () => void, intervalMs = 1_000): () => void {
  let timer: ReturnType<typeof setInterval> | undefined;
  let stopped = false;

  const stopTimer = () => {
    if (timer !== undefined) {
      clearInterval(timer);
      timer = undefined;
    }
  };

  const startTimer = () => {
    if (stopped || timer !== undefined || isDocumentHidden()) return;
    timer = setInterval(onTick, intervalMs);
  };

  const onVisibilityChange = () => {
    if (stopped) return;
    if (isDocumentHidden()) {
      stopTimer();
    } else {
      onTick();
      startTimer();
    }
  };

  documentEvents()?.addEventListener("visibilitychange", onVisibilityChange);
  startTimer();

  return () => {
    if (stopped) return;
    stopped = true;
    stopTimer();
    documentEvents()?.removeEventListener("visibilitychange", onVisibilityChange);
  };
}
