export const isVcf = (path: string) => /\.vcf(?:\.(?:gz|bgz))?$/i.test(path.trim());

export function ancestrySource(path: string) {
  const value = path.trim();
  if (isVcf(value) || /\.(?:bam|cram|bcf)$/i.test(value)) return "genome";
  if (/\.(?:(?:txt|csv|tsv|raw)(?:\.gz)?|zip)$/i.test(value)) return "kit";
}

export function supportsLineage(path: string, line: "y" | "mt") {
  return ancestrySource(path) === "genome" && !(line === "mt" && /\.bcf$/i.test(path.trim()));
}

export const lineageOptions = [
  {
    key: "y",
    op: "lineage/y-haplogroup",
    title: "Paternal line",
    description: "Y-DNA, father to son",
    score: "qc_score",
  },
  {
    key: "mt",
    op: "lineage/mt-haplogroup",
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

export function ancestryRows(metrics: Record<string, unknown>, level: 7 | 12) {
  const prefix = `ancestry_k${level}_`;
  return Object.entries(metrics)
    .flatMap(([key, value]) => {
      if (!key.startsWith(prefix) || /_(lower|upper)$/.test(key) || !proportion(value)) return [];
      const lower = metrics[`${key}_lower`],
        upper = metrics[`${key}_upper`];
      return [
        {
          label: key.slice(prefix.length).replaceAll("_", " "),
          share: value,
          interval: proportion(lower) && proportion(upper) && lower <= upper ? [lower, upper] : [],
        },
      ];
    })
    .sort((a, b) => b.share - a.share);
}

export function reportedPopulations(details: Record<string, unknown> | undefined, level: 7 | 12, component: string) {
  const populations = details?.reference_populations;
  if (!populations || typeof populations !== "object") return [];
  const key = `ancestry_k${level}_${component.replaceAll(" ", "_")}`;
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
export const ancestryColour = (index: number) => `var(--v2-s${(index % 7) + 1})`;
import { formatNumber } from "../locale.ts";
