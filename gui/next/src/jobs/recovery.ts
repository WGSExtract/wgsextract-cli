import { fieldType, type InputSchema, type Params, type Scalar } from "../tools/schema.ts";
import { active, type Job } from "./api.ts";

// These operations put their main output in outdir. Operations that write next
// to an input or expose independent output paths need their own recovery flow.
const redirectable = new Set(["align", "realign", "bam/sort", "microarray"]);
const reset = new Set([
  "outdir", "network", "download", "allow_large_download", "force", "restart", "force_steps",
  "force_extract", "no_preflight", "no_gpu_memory_check",
]);

export function canRedirect(job: Job) {
  return !active(job) && (job.status === "failed" || job.status === "interrupted") &&
    job.lane !== "download" && redirectable.has(job.op);
}

function scalar(value: unknown): value is Scalar {
  return typeof value === "string" || typeof value === "boolean" ||
    (typeof value === "number" && Number.isFinite(value) && (!Number.isInteger(value) || Number.isSafeInteger(value)));
}

export function alternateParams(job: Job, schema: InputSchema, folder: string): Params | undefined {
  if (!canRedirect(job) || !job.params || !schema.properties.outdir ||
    fieldType(schema.properties.outdir) !== "string" || !folder || folder === job.params.outdir) return;
  const params: Params = { outdir: folder, network: "off" };
  for (const [name, value] of Object.entries(job.params)) {
    if (value === null || reset.has(name)) continue;
    if (!Object.hasOwn(schema.properties, name)) return;
    if (!scalar(value) && !(Array.isArray(value) && value.every(scalar))) return;
    params[name] = value;
  }
  if (Object.hasOwn(schema.properties, "download")) params.download = false;
  return params;
}

export function diskShortfall(code?: string) {
  return code === "estimated_disk_shortfall";
}
