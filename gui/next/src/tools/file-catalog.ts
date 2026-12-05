import type { ToolLink } from "./catalog.ts";

export const fileTools = [
  { slug: "merge-fastq", label: "Merge FASTQ files", ops: ["fastq/merge"], group: "Files" },
  { slug: "split-fastq", label: "Split FASTQ file", ops: ["fastq/split"], group: "Files" },
  {
    slug: "compare-raw",
    label: "Compare DNA-test files",
    ops: ["microarray/compare"],
    group: "Quality",
    keywords: "raw genotype microarray differences",
  },
  {
    slug: "liftover-raw",
    label: "Change DNA-test reference build",
    ops: ["microarray/liftover"],
    group: "Files",
    keywords: "raw microarray liftover coordinates",
  },
  {
    slug: "merge-raw",
    label: "Merge DNA-test files",
    ops: ["microarray/merge"],
    group: "Files",
    keywords: "raw genotype microarray superkit",
  },
  {
    slug: "unindex-vcf",
    label: "Remove variant index",
    ops: ["vcf/unindex"],
    group: "Files",
    keywords: "vcf bcf unindex delete tbi csi",
  },
  { slug: "gvcf-to-vcf", label: "Convert gVCF to VCF", ops: ["vcf/gvcf-to-vcf"], group: "Files" },
  {
    slug: "variantqc",
    label: "DISCVRSeq VariantQC",
    ops: ["vcf/variantqc"],
    group: "Quality",
    keywords: "variant quality vcf html report",
  },
  { slug: "granite-qc", label: "Granite QC", ops: ["vcf/granite-qc"], group: "Quality" },
  {
    slug: "reference-n-counts",
    label: "Reference N counts",
    ops: ["ref/count-ns"],
    group: "Quality",
    keywords: "fasta unknown bases sequence gaps count",
  },
] as const satisfies readonly ToolLink[];

export type FileOperation = (typeof fileTools)[number]["ops"][number];
