import { getContext, onMount, setContext } from "svelte";
import type { DownloadConsent } from "../jobs/consent.ts";
import { jobHref } from "../jobs/format.ts";
import { watchJob } from "../library.ts";
import { message } from "../locale.ts";
import { aadrInstallOutcome } from "./dna-test.ts";
import {
  downloadReference,
  readReferences,
  ReferenceRequestError,
  type Inventory,
  type ResourceState,
} from "../references/api.ts";
import { referenceText as t } from "../references/strings.ts";

const MICROARRAY_RESOURCES_CONTEXT = Symbol("microarray-resources");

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
  reviewAadr(approval?: string): Promise<void>;
  dismiss(): void;
  refresh(): Promise<void>;
}

export function useMicroarrayResources(enabled = true): MicroarrayResources {
  let inventory = $state<Inventory>();
  let reviewing = $state(false);
  let disclosure = $state<DownloadConsent>();
  let status = $state("");
  let error = $state("");
  let jobId = $state<string>();
  let stopWatch: (() => void) | undefined;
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

  async function refresh() {
    try {
      const result = await readReferences(controller.signal);
      if (!controller.signal.aborted) inventory = result;
    } catch {
      // Standalone previews without /api/next/references keep safe offline defaults.
    }
  }

  onMount(() => {
    if (enabled) void refresh();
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
    stopWatch = watchJob(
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
        void refresh();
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
        await refresh();
      } else if (result.kind === "started") {
        watchInstallJob(result.id);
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
    reviewAadr,
    dismiss,
    refresh,
  };
}

export function provideMicroarrayResources(enabled = true): MicroarrayResources {
  const resources = useMicroarrayResources(enabled);
  if (enabled) setContext(MICROARRAY_RESOURCES_CONTEXT, resources);
  return resources;
}

export function sharedMicroarrayResources(): MicroarrayResources | undefined {
  return getContext<MicroarrayResources | undefined>(MICROARRAY_RESOURCES_CONTEXT);
}
