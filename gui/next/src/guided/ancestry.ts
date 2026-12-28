export const isVcf = (path: string) => /\.vcf(?:\.(?:gz|bgz))?$/i.test(path.trim());
const isCfastaPath = (path: string) => /\.(?:cfa|bfa)(?:\.(?:gz|bgz))?$/i.test(path.trim());

export function ancestrySource(path: string) {
  const value = path.trim();
  if (isVcf(value) || isCfastaPath(value) || /\.(?:bam|cram|bcf)$/i.test(value)) return "genome";
  if (/\.(?:(?:txt|csv|tsv|raw)(?:\.gz)?|zip)$/i.test(value)) return "kit";
}

export function supportsLineage(path: string, line: "y" | "mt") {
  const kind = ancestrySource(path);
  return (kind === "genome" || kind === "kit") && !(line === "mt" && /\.bcf$/i.test(path.trim()));
}

export const lineageOptions = [
  {
    key: "y",
    op: "lineage/y",
    get title() {
      return message("next.lineage.paternal");
    },
    get description() {
      return message("next.lineage.paternalHelp");
    },
    score: "qc_score",
  },
  {
    key: "mt",
    op: "lineage/mt",
    get title() {
      return message("next.lineage.maternal");
    },
    get description() {
      return message("next.lineage.maternalHelp");
    },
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

// Names from ancestry-ref-1 component metadata, also written to the CLI Admixture TSV.
const componentLabels = new Map<string, string>([
  ["ancestry_k7_sub_saharan_african", "next.guided.ancestry.component.k7_sub_saharan_african"],
  ["ancestry_k7_indigenous_american", "next.guided.ancestry.component.k7_indigenous_american"],
  ["ancestry_k7_central_and_south_asian", "next.guided.ancestry.component.k7_central_and_south_asian"],
  ["ancestry_k7_east_asian", "next.guided.ancestry.component.k7_east_asian"],
  ["ancestry_k7_european", "next.guided.ancestry.component.k7_european"],
  ["ancestry_k7_middle_eastern", "next.guided.ancestry.component.k7_middle_eastern"],
  ["ancestry_k7_oceanian", "next.guided.ancestry.component.k7_oceanian"],
  ["ancestry_k12_southeast_asian", "next.guided.ancestry.component.k12_southeast_asian"],
  ["ancestry_k12_northeast_asian", "next.guided.ancestry.component.k12_northeast_asian"],
  ["ancestry_k12_west_african_senegambia", "next.guided.ancestry.component.k12_west_african_senegambia"],
  ["ancestry_k12_west_central_and_east_african", "next.guided.ancestry.component.k12_west_central_and_east_african"],
  [
    "ancestry_k12_central_and_southern_african_forager",
    "next.guided.ancestry.component.k12_central_and_southern_african_forager",
  ],
  [
    "ancestry_k12_indigenous_american_north_and_central",
    "next.guided.ancestry.component.k12_indigenous_american_north_and_central",
  ],
  ["ancestry_k12_indigenous_american_amazonian", "next.guided.ancestry.component.k12_indigenous_american_amazonian"],
  ["ancestry_k12_south_asian", "next.guided.ancestry.component.k12_south_asian"],
  [
    "ancestry_k12_central_asian_and_iranian_plateau",
    "next.guided.ancestry.component.k12_central_asian_and_iranian_plateau",
  ],
  [
    "ancestry_k12_middle_eastern_and_mediterranean",
    "next.guided.ancestry.component.k12_middle_eastern_and_mediterranean",
  ],
  ["ancestry_k12_northern_european", "next.guided.ancestry.component.k12_northern_european"],
  ["ancestry_k12_oceanian", "next.guided.ancestry.component.k12_oceanian"],
]);

const minorWords = new Set(["a", "an", "and", "as", "at", "by", "for", "in", "of", "on", "or", "the", "to", "with"]);

function ancestryLabel(key: string, prefix: string) {
  const labelKey = componentLabels.get(key);
  if (labelKey) return message(labelKey);
  return key
    .slice(prefix.length)
    .split("_")
    .map((word, index) => (index > 0 && minorWords.has(word) ? word : word.charAt(0).toUpperCase() + word.slice(1)))
    .join(" ");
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
          label: ancestryLabel(key, prefix),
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
import { formatNumber, message } from "../locale.ts";
