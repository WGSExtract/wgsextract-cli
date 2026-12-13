import { watchJob, type JobUpdate, type Library } from "./library.ts";

const DEFAULT_STALE_WATCH_COOLDOWN_MS = 60_000;

export interface BeingMadeWatchersOptions {
  onProgress: (id: string, update: JobUpdate) => void;
  onClearProgress: (id: string) => void;
  onRefresh: () => void;
  watch?: typeof watchJob;
  now?: () => number;
  cooldownMs?: number;
}

export interface BeingMadeWatchSyncOptions {
  remote: boolean;
  retryStopped?: boolean;
}

interface StoppedEntry {
  version: string | undefined;
  retryAt: number;
}

export function createBeingMadeWatchers(options: BeingMadeWatchersOptions) {
  const watch = options.watch ?? watchJob;
  const now = options.now ?? Date.now;
  const cooldownMs = Math.max(0, options.cooldownMs ?? DEFAULT_STALE_WATCH_COOLDOWN_MS);
  const watchers = new Map<string, { stop?: () => void }>();
  const stoppedJobs = new Map<string, StoppedEntry>();
  let disposed = false;

  function sync(
    library: Pick<Library, "people" | "unassigned" | "version">,
    { remote, retryStopped = false }: BeingMadeWatchSyncOptions
  ) {
    if (disposed) return;
    const jobs = new Set(
      library.people
        .flatMap((person) => person.files)
        .concat(library.unassigned)
        .flatMap((file) => (file.status === "being_made" && file.job ? [file.job] : []))
    );
    for (const id of stoppedJobs.keys()) {
      if (!jobs.has(id)) stoppedJobs.delete(id);
    }
    if (retryStopped) stoppedJobs.clear();

    for (const [id, entry] of watchers) {
      if (remote || !jobs.has(id)) {
        entry.stop?.();
        watchers.delete(id);
        options.onClearProgress(id);
      }
    }
    if (remote) return;

    for (const id of jobs) {
      if (watchers.has(id)) continue;
      const cooledDown = stoppedJobs.get(id);
      if (cooledDown) {
        const versionChanged =
          library.version !== undefined && cooledDown.version !== undefined && library.version !== cooledDown.version;
        if (!versionChanged && now() < cooledDown.retryAt) continue;
        stoppedJobs.delete(id);
      }

      let stopped = false;
      const entry: { stop?: () => void } = {};
      const remove = () => {
        stopped = true;
        if (watchers.get(id) === entry) {
          watchers.delete(id);
          options.onClearProgress(id);
        }
      };
      entry.stop = watch(
        id,
        (update) => {
          if (!disposed) options.onProgress(id, update);
        },
        () => {
          remove();
          stoppedJobs.delete(id);
          if (!disposed) options.onRefresh();
        },
        () => {
          remove();
          stoppedJobs.set(id, { version: library.version, retryAt: now() + cooldownMs });
          if (!disposed) options.onRefresh();
        }
      );
      if (!stopped && !disposed) watchers.set(id, entry);
    }
  }

  function dispose() {
    disposed = true;
    for (const entry of watchers.values()) entry.stop?.();
    watchers.clear();
    stoppedJobs.clear();
  }

  return {
    sync,
    dispose,
    activeCount: () => watchers.size,
  };
}
