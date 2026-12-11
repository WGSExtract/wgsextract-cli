import { message } from "../locale.ts";
import { localPath, type Parameters } from "./operations.ts";

export function alignmentKind(path: string) {
  return /\.(bam|cram)$/i.exec(path)?.[1]?.toUpperCase();
}

export function acceptsAlignment(path: string) {
  return alignmentKind(path) !== undefined;
}

export function acceptsFastq(path: string) {
  return /\.(?:fq|fastq)(?:\.(?:gz|bgz))?$/i.test(path);
}

export function acceptsConversionSource(path: string) {
  return acceptsAlignment(path) || acceptsFastq(path);
}

export const conversions = [
  {
    op: "bam/to-cram",
    get label() {
      return message("next.data.convert.cram");
    },
    get detail() {
      return message("next.guided.convert.detail.same-aligned-reads-in-a-compact");
    },
    for: "BAM",
  },
  {
    op: "bam/to-bam",
    get label() {
      return message("next.data.convert.bam");
    },
    get detail() {
      return message("next.guided.convert.detail.an-indexed-bam-with-the-same");
    },
    for: "CRAM",
  },
  {
    op: "reads/sort",
    get label() {
      return message("next.data.convert.sorted-bam");
    },
    get detail() {
      return message("next.guided.convert.detail.rewrite-and-sort-a-bam-without");
    },
    for: "BAM",
  },
  {
    op: "bam/unalign",
    get label() {
      return message("next.data.convert.fastq");
    },
    get detail() {
      return message("next.guided.convert.detail.export-read-sequences-and-qualities-without");
    },
    for: "both",
  },
  {
    op: "bam/to-ubam",
    get label() {
      return message("next.data.convert.unaligned-bam");
    },
    get detail() {
      return message("next.guided.convert.detail.keeps-sequences-and-qualities-in-bam");
    },
    for: "both",
  },
  {
    op: "reads/subset",
    get label() {
      return message("next.data.convert.subset-reads");
    },
    get detail() {
      return message("next.guided.convert.detail.keep-a-fraction-of-the-aligned");
    },
    for: "both",
  },
] as const;

export type Conversion = (typeof conversions)[number]["op"];
export type ConversionParameters = Parameters & { input: string; outdir?: string };

export function conversionChoices(input: string) {
  if (acceptsFastq(input)) return conversions.filter(({ op }) => op === "bam/to-ubam");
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
  if (op === "reads/subset") {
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
