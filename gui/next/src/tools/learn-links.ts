import { learnHref } from "../routes/learn/routes.ts";

const sections: ReadonlyArray<readonly [string, string | undefined, readonly string[]]> = [
  ["reference", "liftover", ["realign"]],
  ["reference", "builds", ["pet-align"]],
  ["files", "alignment", ["align"]],
  ["files", "bam", ["region", "convert-format", "sort-index", "merge-reads", "repair-ftdna", "batch-file"]],
  ["files", "calling", ["deepvariant", "gatk"]],
  ["files", "kits", ["microarray", "chip-info"]],
  ["files", "vcf", ["filter-vcf", "consensus", "diploid-consensus", "merge-vcf"]],
  ["sequencing", "depth", ["coverage", "coverage-sample", "read-subset"]],
  ["sequencing", "quality", ["unmapped", "sample-facts", "file-info", "multiqc", "read-quality", "contamination"]],
  ["sequencing", "platforms", ["basecall", "clair3", "methylation", "panel-bed", "panel-audit"]],
  ["variants", undefined, ["call-variants"]],
  ["variants", "confidence", ["freebayes", "trio", "vcf-quality"]],
  ["variants", "genotype", ["variant-table"]],
  ["variants", "types", ["structural-variants", "cnv"]],
  ["variants", "phasing", ["phase", "impute"]],
  [
    "health",
    "annotation",
    ["vep", "comprehensive", "annotate-vcf", "annotation-chain", "research-acmg", "callability"],
  ],
  ["health", "clinvar", ["clinvar"]],
  ["health", "scores", ["scores", "sv-frequency"]],
  ["health", "medicines", ["pharmacogenomics", "pharmgkb", "typing"]],
  ["health", "polygenic", ["pgs"]],
  ["health", undefined, ["report"]],
  [
    "ancestry",
    "lineage",
    ["mtdna", "y-chromosome", "yfull", "chromosome-set", "y-haplogroup", "mt-haplogroup", "y-str"],
  ],
  ["ancestry", "autosomal", ["ancestry-proportions"]],
  ["ancestry", "relatives", ["relatedness"]],
  ["privacy", "sharing", ["sign-verify"]],
];

const links = new Map(
  sections.flatMap(([page, anchor, tools]) => tools.map((tool) => [tool, learnHref(page, anchor)]))
);

export function toolLearnHref(slug: string, fallback?: string) {
  return links.get(slug) ?? (fallback ? learnHref(fallback) : undefined);
}
