import { ancestryRows } from "../guided/ancestry.ts";
import { formatNumber, message, plural } from "../locale.ts";
import { text } from "../strings.ts";
import { yHaplogroupDisplay, yMarkerEvidence } from "../y-result.ts";
import { percent } from "./format.ts";

type HeadlineJob = { op: string; result?: { metrics?: Record<string, unknown> } | null };
export function resultHeadline(job?: HeadlineJob) {
  const metrics = job?.result?.metrics;
  if (!metrics) return;
  if (job?.op === "info/coverage-sample" || job?.op === "info/calculate-coverage") {
    const depth = metrics.ard_mapped ?? metrics.mean_depth;
    if (typeof depth === "number" && Number.isFinite(depth) && depth >= 0)
      return message("next.jobs.headline.depth", { depth: formatNumber(depth, { maximumFractionDigits: 2 }) });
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
      return message("next.jobs.headline.relatedness", {
        samples: plural({ one: "next.jobs.headline.samples.one", other: "next.jobs.headline.samples.other" }, samples),
        pairs: plural({ one: "next.jobs.headline.pairs.one", other: "next.jobs.headline.pairs.other" }, pairs),
      });
    }
  }
  if (job?.op === "lineage/mt-haplogroup" || job?.op === "lineage/y-haplogroup") {
    const haplogroup = typeof metrics.haplogroup === "string" ? metrics.haplogroup.trim() : "";
    if (haplogroup && job.op === "lineage/y-haplogroup") {
      const call = yHaplogroupDisplay(haplogroup);
      const { few } = yMarkerEvidence(metrics);
      return [
        message("next.jobs.headline.y", { haplogroup: call.label }),
        call.basal && text.yBasalCall,
        few && text.yFewMarkers,
      ]
        .filter(Boolean)
        .join(" · ");
    }
    if (haplogroup) return message("next.jobs.headline.mt", { haplogroup });
  }
  if (job?.op === "qc/ancestry") {
    const [top] = ancestryRows(metrics, 7);
    if (top) return message("next.jobs.headline.ancestry", { label: top.label, share: percent(top.share) });
  }
}
