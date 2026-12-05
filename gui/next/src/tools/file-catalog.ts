import { message } from "../locale.ts";
import type { ToolLink } from "./catalog.ts";

export const fileTools = [
  {
    slug: "merge-fastq",
    get label() {
      return message("next.data.file-catalog.merge-fastq-files");
    },
    ops: ["fastq/merge"],
    group: "Files",
  },
  {
    slug: "split-fastq",
    get label() {
      return message("next.data.file-catalog.split-fastq-file");
    },
    ops: ["fastq/split"],
    group: "Files",
  },
  {
    slug: "compare-raw",
    get label() {
      return message("next.data.file-catalog.compare-dna-test-files");
    },
    ops: ["microarray/compare"],
    group: "Quality",
    keywords: "raw genotype microarray differences",
  },
  {
    slug: "liftover-raw",
    get label() {
      return message("next.data.file-catalog.change-dna-test-reference-build");
    },
    ops: ["microarray/liftover"],
    group: "Files",
    keywords: "raw microarray liftover coordinates",
  },
  {
    slug: "merge-raw",
    get label() {
      return message("next.data.file-catalog.merge-dna-test-files");
    },
    ops: ["microarray/merge"],
    group: "Files",
    keywords: "raw genotype microarray superkit",
  },
  {
    slug: "unindex-vcf",
    get label() {
      return message("next.data.file-catalog.remove-variant-index");
    },
    ops: ["vcf/unindex"],
    group: "Files",
    keywords: "vcf bcf unindex delete tbi csi",
  },
  {
    slug: "gvcf-to-vcf",
    get label() {
      return message("next.data.file-catalog.convert-gvcf-to-vcf");
    },
    ops: ["vcf/gvcf-to-vcf"],
    group: "Files",
  },
  {
    slug: "variantqc",
    get label() {
      return message("next.data.file-catalog.discvrseq-variantqc");
    },
    ops: ["vcf/variantqc"],
    group: "Quality",
    keywords: "variant quality vcf html report",
  },
  {
    slug: "granite-qc",
    get label() {
      return message("next.data.file-catalog.granite-qc");
    },
    ops: ["vcf/granite-qc"],
    group: "Quality",
  },
  {
    slug: "reference-n-counts",
    get label() {
      return message("next.data.file-catalog.reference-n-counts");
    },
    ops: ["ref/count-ns"],
    group: "Quality",
    keywords: "fasta unknown bases sequence gaps count",
  },
] as const satisfies readonly ToolLink[];

export type FileOperation = (typeof fileTools)[number]["ops"][number];
