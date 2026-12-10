import { isRecord } from "../json.ts";
import { isCoverageOp } from "../coverage/model.ts";
import { recipeReceiptHref } from "./catalog.ts";
import { compactRecipes } from "./compatibility.ts";

type MetricType = "count" | "number" | "text" | "fraction";
type Fact = { key: string; type: MetricType; value: string | number };
type Reader = {
  artifact?: "variants" | "report";
  coverage?: true;
  relatedness?: true;
  inspection?: true;
  scores?: true;
  metrics?: readonly (readonly [string, MetricType])[];
};

const alignment: Reader = {
  metrics: [
    ["aligner", "text"],
    ["records", "count"],
    ["mapped_records", "count"],
    ["unmapped_records", "count"],
  ],
};
const variants: Reader = { metrics: [["variants", "count"]] };
const recipes: Readonly<Record<string, Reader>> = {
  "reads/align": alignment,
  "reads/realign": alignment,
  "vcf/call": {
    metrics: [
      ["types", "text"],
      ["variants", "count"],
    ],
  },
  "vcf/deepvariant": variants,
  "vcf/gatk": variants,
  "vcf/clair3": variants,
  "vep/run": {
    metrics: [
      ["engine", "text"],
      ["inputs", "count"],
      ["succeeded", "count"],
      ["skipped", "count"],
      ["failed", "count"],
    ],
  },
  "vcf/table": {
    artifact: "variants",
    metrics: [
      ["rows", "count"],
      ["sample", "text"],
      ["reference_build", "text"],
    ],
  },
  report: { artifact: "report", metrics: [["findings", "count"]] },
  "vcf/trio": {
    metrics: [
      ["denovo_variants", "count"],
      ["recessive_variants", "count"],
      ["comphet_variants", "count"],
    ],
  },
  "health/pgs": { scores: true },
  "vcf/chain-annotate": {
    metrics: [
      ["annotations_applied", "text"],
      ["annotations_skipped", "count"],
      ["annotations_failed", "count"],
      ["variants", "count"],
    ],
  },
  "vcf/gnomad": variants,
  "vcf/revel": variants,
  "vcf/alphamissense": variants,
  "vcf/cadd": variants,
  "vcf/spliceai": variants,
  "vcf/gerp": variants,
  "vcf/phylop": variants,
  microarray: { metrics: [["vcf_sample", "text"]] },
  info: { inspection: true },
  "bam/identify": { inspection: true },
  "fastq/info": { inspection: true },
  "vcf/info": { inspection: true },
  "raw/info": { inspection: true },
  "info/chip": { inspection: true },
  "qc/fastqc": {
    metrics: [
      ["total_sequences", "count"],
      ["modules_pass", "count"],
      ["modules_warn", "count"],
      ["modules_fail", "count"],
    ],
  },
  "qc/fastp": {
    metrics: [
      ["reads_before_filtering", "count"],
      ["reads_after_filtering", "count"],
      ["q30_rate_after_filtering", "fraction"],
    ],
  },
  "qc/contamination": {
    metrics: [
      ["freemix", "fraction"],
      ["freemix_sites", "count"],
      ["freemix_confidence", "text"],
    ],
  },
  "ancestry/relate": {
    relatedness: true,
    metrics: [
      ["samples", "count"],
      ["pairs", "count"],
      ["flagged_pairs", "count"],
    ],
  },
  "qc/vcf": {
    metrics: [
      ["samples", "count"],
      ["records", "count"],
      ["snps", "count"],
      ["indels", "count"],
    ],
  },
  "qc/multiqc": { metrics: [["manifests", "count"]] },
  "qc/multiqc-metrics": {
    metrics: [
      ["manifests", "count"],
      ["samples", "count"],
    ],
  },
  "bam/to-cram": alignment,
  "bam/to-bam": alignment,
  "reads/sort": alignment,
  "reads/unsort": alignment,
  "reads/unindex": { metrics: [["removed_indexes", "count"]] },
  "extract/mito-vcf": variants,
  "extract/ydna-vcf": variants,
  "sign/create": { metrics: [["files", "count"]] },
  "sign/verify": {
    metrics: [
      ["files", "count"],
      ["missing_files", "count"],
      ["changed_files", "count"],
    ],
  },
  "sample/show": { inspection: true },
  "sample/set": { inspection: true },
  "sample/unset": { inspection: true },
  "lineage/mt": {
    metrics: [
      ["haplogroup", "text"],
      ["haplogroup_quality", "number"],
      ["mt_contamination", "text"],
    ],
  },
  "lineage/y": {
    metrics: [
      ["haplogroup", "text"],
      ["haplogroup_marker", "text"],
      ["qc_score", "fraction"],
    ],
  },
  "lineage/y-str": {
    metrics: [
      ["panel", "text"],
      ["markers", "count"],
      ["called", "count"],
    ],
  },
  "ancestry/admixture": {
    metrics: [
      ["ancestry_sites", "count"],
      ["ancestry_build", "text"],
      ["ancestry_confidence", "text"],
    ],
  },
};

export function resultReader(op: string): Reader | undefined {
  if (isCoverageOp(op)) return { coverage: true };
  return Object.hasOwn(recipes, op) ? recipes[op] : compactRecipes.has(op) ? {} : undefined;
}

export function readerHref(op: string, id: string, slug?: string) {
  return resultReader(op) && recipeReceiptHref(op, id, slug);
}

export function verifiedReceipt(job: { id: string; op: string }, id: string, op: string) {
  return job.id === id && job.op === op;
}

function typedFacts(fields: Reader["metrics"], data: unknown): Fact[] {
  if (!isRecord(data)) return [];
  return (fields ?? []).flatMap<Fact>(([key, type]) => {
    const value = data[key];
    if (type === "text") return typeof value === "string" && value.trim() ? [{ key, type, value }] : [];
    if (typeof value !== "number" || !Number.isFinite(value)) return [];
    if (type === "count" && (!Number.isSafeInteger(value) || value < 0)) return [];
    if (type === "fraction" && (value < 0 || value > 1)) return [];
    return [{ key, type, value }];
  });
}

export function resultFacts(op: string, metrics: unknown) {
  return typedFacts(resultReader(op)?.metrics, metrics);
}

export function scoreRows(details: unknown) {
  const fields = [
    ["pgs_id", "text"],
    ["score_sum", "number"],
    ["match_rate", "fraction"],
    ["variants_matched", "count"],
    ["variants_total", "count"],
    ["percentile", "number"],
  ] as const;
  if (!isRecord(details)) return [];
  const data: unknown[] = Array.isArray(details.scores) ? details.scores : [details];
  return data.flatMap((row) => {
    const facts = typedFacts(fields, row).filter(
      ({ key, value }) => key !== "percentile" || (typeof value === "number" && value >= 0 && value <= 100)
    );
    return facts.some(({ key }) => key !== "pgs_id") ? [facts] : [];
  });
}
