/* VCF transformations and specialist annotations. All use local data. */
(function () {
  "use strict";
  var WGSM = window.WGSM;
  var T = WGSM.v2tools;
  var f = T.f;
  var HEALTH = { href: "learn-health.html#annotation", label: "Annotation is context, not a diagnosis" };
  var FILES = { href: "learn-files.html#vcf", label: "What a VCF contains" };

  T.define({
    slug: "filter-vcf", label: "Filter variants", ops: ["vcf/filter"], group: "Annotate", lesson: FILES,
    desc: "Writes a smaller VCF containing only variants in a chosen region or gene, or matching a bcftools expression.",
    learn: "Narrows a whole-genome VCF down to a gene, region or quality rule while leaving the original file untouched so you can change your criteria later.\n\nExpressions such as QUAL>=30 test sequencing and call quality; whether a variant matters medically depends on annotation. Looking up a gene name needs the installed gene map.",
    accepts: ["vcf"], file: "helen", button: "Filter a copy",
    fields: [f.region(), f.param("gene", "Gene", "Used when no region is set, for example BRCA1"),
      f.param("expr", "Include expression", "bcftools syntax; keep variants satisfying this", { placeholder: "QUAL>=30", width: 360 }),
      f.param("exclude_near_gaps", "Exclude near reference gaps", "Remove calls close to stretches of N in the reference")],
    run: function (c) {
      return { timeText: "minutes", blocked: !c.v.region && !c.v.gene && !c.v.expr && !c.v.exclude_near_gaps ? "Choose a region, gene or filter." : null,
        makes: "Makes filtered.vcf.gz; the input VCF stays." };
    },
  });

  T.define({
    slug: "annotate-vcf", label: "Copy annotation columns", ops: ["vcf/annotate"], group: "Annotate", lesson: HEALTH,
    keywords: "bcftools annotate custom annotation",
    desc: "Copy names or INFO columns from a local annotation VCF or tabular file into your VCF.",
    learn: "Use it when you have a local specialist dataset outside the built-in annotation tools. The source must share the same reference coordinates and be indexed as bcftools expects; nothing is sent to a remote service.\n\nTabular sources need a column mapping in bcftools syntax. Copied values come straight from that external file at matching coordinates and leave your sample’s genotype calls unchanged.",
    accepts: ["vcf"], file: "helen", button: "Copy annotations",
    fields: [f.param("ann_vcf", "Annotation source", "A local indexed VCF or tab file", { width: 420 }),
      f.param("cols", "Columns", "Empty: infer from a VCF header; tab files need a column mapping", { placeholder: "CHROM,POS,REF,ALT,INFO/SCORE", width: 420 })],
    run: function (c) {
      return { timeText: "minutes", blocked: c.v.ann_vcf ? null : "Choose the annotation source.",
        makes: "Makes annotated.vcf.gz with the copied columns." };
    },
  });

  T.define({
    slug: "annotation-chain", label: "Annotation chain", ops: ["vcf/chain-annotate"], group: "Annotate", lesson: HEALTH,
    desc: "Runs a sequence of annotations on one VCF, carrying each step’s added columns into the next.",
    learn: "Builds one combined VCF without passing each tool’s output to the next by hand. By default the chain runs ClinVar, REVEL, phyloP, gnomAD and VEP. Narrow it to one or more regions, or supply a BED panel. Some steps read the full relevant contigs so that variants at the interval edges aren’t missed; the final VCF is trimmed to the requested intervals.\n\nA missing tool or dataset skips its step with a warning; if every step is skipped, or a step starts and fails, the chain stops. Rerun with the same output folder to reuse completed steps, even with a different thread count. Reference data stays local, with no silent downloads.",
    accepts: ["vcf"], file: "helen", button: "Run chain",
    fields: [f.param("annotations", "Steps, in order", "Comma-separated annotation names", { width: 420 }),
      f.region("Empty: whole VCF, unless a BED panel is supplied"),
      f.param("bed", "BED panel", "Local 0-based BED or BED.gz file; use this or Region, not both", { width: 420 }),
      f.param("continue_on_error", "Keep successful annotations", "Best effort: report unavailable or failed tracks in the result and keep intermediates for retry"),
      f.param("to_table", "Also export a variant table", "Writes a TSV or Parquet table and a SQLite database"),
      f.select("table_format", "Table format", "Parquet requires pyarrow", [["", "TSV (default)"], ["parquet", "Parquet"]], "",
        { when: function (c) { return c.v.to_table; } })],
    more: [
      f.param("sample", "VCF sample for the table", "Exact sample column; required for a multi-sample VCF when exporting a table", { when: function (c) { return c.v.to_table; } }),
      f.param("threads", "CPU threads", "Empty: use config.toml’s CPU threads setting or pick a count automatically", { width: 90 }),
      f.param("keep_intermediates", "Keep intermediate VCFs after success", "A failed chain keeps completed steps so it can resume"),
      f.param("restart", "Start over", "Ignore all completed steps"),
      f.param("force_steps", "Redo selected steps", "Comma-separated names, such as clinvar. Dependent steps run again too.", { width: 300 }),
    ],
    requests: function (c, base) {
      var request = base("vcf/chain-annotate");
      if (!c.v.to_table) delete request.params.table_format;
      return [request];
    },
    run: function (c) {
      return { timeText: c.v.region || c.v.bed ? "depends on the targeted contigs and steps" : "minutes to hours",
        blocked: c.v.region && c.v.bed ? "Use either Region or a BED panel, not both." :
          c.v.annotations.trim() ? null : "Choose at least one annotation step.",
        makes: "Makes chain_annotated.vcf.gz" + (c.v.to_table ? ", a " + (c.v.table_format || "tsv").toUpperCase() + " table and a SQLite database" : "") +
          (c.v.continue_on_error ? "; publishes successful tracks and reports failures and omissions." : "; inspect warnings for skipped steps.") };
    },
  });

  T.define({
    slug: "research-acmg", label: "Research ACMG classes", ops: ["vcf/acmg"], group: "Annotate", lesson: HEALTH,
    keywords: "acmg amp fastvep classification research",
    desc: "Classifies variants in a vep-rs-annotated VCF using fastVEP’s automated ACMG/AMP research rules.",
    learn: "Built strictly for research into automated variant interpretation. Input has to be a GRCh38 VCF from vep-rs along with the matching fastVEP annotation databases and GFF3; plain VCFs and Ensembl VEP outputs lack the fields it expects.\n\nAutomated rules miss evidence that a clinical ACMG review weighs, so do not use these labels to guide medical care or reproductive decisions. Any finding of concern must be assessed by a clinical laboratory and genetics professional.",
    accepts: ["vcf"], file: "helen", button: "Classify for research",
    fields: [f.param("research_acmg", "I understand this is research only", "Explicit opt-in: not a diagnosis or clinical interpretation"),
      f.param("site_data", "gnomAD and SpliceAI data", "Library is offline. Per-run sends input-derived variant positions to Google Cloud Storage and Ensembl, and caches site data in sites/.", {
        labels: { auto: "Offline (library)", library: "Installed library · offline", "per-run": "Per-run remote lookups · opt-in" },
      }),
      f.toggle("site_consent", "Allow these variant-position lookups", "I agree to send this sample’s variant positions to Google Cloud Storage and Ensembl for gnomAD and SpliceAI. Other databases must already be installed.", false, {
        ui: true, when: function (c) { return c.v.site_data === "per-run"; },
      })],
    more: [f.show("Platform support", "Requires the installed fastvep tool set; WGS Extract validates it without installing dependencies.",
      function (c) { return c.M.os === "windows" ? "Available on Windows x86-64" : "Available on Linux and macOS"; }),
      f.param("sa_dir", "fastVEP data folder", "Empty: configured ACMG databases"),
      f.param("gff3", "Ensembl GRCh38 GFF3", "Empty: the GFF3 recorded with the installed data"), f.threads()],
    run: function (c) {
      return { timeText: "minutes", memGB: 8,
        blocked: !c.v.research_acmg ? "Acknowledge the research-only limits first." : c.M.os === "windows" && c.M.arch !== "x86-64" ? "Windows fastVEP requires x86-64." :
          c.v.site_data === "per-run" && !c.v.site_consent ? "Confirm the variant-position disclosure before remote lookups." :
          c.file.build !== "GRCh38" ? "Needs a GRCh38 vep-rs VCF." :
          !c.flag("data-acmg") && !c.v.sa_dir ? "ACMG databases are not installed. Run wgsextract ref acmg-data explicitly, then reopen. Nothing downloads automatically." : null,
        notes: [{ tone: "warn", icon: "triangle-alert", title: "Requires a vep-rs-annotated VCF",
          text: "The demo VCF is a placeholder without verified vep-rs annotations. Confirm your input’s provenance and the installed fastVEP data before using real results." }],
        makes: "Makes acmg_annotated.vcf.gz and acmg_summary.json; research only." };
    },
  });

  T.define({
    slug: "pharmgkb", label: "Drug-response annotations", ops: ["vcf/pharmgkb"], group: "Annotate", lesson: { href: "learn-health.html#medicines", label: "Genes & medicines" },
    keywords: "pharmgkb medicine pharmacogenomics",
    desc: "Tags GRCh38 variants with published drug-response associations from PharmGKB.",
    learn: "Checks which variants in your VCF appear in PharmGKB’s drug-response records. Unlike PharmCAT, which combines sites across a gene into star alleles, this step annotates individual variant positions.\n\nA reported association isn’t a prescribing instruction: never start, stop or change a medicine on this basis, and discuss any questions with your pharmacist or doctor.",
    accepts: ["vcf"], file: "helen", button: "Annotate",
    fields: [f.param("pharmgkb_file", "PharmGKB data", "Empty: the installed reference data")],
    run: function (c) {
      return { timeText: "minutes", blocked: c.file.build !== "GRCh38" ? "PharmGKB annotation needs GRCh38." : null,
        makes: "Makes pharmgkb_annotated.vcf.gz. Not prescribing advice." };
    },
  });

  T.define({
    slug: "sv-frequency", label: "Structural-variant frequencies", ops: ["vcf/sv-freq"], group: "Annotate", lesson: { href: "learn-health.html#scores", label: "Population frequencies & their limits" },
    keywords: "gnomad sv long read overlap rare common",
    desc: "Compare structural variants with gnomAD-SV and gnomAD-LR to estimate how common similar changes are.",
    learn: "After calling structural variants, compare them against gnomAD-SV and gnomAD-LR. Because large changes rarely share exact coordinates across people, matching relies on overlap, size similarity and breakpoint distance, and changing those thresholds changes the matches.\n\nGive it a structural-variant VCF, as small-variant files have nothing to match here. An uncommon call can still be benign, and a missing match doesn’t prove a change is new.",
    accepts: ["vcf"], file: "helen", button: "Annotate SV frequencies",
    fields: [f.param("rare_af", "Rare below", "Population frequency, not a percentage"),
      f.param("common_af", "Common from", "Between these thresholds: intermediate")],
    more: [f.param("min_overlap", "Minimum reciprocal overlap", "Fraction shared by both intervals"),
      f.param("min_size_similarity", "Minimum size similarity", "Smaller / larger interval length"),
      f.param("max_distance", "Breakpoint distance", "Maximum distance in bases"),
      f.param("gnomad_sv_file", "gnomAD-SV data", "Empty: installed data"),
      f.param("gnomad_lr_file", "gnomAD-LR data", "Optional local long-read SV catalog"), f.threads()],
    run: function (c) {
      return { timeText: "minutes", blocked: c.v.rare_af >= c.v.common_af ? "Rare must be below common." : null,
        makes: "Makes sv_freq_annotated.vcf.gz and sv_freq.tsv. Use an SV VCF." };
    },
  });

  T.define({
    slug: "consensus", label: "Consensus sequence", ops: ["vcf/to-fasta"], group: "Extract", lesson: FILES,
    keywords: "fasta consensus haplotype iupac",
    desc: "Apply a VCF’s variants to the matching reference to write a consensus FASTA sequence.",
    learn: "Writes a FASTA sequence of A, C, G and T letters for programs that take sequence input instead of a VCF. IUPAC codes represent heterozygous bases; haplotypes 1 and 2 correspond to parental copies only where the calls are phased.\n\nSites absent from the VCF are uncertain: Auto writes N at uncalled gVCF blocks, while filling reference bases into a variant-only VCF. Choose N when assuming the reference is unsafe, since the FASTA is assembled by patching your VCF’s calls onto the reference.",
    accepts: ["vcf"], file: "helen", button: "Build consensus",
    fields: [f.param("haplotype", "Alleles to write", "", { labels: { iupac: "IUPAC ambiguity codes", alt: "Alternate allele", "1": "Haplotype 1", "2": "Haplotype 2" } }),
      f.param("uncalled", "Uncalled positions", "", { labels: { auto: "Auto · depends on VCF type", n: "N · unknown", ref: "Reference base" } }),
      f.region()],
    more: [f.param("sample", "VCF sample", "Empty: use the single sample"),
      f.param("mask", "Mask BED", "Write N in these regions"), f.param("include_filtered", "Include failed calls", "Normally FILTER failures are excluded"),
      f.param("chain", "Also a liftover chain", "Map reference coordinates to the consensus"), f.threads()],
    extra: function () { return '<p class="v2-small">Need reversible diploid encoding? <a class="v2-link" href="tool-diploid-consensus.html">Diploid consensus FASTA (.dfna)</a>.</p>'; },
    run: function () { return { timeText: "minutes", memGB: 2, makes: "Makes a compressed consensus FASTA, and a chain if requested." }; },
  });

  T.define({
    slug: "diploid-consensus", label: "Diploid consensus FASTA (.dfna)", ops: ["raw/to-fasta", "raw/from-fasta"], group: "Extract", lesson: FILES, noInput: true,
    desc: "Convert between a VCF or gVCF and a coordinate-preserving diploid consensus. A .dfna preserves differences between heterozygous, deleted and unread positions.",
    accepts: ["vcf"], file: "helen",
    fields: [
      f.select("direction", "Convert", "", [["raw/to-fasta", "VCF/gVCF → .dfna"], ["raw/from-fasta", ".dfna → gVCF"]], "raw/to-fasta", { ui: true }),
      f.param("input", "Input file", "Path on this computer; use .dfna or .dfna.gz when reconstructing a gVCF", { width: 420 }),
      f.param("ref", "Matching reference FASTA", "Use the reference the variants were called against", { width: 420 }),
      f.param("sample", "Sample name", "Select an exact VCF sample column, or name the output gVCF sample")
    ],
    requests: function (c, base) { return [base(c.v.direction)]; },
    run: function (c) {
      return { timeText: "depends on input size", blocked: c.v.input ? null : "Enter an input file path.",
        makes: c.v.direction === "raw/from-fasta" ? "Reconstructs a standard gVCF." : "Writes .dfna.gz by default. The original VCF stays." };
    },
  });

  T.define({
    slug: "merge-vcf", label: "Merge variant calls", ops: ["vcf/merge"], group: "Files", lesson: FILES,
    desc: "Combine VCFs from the same sample, such as the outputs of several callers. All inputs must use the same reference build.",
    accepts: ["vcf"], file: "helen", button: "Merge VCFs",
    fields: [f.param("extra_vcf", "Additional VCF paths", "Comma-separated paths to other calls for this sample", { width: 420 }),
      f.param("sample", "VCF sample", "Exact column name for multi-sample inputs")],
    run: function (c) {
      return { timeText: "depends on input sizes", blocked: c.v.extra_vcf ? null : "Add at least one other VCF.",
        makes: "Writes one indexed .vcf.gz. Different reference builds are rejected." };
    },
  });

  T.define({
    slug: "callability", label: "VCF gene callability", ops: ["vcf/callability"], group: "Quality", lesson: HEALTH,
    desc: "Check what a VCF actually assessed in a gene or panel. Absent variant-only sites are unknown, not reference calls.",
    accepts: ["vcf"], file: "helen", button: "Check callability",
    fields: [f.param("genes", "Gene symbols", "Comma-separated, for example BRCA1,BRCA2"),
      f.param("gene_file", "Gene-list file", "A local file with one gene per line"),
      f.param("panel", "Panel", "Local research panel"),
      f.param("sample", "VCF sample", "Exact column name for a multi-sample VCF")],
    more: [f.param("download", "Allow MANE Select download", "If needed, fetch the public GRCh38 exon model from WGS Extract’s GitHub Releases. No sample data is sent.")],
    run: function () {
      return { timeText: "depends on the selected genes", makes: "Reports exon callability from local VCF evidence. GRCh38 genes outside bundled ACMG lists need MANE Select." };
    },
  });
})();
