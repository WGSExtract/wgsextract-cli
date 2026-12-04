import type { GenomeFile, Person } from "./library.ts";
import { historicYResultNotice, type YResultJob } from "./sample-sex.ts";

export type LineageSummary =
  | { value: string; note?: string; notice?: never }
  | { notice: string; href: string; value?: never };

export function preferredLineage<T extends { job: YResultJob; file?: GenomeFile }>(
  entries: Iterable<T>, person?: Person, checking = false,
) {
  let fallback: T | undefined;
  for (const entry of entries) {
    const { job, file } = entry;
    const call = job.result?.metrics?.haplogroup;
    if (typeof call !== "string" || !call.trim()) continue;
    if (!historicYResultNotice(job, person, file)) return entry;
    fallback ??= entry;
  }
  return checking ? undefined : fallback;
}

export function yHaplogroupDisplay(value: string) {
  const match = /^([^()]+?\*)\s*\(x([^)]+)\)$/.exec(value.trim());
  const exclusions = match?.[2].split(",").map((part) => part.trim());
  const complete = exclusions?.length && exclusions.every((branch) => branch && !/…|\.{3}/.test(branch));
  const basal = /^(?:BT|CT|A)\*?$/i.test(match?.[1] ?? value.trim());
  return {
    label: match && complete && value.length > 56 ? `${match[1]} (excluding ${exclusions.length} subclades)` : value,
    exclusions: match && complete && value.length > 56 ? exclusions : undefined,
    basal,
  };
}
