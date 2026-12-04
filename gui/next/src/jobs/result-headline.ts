import { ancestryRows } from "../guided/ancestry.ts";
import { percent } from "./format.ts";

type HeadlineJob = { op: string; result?: { metrics?: Record<string, unknown> } | null };
const depthFormat = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 });
const countFormat = new Intl.NumberFormat();

export function resultHeadline(job?: HeadlineJob) {
  const metrics = job?.result?.metrics;
  if (!metrics) return;
  if (job?.op === "info/coverage-sample" || job?.op === "info/calculate-coverage") {
    const depth = metrics.ard_mapped ?? metrics.mean_depth;
    if (typeof depth === "number" && Number.isFinite(depth) && depth >= 0) return `${depthFormat.format(depth)}× mean depth`;
  }
  if (job?.op === "qc/relate") {
    const { samples, pairs } = metrics;
    if (typeof samples === "number" && Number.isSafeInteger(samples) && samples >= 0
      && typeof pairs === "number" && Number.isSafeInteger(pairs) && pairs >= 0) {
      return `${countFormat.format(samples)} ${samples === 1 ? "sample" : "samples"}, ${countFormat.format(pairs)} ${pairs === 1 ? "pair" : "pairs"} compared`;
    }
  }
  if (job?.op === "lineage/mt-haplogroup" || job?.op === "lineage/y-haplogroup") {
    const haplogroup = typeof metrics.haplogroup === "string" ? metrics.haplogroup.trim() : "";
    if (haplogroup) return `${job.op === "lineage/mt-haplogroup" ? "mtDNA" : "Y"} haplogroup: ${haplogroup.length > 56 ? `${haplogroup.slice(0, 55)}…` : haplogroup}`;
  }
  if (job?.op === "qc/ancestry") {
    const [top] = ancestryRows(metrics, 7);
    if (top) return `Top component: ${top.label} (${percent(top.share)})`;
  }
}
