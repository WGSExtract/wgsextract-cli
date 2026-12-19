export const ACTIVE_POLL_INTERVAL_MS = 5_000;
export const IDLE_POLL_INTERVAL_MS = 30_000;
export const IDLE_BACKOFF_POLLS = 3;
export const STREAM_RETRY_BASE_MS = 5_000;
export const STREAM_RETRY_MAX_MS = 60_000;

export interface StreamBackoffEntry {
  failures: number;
  retryAt: number;
}

export interface PollScheduleInput {
  started: boolean;
  aborted: boolean;
  hidden: boolean;
  disconnected: boolean;
  activeJobIds: readonly string[];
  healthyStreamIds: ReadonlySet<string>;
  /** True when the single global job SSE stream is open and healthy (GUI-2). */
  globalStreamHealthy?: boolean;
  /** Consecutive unchanged idle polls since the last change, active job, or focus return. */
  unchangedIdlePolls?: number;
}

/** Choose the next list-reconciliation delay, or undefined when polling is paused. */
export function nextPollDelayMs(
  input: PollScheduleInput,
  activeIntervalMs = ACTIVE_POLL_INTERVAL_MS,
  idleIntervalMs = IDLE_POLL_INTERVAL_MS
): number | undefined {
  if (!input.started || input.aborted || input.hidden) return undefined;
  if (input.disconnected) return activeIntervalMs;
  // The global stream reports status, progress and job removals, so it replaces list polling.
  if (input.globalStreamHealthy) return undefined;
  if (input.activeJobIds.length === 0) {
    const idlePolls = input.unchangedIdlePolls ?? IDLE_BACKOFF_POLLS;
    return idlePolls < IDLE_BACKOFF_POLLS ? activeIntervalMs : idleIntervalMs;
  }
  return input.activeJobIds.every((id) => input.healthyStreamIds.has(id)) ? idleIntervalMs : activeIntervalMs;
}

/** Record a failed or premature stream exit and return the next retry timestamp. */
export function recordStreamFailure(
  backoff: Map<string, StreamBackoffEntry>,
  id: string,
  nowMs: number,
  baseMs = STREAM_RETRY_BASE_MS,
  maxMs = STREAM_RETRY_MAX_MS
): StreamBackoffEntry {
  const failures = (backoff.get(id)?.failures ?? 0) + 1;
  const delayMs = Math.min(baseMs * 2 ** (failures - 1), maxMs);
  const entry: StreamBackoffEntry = { failures, retryAt: nowMs + delayMs };
  backoff.set(id, entry);
  return entry;
}

/** Return true when a stream for ``id`` may be opened at ``nowMs``. */
export function canOpenStream(backoff: ReadonlyMap<string, StreamBackoffEntry>, id: string, nowMs: number): boolean {
  const entry = backoff.get(id);
  return entry === undefined || nowMs >= entry.retryAt;
}
