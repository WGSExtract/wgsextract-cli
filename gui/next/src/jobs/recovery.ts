import type { Job } from "./api.ts";

export function canResumeDownload(job: Job) {
  return (
    job.lane === "download" &&
    !!job.started &&
    (job.status === "failed" || job.status === "interrupted" || job.status === "cancelled")
  );
}

// These operations put their main output in outdir. Operations that write next
// to an input or expose independent output paths need their own recovery flow.
const redirectable = new Set(["align", "realign", "bam/sort", "microarray"]);

export function canRedirect(job: Job) {
  return (
    (job.status === "failed" || job.status === "interrupted") && job.lane !== "download" && redirectable.has(job.op)
  );
}

export function diskShortfall(code?: string) {
  return code === "estimated_disk_shortfall";
}
