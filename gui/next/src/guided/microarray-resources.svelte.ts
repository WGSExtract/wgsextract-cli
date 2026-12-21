import { getContext, onMount, setContext, untrack } from "svelte";
import type { DownloadConsent } from "../jobs/consent.ts";
import { jobHref } from "../jobs/format.ts";
import { sharedJobsStore, type JobsStore } from "../jobs/store.svelte.ts";
import { watchJob } from "../library.ts";
import { message } from "../locale.ts";
import { aadrInstallOutcome, referenceResourceRevision } from "./dna-test.ts";
import {
  downloadReference,
  readReferences,
  ReferenceRequestError,
  type Inventory,
  type ResourceState,
} from "../references/api.ts";
import { referenceText as t } from "../references/strings.ts";

const MICROARRAY_RESOURCES_CONTEXT = Symbol("microarray-resources");

function resourceStateSignature(value: Inventory | undefined): string | undefined {
  const resources = value?.status.managedResources;
  if (!resources) return undefined;
  return [
    resources.shared?.aadr ?? "",
    resources.hg38?.["microarray-targets"] ?? "",
    resources.hg19?.["microarray-targets"] ?? "",
  ].join("|");
}

export interface MicroarrayResourcesOptions {
  enabled?: boolean;
  store?: JobsStore;
  onResourceUpdate?: () => void;
}

export interface MicroarrayResources {
  readonly aadrState: ResourceState | undefined;
  readonly aadr2mInstalled: boolean;
  readonly targetsMissing: boolean;
  readonly downloadsAvailable: boolean;
  readonly reviewing: boolean;
  readonly disclosure: DownloadConsent | undefined;
  readonly status: string;
  readonly error: string;
  readonly jobHref: string | undefined;
  readonly refreshFailed: boolean;
  readonly refreshing: boolean;
  reviewAadr(approval?: string): Promise<void>;
  dismiss(): void;
  refresh(): Promise<boolean>;
}

export function useMicroarrayResources(options: MicroarrayResourcesOptions = {}): MicroarrayResources {
  const { enabled = true, store = sharedJobsStore(), onResourceUpdate } = options;
  let inventory = $state<Inventory>();
  let refreshFailed = $state(false);
  let refreshing = $state(false);
  let reviewing = $state(false);
  let disclosure = $state<DownloadConsent>();
  let status = $state("");
  let error = $state("");
  let jobId = $state<string>();
  let stopWatch: (() => void) | undefined;
  let activeRefresh: Promise<boolean> | undefined;
  let reloadQueued = false;
  let notifyQueued = false;
  let initialized = false;
  let seenRevision = "";
  const controller = new AbortController();

  const aadrState = $derived(inventory?.status.managedResources?.shared?.aadr);
  const aadr2mInstalled = $derived(aadrState === "installed");
  const targetsMissing = $derived.by(() => {
    const resources = inventory?.status.managedResources;
    if (!resources) return false;
    return (
      resources.hg38?.["microarray-targets"] !== "installed" || resources.hg19?.["microarray-targets"] !== "installed"
    );
  });
  const downloadsAvailable = $derived(inventory?.downloadsAvailable === true);
  const resourceRevision = $derived(store ? referenceResourceRevision(store.snapshot) : "");

  function refresh(notify = false): Promise<boolean> {
    if (controller.signal.aborted) return Promise.resolve(false);
    if (activeRefresh) {
      reloadQueued = true;
      notifyQueued = notifyQueued || notify;
      return activeRefresh;
    }
    let active = true;
    refreshing = true;
    const run = (async () => {
      let currentNotify = notify;
      let pendingNotify = false;
      let anyChanged = false;
      let lastOk = false;
      try {
        while (!controller.signal.aborted) {
          let stateChanged = false;
          const previousSignature = resourceStateSignature(inventory);
          try {
            const result = await readReferences(controller.signal);
            if (!controller.signal.aborted) {
              const wasFailed = refreshFailed;
              inventory = result;
              refreshFailed = false;
              anyChanged = true;
              lastOk = true;
              const nextSignature = resourceStateSignature(result);
              stateChanged = wasFailed || (previousSignature !== undefined && nextSignature !== previousSignature);
              if (result.status.managedResources?.shared?.aadr === "installed") {
                stopWatch?.();
                stopWatch = undefined;
                status = "";
                error = "";
                jobId = undefined;
              }
            }
          } catch {
            // Standalone previews without /api/next/references keep safe offline defaults.
            lastOk = false;
            if (!controller.signal.aborted && inventory !== undefined) {
              stateChanged = !refreshFailed;
              if (stateChanged) anyChanged = true;
              refreshFailed = true;
            }
          }
          pendingNotify = pendingNotify || currentNotify || stateChanged;
          if (!reloadQueued || controller.signal.aborted) break;
          currentNotify = notifyQueued;
          reloadQueued = false;
          notifyQueued = false;
        }
      } finally {
        active = false;
        activeRefresh = undefined;
        refreshing = false;
        reloadQueued = false;
        notifyQueued = false;
      }
      if (pendingNotify && anyChanged && !controller.signal.aborted) {
        onResourceUpdate?.();
      }
      return lastOk && !controller.signal.aborted;
    })();
    if (active) activeRefresh = run;
    return run;
  }

  $effect(() => {
    if (!enabled) return;
    const current = resourceRevision;
    const changed = initialized && current !== seenRevision;
    initialized = true;
    seenRevision = current;
    untrack(() => void refresh(changed));
  });

  onMount(() => {
    return () => {
      controller.abort();
      stopWatch?.();
      stopWatch = undefined;
    };
  });

  function watchInstallJob(id: string) {
    jobId = id;
    status = t.started;
    stopWatch?.();
    stopWatch = (store?.watchJob ?? watchJob)(
      id,
      () => {},
      (terminal) => {
        if (controller.signal.aborted || jobId !== id) return;
        stopWatch = undefined;
        const outcome = aadrInstallOutcome(terminal);
        if (outcome.kind === "succeeded") {
          status = "";
          error = "";
          jobId = undefined;
        } else if (outcome.kind === "status") {
          status = outcome.message;
          error = "";
        } else {
          status = "";
          error = outcome.message;
        }
        void refresh(outcome.kind === "succeeded");
        void store?.refresh();
      },
      () => {
        if (controller.signal.aborted || jobId !== id) return;
        stopWatch = undefined;
        jobId = undefined;
        status = "";
        void refresh(false);
        void store?.refresh();
      }
    );
  }

  function formatDownloadError(cause: unknown, approval?: string) {
    const clientError = cause instanceof ReferenceRequestError && cause.status < 500;
    if (approval && !clientError) return t.startUncertain;
    if (clientError) return cause.message;
    return approval ? t.startRefused : t.reviewFailed;
  }

  async function reviewAadr(approval?: string) {
    if (reviewing) return;
    reviewing = true;
    status = "";
    error = "";
    if (!stopWatch) jobId = undefined;
    try {
      const result = await downloadReference(
        { kind: "resource", id: "aadr", label: message("next.references.aadr") },
        approval,
        controller.signal
      );
      if (controller.signal.aborted) return;
      if (result.kind === "review") {
        disclosure = result.consent;
        return;
      }
      disclosure = undefined;
      if (result.kind === "installed") {
        stopWatch?.();
        stopWatch = undefined;
        jobId = undefined;
        void store?.refresh();
        await refresh(true);
      } else if (result.kind === "started") {
        watchInstallJob(result.id);
        void store?.refresh();
      } else {
        if (!stopWatch) jobId = undefined;
        error = t.startUncertain;
      }
    } catch (cause) {
      if (controller.signal.aborted) return;
      disclosure = undefined;
      if (!stopWatch) jobId = undefined;
      error = formatDownloadError(cause, approval);
    } finally {
      reviewing = false;
    }
  }

  function dismiss() {
    if (!reviewing) disclosure = undefined;
  }

  return {
    get aadrState() {
      return aadrState;
    },
    get aadr2mInstalled() {
      return aadr2mInstalled;
    },
    get targetsMissing() {
      return targetsMissing;
    },
    get downloadsAvailable() {
      return downloadsAvailable;
    },
    get reviewing() {
      return reviewing;
    },
    get disclosure() {
      return disclosure;
    },
    get status() {
      return status;
    },
    get error() {
      return error;
    },
    get jobHref() {
      return jobId ? jobHref(jobId) : undefined;
    },
    get refreshFailed() {
      return refreshFailed;
    },
    get refreshing() {
      return refreshing;
    },
    reviewAadr,
    dismiss,
    refresh: () => refresh(false),
  };
}

export function provideMicroarrayResources(options: MicroarrayResourcesOptions = {}): MicroarrayResources {
  const resources = useMicroarrayResources(options);
  if (options.enabled !== false) setContext(MICROARRAY_RESOURCES_CONTEXT, resources);
  return resources;
}

export function sharedMicroarrayResources(): MicroarrayResources | undefined {
  return getContext<MicroarrayResources | undefined>(MICROARRAY_RESOURCES_CONTEXT);
}
