import { message } from "../locale.ts";
import { fieldType, type Draft, type InputSchema } from "./schema.ts";

const scoreFields = [
  ["trait", "next.recipe.scoreMode.trait"],
  ["pgs_id", "next.recipe.scoreMode.pgs_id"],
  ["pgs_ids", "next.recipe.scoreMode.pgs_ids"],
  ["scoring_file", "next.recipe.scoreMode.scoring_file"],
] as const;

export function recipeMode(op: string, schema: InputSchema) {
  if (op !== "health/pgs") return;
  const fields = scoreFields.filter(([name]) => {
    const field = schema.properties[name];
    return (
      field &&
      (name === "pgs_ids"
        ? fieldType(field.items ?? field) === "string" && fieldType(field) === "array"
        : fieldType(field) === "string")
    );
  });
  if (fields.length < 2) return;
  return {
    label: message("next.recipe.scoreSource"),
    options: fields.map(([value, key]) => ({ value, label: message(key) })),
  };
}

export function activeMode(options: readonly { value: string }[], drafts: Record<string, Draft>) {
  return options.find(({ value }) => Boolean(drafts[value]))?.value ?? options[0]?.value;
}

export function recipeDefaults(op: string, schema: InputSchema, slug: string): Record<string, Draft> {
  if (
    op === "reads/extract" &&
    slug === "yfull" &&
    schema.properties.t2t &&
    fieldType(schema.properties.t2t) === "boolean"
  ) {
    return { t2t: true };
  }
  return {};
}

export function inactiveFields(op: string, drafts: Record<string, Draft>, slug?: string) {
  if (op === "reads/convert") {
    const to = typeof drafts.to === "string" && drafts.to ? drafts.to : "cram";
    const ubamFromFastq = to === "ubam" && typeof drafts.r1 === "string" && Boolean(drafts.r1.trim());
    return [
      ...(to === "cram" ? [] : ["cram_version", "mimalloc"]),
      ...(to === "fastq" || to === "ubam" ? [] : ["memory", "r1", "r2"]),
      ...(to === "fastq" ? [] : ["se"]),
      ...(to === "ubam" ? ["region", "gene"] : ["sample", "library", "platform"]),
      ...(ubamFromFastq ? ["ref"] : []),
    ];
  }
  if (op === "ref/check") {
    const countNs = slug === "reference-n-counts" || drafts.count_ns === true;
    return countNs ? [] : ["outdir"];
  }
  // These tools only handle dense suffix-array files; genomes have their own page.
  if (op === "ref/list" || op === "ref/remove") {
    return ["genome", "expected", "remote_sizes", "catalog_only"];
  }
  if (op === "ref/index") {
    if (drafts.dense_sa === true) {
      return ["aligner", "preset", "download"];
    }
    return ["interval", "threads", ...(drafts.aligner === "minimap2" ? [] : ["preset"])];
  }
  if (op === "inspect") {
    const raw = typeof drafts.input === "string" ? drafts.input.trim().toLowerCase() : "";
    if (/\.(?:fastq|fq)(?:\.(?:gz|bgz))?$/.test(raw)) {
      return ["detailed", "table_format", "cache", "verify_md5", "html", "ref", "outdir"];
    }
    if (/\.(?:vcf(?:\.(?:gz|bgz))?|gvcf(?:\.gz)?|bcf)$/.test(raw)) {
      return ["detailed", "table_format", "cache", "verify_md5", "html", "outdir"];
    }
    if (/\.cfa(?:\.(?:gz|bgz))?$/.test(raw)) {
      return ["table_format", "cache"];
    }
    if (/\.(?:bam|cram|sam)$/.test(raw)) {
      return ["verify_md5", "html"];
    }
    return [];
  }
  if (op === "reads/merge") {
    const fastqMode =
      slug === "merge-fastq" ||
      (!slug && (drafts.merge_lanes === true || drafts.merge_runs === true || drafts.interleave === true));
    return fastqMode
      ? ["inputs", "output", "cram", "attach_rg", "sample", "ref"]
      : ["input", "merge_lanes", "merge_runs", "interleave"];
  }
  if (op === "reads/align") {
    if (slug === "pet-align" || drafts.species === "dog" || drafts.species === "cat") {
      return [
        "preset",
        "platform",
        "aligner",
        "fast",
        "native_aligners",
        "prefer_native_gpu",
        "dense_suffix_array",
        "gpu",
        "no_gpu_memory_check",
        "sample",
        "long_read",
        "output_profile",
        "input",
        "input_ref",
      ];
    }
    return slug === "align" ? ["species"] : [];
  }
  if (op === "reads/extract") {
    return [
      ...(drafts.region === "unmapped" ? [] : ["fastq"]),
      ...(drafts.region === "y" && drafts.y_scope !== "associated" ? [] : ["poz"]),
      ...(drafts.region === "ymt" && drafts.y_scope !== "associated" ? [] : ["t2t"]),
      ...((drafts.region === "y" && drafts.poz !== true) || (drafts.region === "ymt" && drafts.t2t !== true)
        ? []
        : ["y_scope"]),
    ];
  }
  if (op === "call/small") {
    const caller = drafts.caller || "bcftools";
    return [
      ...(caller === "bcftools" ? [] : ["variants", "parallel", "baq", "mimalloc", "ploidy", "ploidy_file"]),
      ...(caller === "gatk" ? [] : ["scatter", "pair_hmm_cuda", "pair_hmm_neon"]),
      ...(caller === "deepvariant"
        ? []
        : [
            "wes",
            "ont",
            "pacbio",
            "model_type",
            "checkpoint",
            "batch_size",
            "direct_cram31",
            "restart",
            "force_steps",
            "dry_run",
          ]),
      ...(caller === "clair3" ? [] : ["model"]),
      ...(caller === "deepvariant" || caller === "clair3" ? [] : ["no_preflight"]),
      ...(caller === "gatk" || caller === "deepvariant" ? [] : ["no_gpu_memory_check"]),
      ...(caller === "gatk" || caller === "deepvariant" || caller === "clair3" ? [] : ["gpu"]),
      ...(caller === "freebayes" ? ["reference_evidence"] : []),
    ];
  }
  if (op === "qc/coverage") {
    return drafts.quick === true ? ["bins", "with_bins", "by", "wes", "min_depth", "status"] : [];
  }
  if (op === "qc/vcf") {
    return [
      ...(drafts.engine === "variantqc" ? [] : ["extra_vcf", "ref", "memory"]),
      ...(drafts.engine === "granite" ? [] : ["samples", "trio_errors"]),
      ...(drafts.engine === "granite" || drafts.engine === "variantqc" ? [] : ["pedigree"]),
    ];
  }
  if (op === "qc/multiqc") {
    return drafts.metrics_only === true ? ["force"] : [];
  }
  if (op === "vcf/compare") {
    const mode = typeof drafts.mode === "string" && drafts.mode ? drafts.mode : "concordance";
    return mode === "concordance" ? ["include", "exclude"] : ["emit_partition_vcfs", "emit_variants"];
  }
  if (op === "methylation/regions") {
    return [
      ...(drafts.preset === "promoters" ? [] : ["upstream", "downstream"]),
      ...(drafts.partition_hp === true ? [] : ["phase_blocks"]),
    ];
  }
  if (op !== "reads/region") return [];
  const target = drafts.target;
  const formats = typeof drafts.formats === "string" ? drafts.formats.split(",") : [];
  return [
    ...(target === "y" || target === "ymt" ? [] : ["y_scope"]),
    ...(target === "y" && formats.includes("bam") && drafts.y_scope !== "associated" ? [] : ["poz"]),
    ...(target === "y" && formats.includes("vcf") && drafts.y_scope !== "associated" ? [] : ["ybrowse"]),
  ];
}

export function scoreTracks(value: Draft | undefined) {
  return typeof value === "string" ? value.split(",").filter(Boolean) : [];
}

export function readinessConfig(
  op: string,
  slug: string,
  sourceBuild: string | null | undefined,
  drafts: Record<string, Draft>
) {
  if (op === "annotate/chain" && slug === "scores") {
    return { build: sourceBuild, scores: scoreTracks(drafts.annotations) };
  }
  if (op === "annotate/vep") {
    return {
      build: (typeof drafts.vep_assembly === "string" && drafts.vep_assembly) || sourceBuild,
      engine: typeof drafts.engine === "string" ? drafts.engine : undefined,
      cache: typeof drafts.vep_cache === "string" ? drafts.vep_cache : undefined,
    };
  }
  if (op === "reads/extract" && slug === "yfull" && drafts.t2t === true) {
    return { genome: "T2Tv20", sourceBuild };
  }
}
