import { ancestryRows } from "../guided/ancestry.ts";
import { text } from "../strings.ts";
import { yHaplogroupDisplay, yMarkerEvidence } from "../y-result.ts";
import { percent } from "./format.ts";

type HeadlineJob = { op: string; result?: { metrics?: Record<string, unknown> } | null };
const depthFormat = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 });
const countFormat = new Intl.NumberFormat();

export function resultHeadline(job?: HeadlineJob) {
  const metrics = job?.result?.metrics;
  if (!metrics) return;
  if (job?.op === "info/coverage-sample" || job?.op === "info/calculate-coverage") {
    const depth = metrics.ard_mapped ?? metrics.mean_depth;
    if (typeof depth === "number" && Number.isFinite(depth) && depth >= 0)
      return `${depthFormat.format(depth)}× mean depth`;
  }
  if (job?.op === "qc/relate") {
    const { samples, pairs } = metrics;
    if (
      typeof samples === "number" &&
      Number.isSafeInteger(samples) &&
      samples >= 0 &&
      typeof pairs === "number" &&
      Number.isSafeInteger(pairs) &&
      pairs >= 0
    ) {
      return `${countFormat.format(samples)} ${samples === 1 ? "sample" : "samples"}, ${countFormat.format(pairs)} ${pairs === 1 ? "pair" : "pairs"} compared`;
    }
  }
  if (job?.op === "lineage/mt-haplogroup" || job?.op === "lineage/y-haplogroup") {
    const haplogroup = typeof metrics.haplogroup === "string" ? metrics.haplogroup.trim() : "";
    if (haplogroup && job.op === "lineage/y-haplogroup") {
      const call = yHaplogroupDisplay(haplogroup);
      const { few } = yMarkerEvidence(metrics);
      return [`Y haplogroup: ${call.label}`, call.basal && text.yBasalCall, few && text.yFewMarkers]
        .filter(Boolean)
        .join(" · ");
    }
    if (haplogroup) return `mtDNA haplogroup: ${haplogroup}`;
  }
  if (job?.op === "qc/ancestry") {
    const [top] = ancestryRows(metrics, 7);
    if (top) return `Top component: ${top.label} (${percent(top.share)})`;
  }
}
