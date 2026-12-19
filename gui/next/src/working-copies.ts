import type { WorkingCopyUsage } from "../../app/shared/generated/server-transport.ts";
import { bytes } from "./jobs/format.ts";

export type { WorkingCopyUsage };
export type WorkingCopyPolicy = "auto" | "always" | "never";
export type WorkingCopy = { id: string; name: string; bytes: number; last_used: number; in_use: boolean };
type CopyResponse = Omit<WorkingCopy, "name"> & { source: string };

export function copyInventory(response: { idle_hours: number; copies: CopyResponse[] }) {
  return {
    idleHours: response.idle_hours,
    copies: response.copies.map(({ id, source, bytes, last_used, in_use }) => ({
      id,
      bytes,
      last_used,
      in_use,
      name: source.split(/[\\/]/).at(-1) ?? "",
    })),
  };
}

export function idleText(template: string, hours: number) {
  return template.replace("%{hours}", formatNumber(hours, { maximumFractionDigits: 3 }));
}

export function copyUsageText(labels: Record<string, string>, usage: WorkingCopyUsage | undefined) {
  if (!usage || !labels.jobUsage) return;
  return idleText(labels.jobUsage, usage.idle_hours).replace("%{size}", bytes(usage.bytes));
}
import { formatNumber } from "./locale.ts";
