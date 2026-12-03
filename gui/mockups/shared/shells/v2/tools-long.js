/* Signal files, adaptive-sampling panels, and non-human read inputs. */
(function () {
  "use strict";
  var WGSM = window.WGSM;
  var T = WGSM.v2tools;
  var f = T.f;
  var LESSON = { href: "learn-sequencing.html#platforms", label: "Short & long reads" };

  T.define({
    slug: "basecall", label: "Basecall Nanopore signal", ops: ["basecall"], group: "Long reads", noInput: true,
    keywords: "ont dorado pod5 ubam methylation", lesson: LESSON,
    desc: "Dorado converts raw Nanopore POD5 signal into an unaligned BAM and can call base modifications in the same pass.",
    learn: "Starting from raw POD5 signal lets you basecall a new Nanopore run or re-basecall an older one with a newer or more accurate model; FASTQ and aligned BAM files cannot stand in for POD5 signal.\n\nRequires a local Dorado installation, where fast, high accuracy (hac) and super accuracy (sup) trade speed for accuracy. Output is an unaligned BAM that keeps MM/ML modification tags and feeds straight into Align. A local model folder stays offline, while named models and modification models may need a public download via the opt-in below.",
    accepts: ["reads"], file: "reginald", button: "Basecall",
    fields: [
      f.param("input", "POD5 file or folder", "Example path: replace with your signal on this computer", { def: "{{usersWorkspace}}/nanopore/run.pod5", send: true, width: 420 }),
      f.param("model", "Dorado model", "Local folder (replace this example), or fast, hac, sup, or a pinned model", {
        def: "{{usersWorkspace}}/models/dorado/model", send: true, width: 420,
      }),
      f.param("modified_bases", "Base modifications", "Optional codes, for example 5mCG_5hmCG"),
      f.param("device", "Compute device", "auto, cpu, metal, cuda:all or cuda:0"),
      f.toggle("model_download", "Allow public model download", "Dorado may fetch a model from ONT using its model / chemistry identifier. No reads, positions or genotypes are uploaded", false, { ui: true }),
    ],
    more: [
      f.param("read_ids", "Read-ID file", "Only these read IDs; cannot combine with panel re-basecalling"),
      f.param("regions_bed", "Panel BED", "Re-basecall reads overlapping these targets; needs alignment too"),
      f.param("alignment", "Earlier alignment", "BAM/CRAM of the same signal run; paired with Panel BED"),
      f.param("ref", "Reference FASTA", "Needed to decode a CRAM alignment"),
      f.param("outdir", "Output folder", "Empty: beside the POD5 input"),
    ],
    run: function (c) {
      var device = c.v.device;
      var localModel = /[\\/]/.test(c.v.model);
      var blocked = !c.v.input || !c.v.model ? "Choose POD5 signal and a model." :
        (!localModel || c.v.modified_bases) && !c.v.model_download ? "Use a local model, or allow the public model download." :
        c.v.read_ids && (c.v.regions_bed || c.v.alignment) ? "Choose read IDs or a panel, not both." :
          !!c.v.regions_bed !== !!c.v.alignment ? "Panel BED and earlier alignment go together." :
            device === "metal" && !c.M.metal ? "Metal needs Apple silicon." :
              /^cuda/.test(device) && !c.M.nvidia ? "CUDA needs an NVIDIA GPU." : null;
      return { timeText: "depends on signal size, model & device", memGB: c.v.model === "sup" ? 16 : 8, blocked: blocked,
        notes: [{ tone: "info", icon: "wrench", title: "Dorado & a local model are required",
          text: "The server validates Dorado before running; WGS Extract does not install it. A local model folder must already exist. CPU basecalling can take days or months on a whole run." }],
        makes: "Makes an unaligned BAM, with MM/ML tags when modifications are requested." };
    },
    requests: function (c, base) {
      return [base("basecall", { model: /[\\/]/.test(c.v.model) ? c.m.realPath(c.v.model) : c.v.model })];
    },
  });

  T.define({
    slug: "panel-bed", label: "Gene-panel BED", ops: ["panel/bed"], group: "Long reads", noInput: true,
    keywords: "adaptive sampling minknow targets padding", lesson: LESSON,
    desc: "Export merged targets for adaptive sampling, exact RefSeq spans, or a target and control pool for a CNV audit.",
    learn: "Builds a target BED offline from bundled gene annotations so a sequencer or downstream tool knows which regions to focus on, without reading your sample’s files or sending anything to the network.\n\nEach gene gets flanking padding on both sides before overlapping intervals are merged. Because adaptive sampling enriches poorly when a panel covers too much of the genome, inspect the reported target fraction before using it in MinKNOW.",
    accepts: ["reads"], file: "reginald", button: "Make BED",
    fields: [
      f.param("genes", "Gene symbols", "Comma-separated, for example CYP2D6,HLA-A"),
      f.param("presets", "Presets", "Comma-separated preset names; list the available ones below", { def: "pharmacogenes", send: true }),
      f.param("build", "Coordinate build", "Empty: hg38 unless a reference is supplied", { unset: "Auto", labels: { hg38: "GRCh38", hg19: "GRCh37", t2t: "T2T-CHM13" } }),
      f.param("pad_kb", "Padding each side (kb)", "100 means 100,000 bases on either side", { when: function (c) { return !c.v.no_merge; } }),
      f.param("no_merge", "Keep exact gene spans", "Export RefSeq spans without merging or padding"),
      f.param("list_presets", "List presets only", "Show sources and genes; write no BED"),
    ],
    more: [f.param("gene_file", "Gene-list file", "One symbol per line"), f.param("panel", "Research panel", "Read genes from a local panel file"),
      f.param("control_pool", "Autosomal controls", "Add this many reproducible, unmasked control targets for a CNV audit", { when: function (c) { return c.v.no_merge; } }),
      f.param("seed", "Control pool seed", "Reuse the seed to reproduce the same control selection", { when: function (c) { return c.v.no_merge && c.v.control_pool !== ""; } }),
      f.param("outdir", "Output folder", "Empty: server working folder")],
    extra: function () { return '<p class="v2-small">Next: <a class="v2-link" href="tool-panel-audit.html">Audit a research panel</a>.</p>'; },
    requests: function (c, base) {
      var r = base("panel/bed");
      if (c.v.no_merge) delete r.params.pad_kb;
      else delete r.params.control_pool;
      if (r.params.control_pool === undefined) delete r.params.seed;
      return [r];
    },
    run: function (c) {
      return { timeText: "seconds",
        blocked: !c.v.list_presets && !c.v.genes && !c.v.presets && !c.v.gene_file && !c.v.panel ? "Choose genes, a preset or a panel file." : null,
        makes: c.v.list_presets ? "Lists presets and their gene sources; writes no files." :
          c.v.no_merge ? "Writes a BED of exact RefSeq gene spans." : "Writes padded, merged targets and reports their share of the genome." };
    },
  });

  T.define({
    slug: "panel-audit", label: "Research panel audit", ops: ["panel/audit"], group: "Reports", lesson: LESSON,
    desc: "Inspect variant and coverage evidence for a research gene panel, with optional CNV calibration.",
    accepts: ["vcf"], file: "helen", button: "Run audit",
    fields: [f.param("panel", "Panel file", "Local research panel"),
      f.param("sample", "VCF sample", "Exact column name for a multi-sample VCF"),
      f.param("sex", "Sex for chrX calibration", "Use when the VCF has no calling-policy header", { unset: "From VCF policy", labels: { male: "Male", female: "Female" } })],
    learn: "Use calibration.exclude_genes in the panel to exclude additional genes from matched controls. Set dosage.max_gene_weight to cap small-variant burden per gene.",
    run: function (c) { return { timeText: "depends on the panel", blocked: c.v.panel ? null : "Choose a panel file.",
      makes: "Writes a research audit, not a clinical result." }; },
  });

  T.define({
    slug: "pet-align", label: "Dog or cat genome", ops: ["pet-align"], group: "Align", noInput: true,
    keywords: "pet canine feline fastq", lesson: { href: "learn-reference.html#builds", label: "Why the right reference matters" },
    desc: "Align a dog’s or cat’s FASTQ reads to its species’ reference, then call variants.",
    learn: "Built specifically for dog or cat FASTQ files, never a human genome: supply the matching species reference FASTA or a library containing it, since human references and human health annotations do not apply.\n\nProduces an indexed alignment alongside a VCF of variant calls for personal or research use, separate from clinical veterinary testing.",
    accepts: ["fastq"], file: "fastq", button: "Align & call",
    fields: [
      f.param("species", "Species", "", { labels: { dog: "Dog", cat: "Cat" } }),
      f.param("r1", "Read 1 FASTQ", "Choose pet reads on this computer, not the human demo pair", { def: "{{usersWorkspace}}/pet/reads_R1.fastq.gz", send: true, width: 420 }),
      f.param("r2", "Read 2 FASTQ", "Optional, for paired reads", { width: 420 }),
      f.param("ref", "Species reference", "Required here: a local species FASTA or reference library", { width: 420 }),
      f.param("format", "Alignment format", "", { labels: { BAM: "BAM", CRAM: "CRAM" } }),
    ],
    more: [f.threads(), f.sortMemory(), f.param("outdir", "Output folder", "Empty: beside the reads")],
    run: function (c) {
      return { timeText: "hours on a whole genome", memGB: 8,
        blocked: !c.v.r1 || !c.v.ref ? "Choose pet reads and the matching species reference." : null,
        makes: "Makes an indexed species alignment and a variant VCF. Input reads stay." };
    },
  });
})();
