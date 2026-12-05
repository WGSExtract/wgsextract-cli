import type { Estimate } from "./api.ts";
import { formatNumber, message } from "../locale.ts";

const durationLabels: Record<string, string> = {
  under_hour: "next.tools.estimate.underHour",
  one_to_four_hours: "next.tools.estimate.oneToFourHours",
  over_four_hours: "next.tools.estimate.overFourHours",
};

export function duration(plan: Estimate) {
  const estimate = plan.wall_time_class ?? "";
  return message(Object.hasOwn(durationLabels, estimate) ? durationLabels[estimate] : "next.tools.estimate.unknown");
}

export function bytes(value?: number | null) {
  if (value == null || !Number.isFinite(value)) return message("next.tools.estimate.unknown");
  const power = value >= 1 ? Math.min(4, Math.floor(Math.log(value) / Math.log(1024))) : 0;
  return `${formatNumber(value / 1024 ** power, { maximumFractionDigits: 1 })} ${["B", "KiB", "MiB", "GiB", "TiB"][power]}`;
}

export function estimateSummary(plan: Estimate) {
  return [
    plan.wall_time_class && duration(plan),
    plan.memory_bytes != null && message("next.tools.estimate.memory", { size: bytes(plan.memory_bytes) }),
    plan.output_bytes != null && message("next.tools.estimate.output", { size: bytes(plan.output_bytes) }),
  ]
    .filter(Boolean)
    .join(" · ");
}
