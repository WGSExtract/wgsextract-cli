import { bytes } from "../jobs/format.ts";
import { message } from "../locale.ts";
import type { Estimate } from "../tools/api.ts";

export type GuidedEstimate = Estimate & {
  wall_time_class?: "under_hour" | "one_to_four_hours" | "over_four_hours" | null;
  disk?: { paths: string[]; estimated_bytes: number | null; available_bytes: number | null }[] | null;
};

export interface EstimatePart {
  key: string;
  label?: string;
  value: string;
  title?: string;
}

export function estimatedBytes(value: unknown): string | undefined {
  return typeof value === "number" && Number.isFinite(value) && value > 0 ? bytes(value) : undefined;
}

export function availableBytes(value: unknown): string | undefined {
  return typeof value === "number" && Number.isFinite(value) && value >= 0 ? bytes(value) : undefined;
}

export function estimatedTime(value: GuidedEstimate["wall_time_class"]): string | undefined {
  switch (value) {
    case "under_hour":
      return message("next.tools.estimate.underHour");
    case "one_to_four_hours":
      return message("next.tools.estimate.oneToFourHours");
    case "over_four_hours":
      return message("next.tools.estimate.overFourHours");
    default:
      return undefined;
  }
}

export function estimateParts(estimate?: GuidedEstimate): EstimatePart[] {
  if (!estimate) return [];
  const parts: EstimatePart[] = [];
  const output = estimatedBytes(estimate.output_bytes);
  if (output) parts.push({ key: "output", label: message("next.ui.guided.estimateSummary.output"), value: output });
  const temp = estimatedBytes(estimate.temp_bytes);
  if (temp) parts.push({ key: "temp", label: message("next.ui.guided.estimateSummary.temporary-space"), value: temp });
  const time = estimatedTime(estimate.wall_time_class);
  if (time) parts.push({ key: "time", label: message("next.ui.guided.estimateSummary.time"), value: time });
  for (const [index, disk] of (estimate.disk ?? []).entries()) {
    const available = availableBytes(disk.available_bytes);
    const needed = estimatedBytes(disk.estimated_bytes);
    if (!available && !needed) continue;
    const text =
      available && needed
        ? message("next.ui.guided.preflight.capacity", { available, needed })
        : available
          ? message("next.ui.guided.preflight.capacity-available", { available })
          : message("next.ui.guided.preflight.capacity-needed", { needed: needed ?? "" });
    parts.push({ key: `disk-${index}`, value: text, title: disk.paths.join("\n") || undefined });
  }
  return parts;
}
