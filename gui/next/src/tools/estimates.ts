import type { Estimate } from "./api.ts";
import { formatNumber, message } from "../locale.ts";

const durationLabels: Record<string, string> = {
  under_hour: "next.tools.estimate.underHour",
  one_to_four_hours: "next.tools.estimate.oneToFourHours",
  over_four_hours: "next.tools.estimate.overFourHours",
};

export function duration(plan: Estimate): string | undefined {
  const estimate = plan.wall_time_class ?? "";
  const label = Object.hasOwn(durationLabels, estimate) ? durationLabels[estimate] : undefined;
  return label ? message(label) : undefined;
}

export function bytes(value?: number | null): string | undefined {
  if (value == null || !Number.isFinite(value) || value < 0) return undefined;
  const power = value >= 1 ? Math.min(4, Math.floor(Math.log(value) / Math.log(1024))) : 0;
  return `${formatNumber(value / 1024 ** power, { maximumFractionDigits: 1 })} ${["B", "KiB", "MiB", "GiB", "TiB"][power]}`;
}

export function positiveBytes(value?: number | null): string | undefined {
  if (value == null || !Number.isFinite(value) || value <= 0) return undefined;
  return bytes(value);
}

export function estimateSummary(plan: Estimate) {
  const memory = positiveBytes(plan.memory_bytes);
  const output = positiveBytes(plan.output_bytes);
  return [
    duration(plan),
    memory && message("next.tools.estimate.memory", { size: memory }),
    output && message("next.tools.estimate.output", { size: output }),
  ]
    .filter(Boolean)
    .join(" · ");
}
