import { formatDepth, isCoverageOp } from "../coverage/model.ts";
import { ancestryRows } from "../guided/ancestry.ts";
import { formatNumber, message, plural } from "../locale.ts";
import { text } from "../strings.ts";
import { yHaplogroupDisplay, yMarkerEvidence } from "../y-result.ts";
import { percent } from "./format.ts";
import { sharedDnaOp } from "./shared-dna.ts";

type HeadlineJob = { op: string; result?: { metrics?: Record<string, unknown> } | null };

export function resultHeadline(job?: HeadlineJob) {
  const metrics = job?.result?.metrics;
  if (!metrics) return;
  if (job && isCoverageOp(job.op)) {
    const depth = metrics.ard_mapped ?? metrics.mean_depth;
    const shown = typeof depth === "number" ? formatDepth(depth) : undefined;
    if (shown) return message("next.coverage.sourceMean", { depth: shown });
  }
  if (job?.op === "ancestry/relate") {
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
  if (job?.op === sharedDnaOp) {
    const { segments, segment_total_cm: cm } = metrics;
    if (typeof segments === "number" && Number.isSafeInteger(segments) && typeof cm === "number" && Number.isFinite(cm))
      return message("next.jobs.headline.sharedDna", {
        cm: formatNumber(cm, { maximumFractionDigits: 1 }),
        segments: plural(
          { one: "next.jobs.headline.segments.one", other: "next.jobs.headline.segments.other" },
          segments
        ),
      });
  }
  if (job?.op === "lineage/mt" || job?.op === "lineage/y") {
    const haplogroup = typeof metrics.haplogroup === "string" ? metrics.haplogroup.trim() : "";
    if (haplogroup && job.op === "lineage/y") {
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
  if (job?.op === "ancestry/admixture") {
    const [top] = ancestryRows(metrics, 7);
    if (top) return message("next.jobs.headline.ancestry", { label: top.label, share: percent(top.share) });
  }
}
