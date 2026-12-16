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
    id: "cram",
    op: "reads/convert",
    to: "cram",
    get label() {
      return message("next.data.convert.cram");
    },
    get detail() {
      return message("next.guided.convert.detail.same-aligned-reads-in-a-compact");
    },
    for: "BAM",
  },
  {
    id: "bam",
    op: "reads/convert",
    to: "bam",
    get label() {
      return message("next.data.convert.bam");
    },
    get detail() {
      return message("next.guided.convert.detail.an-indexed-bam-with-the-same");
    },
    for: "CRAM",
  },
  {
    id: "sort",
    op: "reads/sort",
    to: undefined,
    get label() {
      return message("next.data.convert.sorted-bam");
    },
    get detail() {
      return message("next.guided.convert.detail.rewrite-and-sort-a-bam-without");
    },
    for: "BAM",
  },
  {
    id: "fastq",
    op: "reads/convert",
    to: "fastq",
    get label() {
      return message("next.data.convert.fastq");
    },
    get detail() {
      return message("next.guided.convert.detail.export-read-sequences-and-qualities-without");
    },
    for: "both",
  },
  {
    id: "ubam",
    op: "reads/convert",
    to: "ubam",
    get label() {
      return message("next.data.convert.unaligned-bam");
    },
    get detail() {
      return message("next.guided.convert.detail.keeps-sequences-and-qualities-in-bam");
    },
    for: "both",
  },
  {
    id: "subset",
    op: "reads/subset",
    to: undefined,
    get label() {
      return message("next.data.convert.subset-reads");
    },
    get detail() {
      return message("next.guided.convert.detail.keep-a-fraction-of-the-aligned");
    },
    for: "both",
  },
] as const;

export type ConversionItem = (typeof conversions)[number];
export type ConversionId = ConversionItem["id"];
export type Conversion = ConversionItem["op"];
export type ConvertFormat = NonNullable<ConversionItem["to"]>;
export type ConversionParameters = Parameters & { input: string; outdir?: string };

export function conversionChoices(input: string) {
  if (acceptsFastq(input)) return conversions.filter(({ id }) => id === "ubam");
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
  choice?: ConversionItem | ConversionId;
  reference?: string;
  outdir?: string;
  version?: string;
  percent?: number;
  threads?: number;
}): ConversionParameters | undefined {
  const { input, reference, outdir, version, percent, threads } = options;
  const target =
    typeof options.choice === "string" ? conversions.find((item) => item.id === options.choice) : options.choice;
  if (!target || !validPath(input) || !conversionChoices(input).some((choice) => choice.id === target.id)) return;
  const usesReference = !(target.id === "ubam" && acceptsFastq(input));
  if ([usesReference ? reference : undefined, outdir].some((value) => value && !validPath(value))) return;
  const params: ConversionParameters = { input, network: "off" };
  if (target.to) params.to = target.to;
  if (usesReference && reference) params.ref = reference;
  if (outdir) params.outdir = outdir;
  if (target.id === "cram" && version) {
    if (!["2.1", "3.0", "3.1"].includes(version)) return;
    params.cram_version = version;
  }
  if (threads !== undefined) {
    if (!Number.isSafeInteger(threads) || threads < 1) return;
    params.threads = threads;
  }
  if (target.id === "subset") {
    if (percent === undefined || !validPercent(percent)) return;
    params.fraction = percent / 100;
  }
  return params;
}

export function runFolder(parent: string, nonce: string) {
  return childPath(parent, `convert-${nonce}`);
}

export function childPath(parent: string, name: string) {
  const windows = /^[a-z]:/i.test(parent);
  const end = windows ? /[\\/]$/ : /\/$/;
  return `${parent}${end.test(parent) ? "" : windows ? "\\" : "/"}${name}`;
}
