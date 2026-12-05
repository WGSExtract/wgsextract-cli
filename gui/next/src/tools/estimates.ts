import type { Estimate } from "./api.ts";

const durationLabels: Record<string, string> = {
  under_hour: "Under an hour",
  one_to_four_hours: "One to four hours",
  over_four_hours: "Over four hours",
};

export function duration(plan: Estimate) {
  return durationLabels[plan.wall_time_class ?? ""] ?? "Unknown";
}

export function bytes(value?: number | null) {
  if (value == null || !Number.isFinite(value)) return "Unknown";
  const power = value >= 1 ? Math.min(4, Math.floor(Math.log(value) / Math.log(1024))) : 0;
  return `${new Intl.NumberFormat(undefined, { maximumFractionDigits: 1 }).format(value / 1024 ** power)} ${["B", "KiB", "MiB", "GiB", "TiB"][power]}`;
}

export function estimateSummary(plan: Estimate) {
  return [
    plan.wall_time_class && duration(plan),
    plan.memory_bytes != null && `${bytes(plan.memory_bytes)} peak RAM`,
    plan.output_bytes != null && `${bytes(plan.output_bytes)} output`,
  ]
    .filter(Boolean)
    .join(" · ");
}
