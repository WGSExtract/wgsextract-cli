export const isVcf = (path: string) => /\.vcf(?:\.(?:gz|bgz))?$/i.test(path.trim());
const isDfastaPath = (path: string) => /\.dfna(?:\.(?:gz|bgz))?$/i.test(path.trim());

export function ancestrySource(path: string) {
  const value = path.trim();
  if (isVcf(value) || isDfastaPath(value) || /\.(?:bam|cram|bcf)$/i.test(value)) return "genome";
  if (/\.(?:(?:txt|csv|tsv|raw)(?:\.gz)?|zip)$/i.test(value)) return "kit";
}

export function supportsLineage(path: string, line: "y" | "mt") {
  return ancestrySource(path) === "genome" && !(line === "mt" && /\.bcf$/i.test(path.trim()));
}

export const lineageOptions = [
  {
    key: "y",
    op: "lineage/y",
    title: "Paternal line",
    description: "Y-DNA, father to son",
    score: "qc_score",
  },
  {
    key: "mt",
    op: "lineage/mt",
    title: "Maternal line",
    description: "mtDNA, mother to children",
    score: "haplogroup_quality",
  },
] as const;

export function reportedTree(details?: Record<string, unknown>) {
  const tree = details?.tree;
  if (!tree || typeof tree !== "object") return "";
  const record = tree as Record<string, unknown>;
  return [record.name, record.version]
    .filter((value) => typeof value === "number" || typeof value === "string")
    .join(" · ");
}

export function reportedYMarkerCount(details: Record<string, unknown> | undefined, haplogroup: unknown) {
  if (typeof haplogroup !== "string" || !haplogroup || !Array.isArray(details?.predictions)) return;
  for (const prediction of details.predictions as unknown[]) {
    if (!prediction || typeof prediction !== "object" || !("Hg" in prediction) || prediction.Hg !== haplogroup)
      continue;
    const raw = "Valid_markers" in prediction ? prediction.Valid_markers : undefined;
    const count = typeof raw === "string" && /^\d+$/.test(raw) ? Number(raw) : raw;
    if (typeof count === "number" && Number.isSafeInteger(count) && count >= 0) return count;
  }
}

export function runFolder(input: string, id: string, prefix = "ancestry") {
  const windows = /^[a-z]:/i.test(input);
  const split = windows ? Math.max(input.lastIndexOf("/"), input.lastIndexOf("\\")) : input.lastIndexOf("/");
  const separator = input[split];
  const parent = input.slice(0, split);
  const folder = parent
    .split(windows ? /[/\\]/ : "/")
    .at(-1)
    ?.toLowerCase();
  const workspace = folder === "wgsev6" ? parent : `${parent}${separator}WGSEv6`;
  return `${workspace}${separator}${prefix}-${id}`;
}

/** K=7, K=12, or the optional regional view of named regions. */
export type AncestryView = 7 | 12 | "regions";

export function ancestryRows(metrics: Record<string, unknown>, view: AncestryView) {
  const prefix = view === "regions" ? "ancestry_regions_" : `ancestry_k${view}_`;
  return Object.entries(metrics)
    .flatMap(([key, value]) => {
      // `ancestry_regions_version` names the reference file, not a region.
      if (!key.startsWith(prefix) || key === `${prefix}version` || /_(lower|upper)$/.test(key) || !proportion(value))
        return [];
      const lower = metrics[`${key}_lower`],
        upper = metrics[`${key}_upper`];
      const interval: readonly [] | readonly [number, number] =
        proportion(lower) && proportion(upper) && lower <= upper ? [lower, upper] : [];
      return [
        {
          key,
          label: key.slice(prefix.length).replaceAll("_", " "),
          share: value,
          interval,
        },
      ];
    })
    .sort((a, b) => b.share - a.share);
}

export function reportedPopulations(details: Record<string, unknown> | undefined, key: string) {
  const populations = details?.reference_populations;
  if (!populations || typeof populations !== "object") return [];
  const names = (populations as Record<string, unknown>)[key];
  return Array.isArray(names)
    ? names.filter((name): name is string => typeof name === "string" && Boolean(name.trim()))
    : [];
}

function proportion(value: unknown): value is number {
  return typeof value === "number" && value >= 0 && value <= 1;
}

export const percent = {
  format: (fraction: number) => formatNumber(fraction, { style: "percent", maximumFractionDigits: 1 }),
};
import { formatNumber } from "../locale.ts";
