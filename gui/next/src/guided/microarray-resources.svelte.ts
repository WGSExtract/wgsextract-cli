import { onMount } from "svelte";
import type { DownloadConsent } from "../jobs/consent.ts";
import { jobHref } from "../jobs/format.ts";
import { watchJob } from "../library.ts";
import { message } from "../locale.ts";
import {
  downloadReference,
  readReferences,
  ReferenceRequestError,
  type Inventory,
  type ResourceState,
} from "../references/api.ts";
import { referenceText as t } from "../references/strings.ts";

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

export function useMicroarrayResources(): MicroarrayResources {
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
    void refresh();
    return () => {
      controller.abort();
      stopWatch?.();
      stopWatch = undefined;
    };
  });

  async function reviewAadr(approval?: string) {
    if (reviewing) return;
    reviewing = true;
    status = "";
    error = "";
    try {
      const result = await downloadReference(
        { kind: "resource", id: "aadr", label: message("next.references.aadr") },
        approval,
        controller.signal
      );
      if (controller.signal.aborted) return;
      if (result.kind === "review") {
        disclosure = result.consent;
      } else if (result.kind === "installed") {
        disclosure = undefined;
        await refresh();
      } else if (result.kind === "started") {
        disclosure = undefined;
        jobId = result.id;
        status = t.started;
        stopWatch?.();
        stopWatch = watchJob(
          result.id,
          () => {},
          (terminal) => {
            if (terminal === "succeeded" && !controller.signal.aborted) {
              status = "";
              jobId = undefined;
              void refresh();
            }
          }
        );
      } else {
        disclosure = undefined;
        error = t.startUncertain;
      }
    } catch (cause) {
      if (controller.signal.aborted) return;
      disclosure = undefined;
      const uncertain = Boolean(approval) && !(cause instanceof ReferenceRequestError && cause.status < 500);
      error = uncertain
        ? t.startUncertain
        : cause instanceof ReferenceRequestError && cause.status < 500
          ? cause.message
          : approval
            ? t.startRefused
            : t.reviewFailed;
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
