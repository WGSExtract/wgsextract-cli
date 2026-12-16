import { untrack } from "svelte";
import { SvelteMap, SvelteSet } from "svelte/reactivity";
import { onlineOnlyName, type OnlineOnlyApproval } from "../../jobs/api.ts";
import type { SubmissionOrigin } from "../../jobs/origin.ts";
import type { JobsStore } from "../../jobs/store.svelte.ts";
import type { Person } from "../../library.ts";
import { message } from "../../locale.ts";
import type { Params } from "../../tools/schema.ts";
import { ApiError, estimate, newJobId, start, type Estimate } from "../../tools/api.ts";
import {
  calcLaunchKey,
  classifyCalcPreflight,
  classifyCalcStartError,
  derivePersonCalcState,
  nextCalcJobId,
  onlineOnlyFromPlan,
  personCalcParams,
  reconcileCalcEntry,
  type PersonCalcLaunchEntry,
  type PersonCalcOp,
  type PersonCalcState,
} from "./person-calc.ts";

export type { PersonCalcState };

const sharedEntriesByStore = new WeakMap<JobsStore, SvelteMap<string, PersonCalcLaunchEntry>>();

function sharedEntriesFor(store: JobsStore): SvelteMap<string, PersonCalcLaunchEntry> {
  let map = sharedEntriesByStore.get(store);
  if (!map) {
    map = new SvelteMap<string, PersonCalcLaunchEntry>();
    sharedEntriesByStore.set(store, map);
  }
  return map;
}

export function createPersonCalcRunner(options: {
  person?: () => Person | undefined;
  jobs: () => JobsStore;
  onSubmitted?: (id: string) => void;
  onSucceeded?: (op: PersonCalcOp, id: string) => void;
}) {
  // Construct the shared SvelteMap eagerly during component init (never lazily
  // inside a $derived) so Svelte 5 binds its reactive signals outside derived
  // reaction ownership.
  sharedEntriesFor(options.jobs());
  const succeededNotified = new SvelteSet<string>();

  function applyReconcile(
    entries: SvelteMap<string, PersonCalcLaunchEntry>,
    key: string,
    entry: PersonCalcLaunchEntry,
    store: JobsStore,
    refreshed: boolean
  ) {
    const result = reconcileCalcEntry(entry, store.jobs, {
      refreshed,
      disconnected: store.disconnected,
      startFailedFallback: message("next.personCalc.startFailed"),
    });
    if (result.next === undefined) entries.delete(key);
    else if (result.next !== entry) entries.set(key, result.next);
    if (result.submittedId) options.onSubmitted?.(result.submittedId);
    if (result.succeededId && !succeededNotified.has(result.succeededId)) {
      succeededNotified.add(result.succeededId);
      options.onSucceeded?.(entry.op, result.succeededId);
    }
  }

  $effect(() => {
    const store = options.jobs();
    const entries = sharedEntriesFor(store);
    void store.updated;
    const disconnected = store.disconnected;
    untrack(() => {
      for (const [key, entry] of [...entries]) {
        if (entry.state === "submitted") {
          applyReconcile(entries, key, entry, store, false);
        } else if (entry.state === "uncertain") {
          // Never unlock on absence while the post-start refresh is still in flight;
          // only promote if the exact jobId appears, or reconcile once reconnected.
          applyReconcile(entries, key, entry, store, !entry.awaitingRefresh && !disconnected);
        } else if (entry.state === "error" && entry.retryJobId) {
          // Reconcile late visibility of an uncertain attempt even after an empty refresh.
          applyReconcile(entries, key, entry, store, false);
        }
      }
    });
  });

  $effect(() => () => {
    untrack(() => {
      const entries = sharedEntriesByStore.get(options.jobs());
      if (!entries) return;
      for (const [key, entry] of [...entries]) {
        if (entry.state === "error" && !entry.retryJobId) {
          entries.delete(key);
        }
      }
    });
  });

  function stateFor(op: PersonCalcOp, scopeKey: string, filePath?: string): PersonCalcState {
    const store = options.jobs();
    const entries = sharedEntriesFor(store);
    const key = calcLaunchKey(op, scopeKey, filePath);
    return derivePersonCalcState(entries.get(key), op, store.jobs.values(), {
      filePath,
      person: options.person?.(),
      progress: (job) => store.progress(job),
    });
  }

  function trackSubmitted(op: PersonCalcOp, scopeKey: string, jobId: string, inputPath?: string): void {
    const store = options.jobs();
    const entries = sharedEntriesFor(store);
    const key = calcLaunchKey(op, scopeKey, inputPath);
    entries.set(key, { state: "submitted", op, jobId, seenInStore: false });
    options.onSubmitted?.(jobId);
    void store.refresh();
  }

  async function launch(
    op: PersonCalcOp,
    scopeKey: string,
    inputPath: string,
    launchOptions?: {
      onlineOnly?: OnlineOnlyApproval;
      expectedPersonId?: string;
      origin?: SubmissionOrigin;
      extraParams?: Params;
    }
  ): Promise<void> {
    if (launchOptions?.expectedPersonId && options.person?.()?.id !== launchOptions.expectedPersonId) return;
    const store = options.jobs();
    const entries = sharedEntriesFor(store);
    const key = calcLaunchKey(op, scopeKey, inputPath);
    const current = stateFor(op, scopeKey, inputPath);
    if (current.busy) return;

    const existing = entries.get(key);
    const preservedRetryId = existing?.state === "error" ? existing.retryJobId : undefined;
    const personName = options.person?.()?.name;
    const origin =
      launchOptions?.origin ??
      (personName ? { surface: "person" as const, people: [personName] } : { surface: "library" as const });
    const jobId = nextCalcJobId(existing, newJobId);
    const params = personCalcParams(op, inputPath, launchOptions?.extraParams);
    const inputName = inputPath.trim().split(/[/\\]/).at(-1) || inputPath.trim();
    let checkedPlan: Estimate | undefined;

    entries.set(key, { state: "starting", op, jobId });

    // Skip redundant preflight when submitting a server-bound online-only approval digest;
    // the server validates the digest and all preflight constraints atomically on start().
    if (!launchOptions?.onlineOnly?.digest) {
      try {
        const plan = await estimate(op, params, AbortSignal.timeout(15_000), { id: jobId, origin });
        checkedPlan = plan;
        if (typeof plan?.ready === "boolean" && !plan.ready) {
          entries.set(key, {
            state: "error",
            op,
            error: classifyCalcPreflight(plan, message("next.personCalc.preflightBlocked"), {
              params,
              origin,
              inputName,
            }),
            ...(preservedRetryId ? { retryJobId: preservedRetryId } : {}),
          });
          return;
        }
        if (!launchOptions?.onlineOnly && plan) {
          const pendingOnline = onlineOnlyFromPlan(plan, inputName, false);
          if (pendingOnline) {
            const onlineDiagnostic = plan.diagnostics.find((item) => item.code === "input_online_only");
            entries.set(key, {
              state: "error",
              op,
              error: {
                diagnostic: onlineDiagnostic ?? {
                  code: "file_online_only",
                  message: message("next.shell.onlineOnlyDownloadBody", { name: pendingOnline.name }),
                },
                diagnostics: plan.diagnostics,
                params,
                origin,
                onlineOnly: pendingOnline,
                fallback: message("next.shell.onlineOnlyDownloadBody", { name: pendingOnline.name }),
                needsReferenceData: false,
              },
              ...(preservedRetryId ? { retryJobId: preservedRetryId } : {}),
            });
            return;
          }
        }
      } catch (reason) {
        if (!(reason instanceof ApiError && reason.status === 404)) {
          if (reason instanceof ApiError && reason.status >= 400 && reason.status < 500) {
            entries.set(key, {
              state: "error",
              op,
              error: classifyCalcStartError(
                reason,
                message("next.personCalc.startFailed"),
                message("next.ui.guided.guidedRun.couldn-t-confirm-the-submission-check")
              ),
              ...(preservedRetryId ? { retryJobId: preservedRetryId } : {}),
            });
          } else {
            entries.set(key, {
              state: "error",
              op,
              error: {
                fallback: message("next.personCalc.preflightUnavailable"),
                needsReferenceData: false,
              },
              ...(preservedRetryId ? { retryJobId: preservedRetryId } : {}),
            });
          }
          return;
        }
      }
    }

    try {
      const receipt = await start(op, params, jobId, AbortSignal.timeout(30_000), origin, launchOptions?.onlineOnly);
      const id = receipt?.id || jobId;
      entries.set(key, { state: "submitted", op, jobId: id, seenInStore: false });
      options.onSubmitted?.(id);
      void store.refresh();
    } catch (reason) {
      if (reason instanceof ApiError && reason.code === "file_online_only") {
        const disclosed = reason.onlineOnly;
        const refreshed = disclosed
          ? checkedPlan
          : await estimate(op, params, AbortSignal.timeout(15_000), { id: jobId, origin }).catch(() => checkedPlan);
        const onlineOnly = disclosed
          ? {
              name: onlineOnlyName(reason.message, inputName, disclosed.files),
              references: [...disclosed.references],
              digest: disclosed.digest,
              ...(launchOptions?.onlineOnly ? { changed: true } : {}),
            }
          : ((refreshed && onlineOnlyFromPlan(refreshed, inputName, Boolean(launchOptions?.onlineOnly))) ?? {
              name: onlineOnlyName(reason.message, inputName),
              references: [...(refreshed?.online_only_references ?? [])],
              digest: refreshed?.online_only_digest,
              ...(launchOptions?.onlineOnly ? { changed: true } : {}),
            });
        entries.set(key, {
          state: "error",
          op,
          error: {
            diagnostic: { code: reason.code, message: reason.message },
            diagnostics: refreshed?.diagnostics,
            params,
            origin,
            onlineOnly,
            fallback: reason.message || message("next.shell.onlineOnlyDownloadBody", { name: onlineOnly.name }),
            needsReferenceData: false,
          },
          ...(preservedRetryId ? { retryJobId: preservedRetryId } : {}),
        });
        return;
      }
      const launchError = classifyCalcStartError(
        reason,
        message("next.personCalc.startFailed"),
        message("next.ui.guided.guidedRun.couldn-t-confirm-the-submission-check")
      );
      if (launchError.uncertain) {
        entries.set(key, { state: "uncertain", op, jobId, error: launchError, awaitingRefresh: true });
        void store.refresh().then(() => {
          const currentEntry = entries.get(key);
          if (currentEntry?.state === "uncertain" && currentEntry.jobId === jobId) {
            const settled: PersonCalcLaunchEntry = { ...currentEntry, awaitingRefresh: false };
            entries.set(key, settled);
            applyReconcile(entries, key, settled, store, true);
          }
        });
      } else {
        entries.set(key, { state: "error", op, error: launchError });
      }
    }
  }

  return {
    stateFor,
    launch,
    trackSubmitted,
  };
}

export type PersonCalcRunner = ReturnType<typeof createPersonCalcRunner>;
