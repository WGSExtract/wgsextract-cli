import type { JobsApi } from "../jobs/api.ts";
import { message } from "../locale.ts";
import type { RepairHint } from "../repair.ts";
import { lookupJob } from "./api.ts";
import { isTerminalDownloadStatus } from "./public-data.ts";

const INLINE_REPAIR_OPS = new Set<RepairHint["op"]>([
  "reads/index",
  "vcf/index",
  "reads/sort",
  "vcf/sort",
  "vcf/compress",
  "ref/index",
]);

export function canInlineRepair(repair: RepairHint | undefined, fromOp = ""): repair is RepairHint {
  return Boolean(repair && !repair.requires_consent && repair.op !== fromOp && INLINE_REPAIR_OPS.has(repair.op));
}

export function inlineRepairLabel(repair: RepairHint, code?: string): string {
  if (repair.op === "reads/index" || repair.op === "vcf/index") {
    if (code === "index_stale" || code === "index_mismatch") return message("next.library.repair.rebuildRun");
    return repair.op === "vcf/index"
      ? message("next.data.run.vcf-index.action")
      : message("next.data.catalog.index-bam-or-cram");
  }
  if (repair.op === "reads/sort") return message("next.data.catalog.coordinate-sort-and-index");
  if (repair.op === "vcf/sort") return message("next.library.repair.queueSort");
  if (repair.op === "vcf/compress") return message("next.data.catalog.compress-vcf-with-bgzf");
  if (repair.op === "ref/index") return message("next.data.catalog.index-reference-fasta");
  return message("next.shell.reviewFix");
}

function pause(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal.aborted) {
      reject(new DOMException("Aborted", "AbortError"));
      return;
    }
    const timer = setTimeout(() => {
      signal.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    function onAbort() {
      clearTimeout(timer);
      reject(new DOMException("Aborted", "AbortError"));
    }
    signal.addEventListener("abort", onAbort, { once: true });
  });
}

export async function waitForRepairJob(
  id: string,
  signal: AbortSignal,
  api?: JobsApi,
  pollMs = 600
): Promise<"succeeded" | "failed" | "cancelled"> {
  while (true) {
    signal.throwIfAborted();
    const job = api ? await api.get(id, signal) : await lookupJob(id, signal);
    signal.throwIfAborted();
    if (isTerminalDownloadStatus(job.status)) {
      return job.status === "succeeded" ? "succeeded" : job.status === "cancelled" ? "cancelled" : "failed";
    }
    await pause(pollMs, signal);
  }
}
