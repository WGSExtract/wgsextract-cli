import { localPath, type Parameters } from "./operations.ts";

export function alignmentKind(path: string) {
  return /\.(bam|cram)$/i.exec(path)?.[1]?.toUpperCase();
}

export function acceptsAlignment(path: string) {
  return alignmentKind(path) !== undefined;
}

export const conversions = [
  {
    op: "bam/to-cram",
    label: "CRAM",
    detail: "Same aligned reads in a compact format. Needs the exact reference to open.",
    for: "BAM",
  },
  { op: "bam/to-bam", label: "BAM", detail: "An indexed BAM with the same aligned reads.", for: "CRAM" },
  { op: "bam/sort", label: "Sorted BAM", detail: "Rewrite and sort a BAM without changing its build.", for: "BAM" },
  {
    op: "bam/unalign",
    label: "FASTQ",
    detail: "Export read sequences and qualities without their map positions.",
    for: "both",
  },
  {
    op: "bam/to-ubam",
    label: "Unaligned BAM",
    detail: "Keeps sequences and qualities in BAM and removes alignment information.",
    for: "both",
  },
  {
    op: "extract/bam-subset",
    label: "Subset reads",
    detail: "Keep a fraction of the aligned reads in a new BAM.",
    for: "both",
  },
] as const;

export type Conversion = (typeof conversions)[number]["op"];
export type ConversionParameters = Parameters & { input: string; outdir?: string };

export function conversionChoices(input: string) {
  const kind = alignmentKind(input);
  return kind ? conversions.filter((choice) => choice.for === "both" || choice.for === kind) : [];
}

export function validPath(path: string) {
  return localPath(path) && path === path.trimStart() && !path.includes("\0");
}

export function validPercent(percent?: number) {
  return percent !== undefined && Number.isFinite(percent) && percent >= 0.01 && percent <= 99.99;
}

export function convertRequest(options: {
  input: string;
  op?: Conversion;
  reference?: string;
  outdir?: string;
  version?: string;
  percent?: number;
  threads?: number;
}): ConversionParameters | undefined {
  const { input, op, reference, outdir, version, percent, threads } = options;
  if (!op || !validPath(input) || !conversionChoices(input).some((choice) => choice.op === op)) return;
  if ([reference, outdir].some((value) => value && !validPath(value))) return;
  const params: ConversionParameters = { input, network: "off" };
  if (reference) params.ref = reference;
  if (outdir) params.outdir = outdir;
  if (op === "bam/to-cram" && version) {
    if (!["2.1", "3.0", "3.1"].includes(version)) return;
    params.cram_version = version;
  }
  if (threads !== undefined) {
    if (!Number.isSafeInteger(threads) || threads < 1) return;
    params.threads = threads;
  }
  if (op === "extract/bam-subset") {
    if (percent === undefined || !validPercent(percent)) return;
    params.fraction = percent / 100;
  }
  return params;
}

export function outputParent(input: string) {
  const windows = /^[a-z]:/i.test(input);
  const slash = Math.max(input.lastIndexOf("/"), windows ? input.lastIndexOf("\\") : -1);
  const parent = input.slice(0, slash + 1);
  const alreadyInOutput = windows ? /[\\/]WGSEv6[\\/]$/i : /\/WGSEv6\/$/;
  return alreadyInOutput.test(parent) ? parent : `${parent}WGSEv6`;
}

export function runFolder(parent: string, nonce: string) {
  return childPath(parent, `convert-${nonce}`);
}

export function childPath(parent: string, name: string) {
  const windows = /^[a-z]:/i.test(parent);
  const end = windows ? /[\\/]$/ : /\/$/;
  return `${parent}${end.test(parent) ? "" : windows ? "\\" : "/"}${name}`;
}
