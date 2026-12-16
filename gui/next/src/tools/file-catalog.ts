import { message } from "../locale.ts";
import type { ToolLink } from "./catalog.ts";

export const fileTools = [
  {
    slug: "merge-fastq",
    get label() {
      return message("next.data.file-catalog.merge-fastq-files");
    },
    ops: ["reads/merge"],
  },
  {
    slug: "split-fastq",
    get label() {
      return message("next.data.file-catalog.split-fastq-file");
    },
    ops: ["reads/split"],
  },
  {
    slug: "compare-raw",
    get label() {
      return message("next.data.file-catalog.compare-dna-test-files");
    },
    ops: ["microarray/compare"],
    keywords: "raw genotype microarray differences",
  },
  {
    slug: "liftover-raw",
    get label() {
      return message("next.data.file-catalog.change-dna-test-reference-build");
    },
    ops: ["microarray/liftover"],
    keywords: "raw microarray liftover coordinates",
  },
  {
    slug: "merge-raw",
    get label() {
      return message("next.data.file-catalog.merge-dna-test-files");
    },
    ops: ["microarray/merge"],
    keywords: "raw genotype microarray superkit",
  },
  {
    slug: "unindex-vcf",
    get label() {
      return message("next.data.file-catalog.remove-variant-index");
    },
    ops: ["vcf/unindex"],
    keywords: "vcf bcf unindex delete tbi csi",
  },
  {
    slug: "gvcf-to-vcf",
    get label() {
      return message("next.data.file-catalog.convert-gvcf-to-vcf");
    },
    ops: ["vcf/gvcf-to-vcf"],
  },
  {
    slug: "reference-n-counts",
    get label() {
      return message("next.data.file-catalog.reference-n-counts");
    },
    ops: ["ref/count-ns"],
    keywords: "fasta unknown bases sequence gaps count",
  },
] as const satisfies readonly ToolLink[];

export type FileOperation = Exclude<(typeof fileTools)[number]["ops"][number], "reads/merge">;
