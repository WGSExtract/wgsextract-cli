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
  "call/all": {
    metrics: [
      ["types", "text"],
      ["variants", "count"],
    ],
  },
  "call/small": variants,
  "annotate/vep": {
    metrics: [
      ["engine", "text"],
      ["inputs", "count"],
      ["succeeded", "count"],
      ["skipped", "count"],
      ["failed", "count"],
    ],
  },
  "vcf/export": {
    artifact: "variants",
    metrics: [
      ["rows", "count"],
      ["sample", "text"],
      ["reference_build", "text"],
    ],
  },
  "report/make": { artifact: "report", metrics: [["findings", "count"]] },
  "vcf/trio": {
    metrics: [
      ["denovo_variants", "count"],
      ["recessive_variants", "count"],
      ["comphet_variants", "count"],
    ],
  },
  "health/pgs": { scores: true },
  "annotate/chain": {
    metrics: [
      ["annotations_applied", "text"],
      ["annotations_skipped", "count"],
      ["annotations_failed", "count"],
      ["variants", "count"],
    ],
  },
  "annotate/gnomad": variants,
  "annotate/revel": variants,
  "annotate/alphamissense": variants,
  "annotate/cadd": variants,
  "annotate/spliceai": variants,
  "annotate/gerp": variants,
  "annotate/phylop": variants,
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
  "call/mt": variants,
  "call/y": variants,
  "sign/create": { metrics: [["files", "count"]] },
  "sign/verify": {
    metrics: [
      ["files", "count"],
      ["missing_files", "count"],
      ["changed_files", "count"],
    ],
  },
  "library/facts": { inspection: true },
  "library/facts/set": { inspection: true },
  "library/facts/unset": { inspection: true },
  "library/facts/detect-sex": {
    inspection: true,
    metrics: [
      ["sex", "text"],
      ["sex_method", "text"],
      ["sex_confidence", "text"],
    ],
  },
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

export function readerHref(op: string, id: string, slug?: string, selector?: string) {
  return resultReader(op) && recipeReceiptHref(op, id, slug, selector);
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

const isScalarFact = (value: unknown): value is string | number | boolean | null | undefined =>
  value == null || ["string", "number", "boolean"].includes(typeof value);

export function inspectionFacts(
  metrics?: Record<string, unknown>,
  details?: Record<string, unknown>
): [string, string | number | boolean | null | undefined][] {
  const merged: Record<string, string | number | boolean | null | undefined> = {};
  for (const source of [metrics, details]) {
    if (!source) continue;
    for (const [key, value] of Object.entries(source)) {
      if (isScalarFact(value)) merged[key] = value;
    }
  }
  return Object.entries(merged);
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
