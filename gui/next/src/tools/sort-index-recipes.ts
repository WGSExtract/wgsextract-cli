import { recipe, region } from "./recipe-shared.ts";

export const sortIndexRecipes = {
  "bam/sort": recipe(
    "next.data.run.bam-sort.action",
    "next.data.run.bam-sort.output",
    "next.data.run.bam-sort.lesson",
    region,
    "gene"
  ),
  "bam/index": recipe(
    "next.data.run.bam-index.action",
    "next.data.run.bam-index.output",
    "next.data.run.bam-index.lesson"
  ),
  "bam/unsort": recipe(
    "next.data.run.bam-unsort.action",
    "next.data.run.bam-unsort.output",
    "next.data.run.bam-unsort.lesson"
  ),
  "bam/unindex": recipe(
    "next.data.run.bam-unindex.action",
    "next.data.run.bam-unindex.output",
    "next.data.run.bam-unindex.lesson"
  ),
  "vcf/sort": recipe(
    "next.data.run.vcf-sort.action",
    "next.data.run.vcf-sort.output",
    "next.data.run.vcf-sort.lesson",
    "output"
  ),
  "vcf/index": recipe(
    "next.data.run.vcf-index.action",
    "next.data.run.vcf-index.output",
    "next.data.run.vcf-index.lesson"
  ),
  "vcf/bgzf": recipe(
    "next.data.run.vcf-bgzf.action",
    "next.data.run.vcf-bgzf.output",
    "next.data.run.vcf-bgzf.lesson",
    "output"
  ),
  "ref/index": recipe(
    "next.data.run.ref-index.action",
    "next.data.run.ref-index.output",
    "next.data.run.ref-index.lesson",
    "ref"
  ),
} as const;
