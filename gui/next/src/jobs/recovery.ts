import { destructivePolicy } from "../../../app/shared/policy.ts";
import type { Job } from "./api.ts";

export function needsPublicData(job: Job) {
  return (
    job.error?.code === "public_data_missing" ||
    job.result?.error?.code === "public_data_missing" ||
    job.failure?.reason === "public_data" ||
    job.failure?.reason === "offline"
  );
}

export function publicDataHref(job: Pick<Job, "op" | "reference_download">) {
  return job.op === "ref/library" || Boolean(job.reference_download)
    ? "/next/references/genomes"
    : "/next/references/data";
}

export function canReviewDownload(job: Job) {
  return job.review_download && (job.status === "failed" || job.status === "interrupted");
}

export function canResumeDownload(job: Job) {
  return (
    job.lane === "download" &&
    !!job.started &&
    (job.status === "failed" || job.status === "interrupted" || job.status === "cancelled")
  );
}

// These operations put their main output in outdir. Operations that write next
// to an input or expose independent output paths need their own recovery flow.
const redirectable = new Set(["reads/align", "reads/realign", "reads/sort", "microarray"]);

export function canRedirect(job: Job) {
  return (
    (job.status === "failed" || job.status === "interrupted") && job.lane !== "download" && redirectable.has(job.op)
  );
}

export function diskShortfall(code?: string) {
  return code === "estimated_disk_shortfall";
}

// Always-destructive operations must be re-confirmed from their tool form, not
// replayed via "Start over". Field-level destructive jobs also carry
// `job.destructive === true` from the server.
const nonRerunnableOps = new Set([
  "bam/remove-source",
  "reads/unindex",
  "vcf/unindex",
  "library/facts/unset",
  "ref/library-delete",
  "vep/delete",
  "library/remove",
]);

export function canRerun(job: Pick<Job, "op" | "destructive">) {
  if (!destructivePolicy().forbid_destructive_one_click_rerun) return true;
  return job.destructive !== true && !nonRerunnableOps.has(job.op);
}
