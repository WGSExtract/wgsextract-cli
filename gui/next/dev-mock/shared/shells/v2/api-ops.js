/* Mock server core, part 2: the operations it knows (GET /v1/ops) and the
 * plan of a job: label, person, steps, simulated duration or download size,
 * outputs, temporary space and the capability flags it sets. A request's
 * mock-only "_mock" hint (from the UI's estimate engine) overrides any of
 * it; the real server ignores "_mock". Environment-agnostic. */
(function (root) {
  "use strict";
  var M = root.WGSMMock;

  /* op: [kind, title, minutes (CPU) or GB (download), summary]. "net" ops
   * are downloads: their time comes from the simulated network speed. */
  var OPS = {
    "call/small": ["job", "Call small variants", 40, "Call small variants from aligned reads"],
    inspect: ["query", "Inspect file", 0.2, "Inspect a BAM/CRAM, FASTQ, VCF/gVCF/BCF or cFASTA file"],
    "qc/coverage": ["job", "Coverage", 25, "Coverage per chromosome"],
    "library/facts/show": ["query", "Sample", 0.1, "Show a sample's settings"],
    "ref/status": ["query", "Reference status", 0.1, "Which reference data is installed"],
    "tools/check": ["query", "Check tools", 0.1, "Check the tools on this computer"],
    "tools/list": ["query", "List tools", 0, "List tools and their installation status"],
    "reads/realign": ["job", "Realign", 216, "Realign a BAM or CRAM to another reference"],
    "reads/align": ["job", "Align", 300, "Align FASTQ reads to a reference"],
    "reads/index": ["job", "Index", 6, "Create a BAM or CRAM index"],
    "reads/convert": ["job", "Convert reads", 55, "Convert reads to CRAM, BAM, FASTQ or uBAM"],
    "call/all": ["job", "Variant calling", 45, "Call the selected variant types"],
    "call/phase": ["job", "Phase", 70, "Phase variants"],
    "call/impute": ["job", "Impute", 90, "Impute genotypes from a panel"],
    "annotate/clinvar": ["job", "ClinVar", 4, "Annotate with ClinVar"],
    "vcf/export": ["job", "Variant table", 8, "Build a searchable variant table"],
    "annotate/vep": ["job", "VEP", 75, "Annotate variants with VEP"],
    "microarray/make": ["job", "DNA-test files", 11, "Make files for DNA-test sites"],
    "lineage/y": ["job", "Y haplogroup", 3.7, "Find the paternal haplogroup"],
    "lineage/mt": ["job", "mtDNA haplogroup", 1, "Find the maternal haplogroup"],
    "lineage/y-str": ["job", "Y-STR markers", 4, "Read Y-STR markers"],
    "ancestry/admixture": ["job", "Ancestry", 3, "Estimate ancestry proportions"],
    "report/make": ["job", "Personal report", 6, "Build the personal report"],
    "ref/get": ["net", "Download reference", 0.9, "Install a reference genome"],
    "ref/index": ["net", "Download indexes", 17, "Download (or build) aligner indexes"],
    "data/get": ["net", "Download reference data", 1, "Install a managed dataset"],
    "data/check": ["query", "Verify reference data", 0.1, "Verify an installed dataset"],
    "data/remove": ["job", "Remove reference data", 0.1, "Remove an installed dataset"],
    "data/recheck": ["query", "Recheck saved results", 0.1, "Compare saved results against current datasets"],
    "data/list": ["query", "List reference data", 0.1, "List managed datasets"],
    "data/status": ["query", "Reference data status", 0.1, "Inspect managed datasets"],
    "library/examples/list": ["query", "Library", 0.1, "List example genomes"],
    "library/examples/get": ["net", "Download an example genome", 9.6, "Download example genomes"],
    "call/sv": ["job", "Structural variants", 80, "Find structural variants"],
    "call/cnv": ["job", "Copy-number changes", 90, "Find copy-number changes"],
    "vcf/trio": ["job", "Family trio", 10, "Analyse a child with both parents"],
    "annotate/gnomad": ["job", "gnomAD frequencies", 5, "Annotate with gnomAD frequencies"],
    "annotate/revel": ["job", "REVEL", 3, "Annotate with REVEL scores"],
    "annotate/cadd": ["job", "CADD", 8, "Annotate with CADD scores"],
    "annotate/alphamissense": ["job", "AlphaMissense", 3, "Annotate with AlphaMissense"],
    "annotate/spliceai": ["job", "SpliceAI", 4, "Annotate with SpliceAI"],
    "health/pgx": ["job", "Pharmacogenomics", 6, "Run PharmCAT"],
    "qc/fastqc": ["job", "Read quality", 90, "Check reads with FastQC"],
    "qc/fastp": ["job", "Read quality (fastp)", 15, "Check reads with fastp"],
    "qc/contamination": ["job", "Contamination", 15, "Estimate contamination"],
    "ancestry/relate": ["job", "Relatedness", 5, "Compare genomes for relatedness"],
    "qc/vcf": ["job", "VCF quality", 2, "Summarise a VCF"],
    "health/hla": ["job", "HLA typing", 25, "Type the HLA genes"],
    "health/cyp2d6": ["job", "CYP2D6 typing", 10, "Type CYP2D6"],
    "health/smn": ["job", "SMN typing", 5, "Count SMN1 and SMN2 copies"],
    "health/repeats": ["job", "Repeat expansions", 40, "Size repeat expansions"],
    "reads/extract": ["job", "Extract reads", 2, "Copy reads by preset, region or gene"],
    "reads/region": ["job", "Extract a region", 10, "Extract a chromosome set"],
    "consensus/mt": ["job", "mtDNA FASTA", 2, "Extract the mtDNA sequence"],
    "call/mt": ["job", "mtDNA VCF", 2, "Extract mtDNA variants"],
    "call/y": ["job", "Y-DNA VCF", 4, "Extract Y SNP calls"],
    "health/pgs": ["job", "Polygenic score", 5, "Compute a polygenic score"],
    "methylation/pileup": ["job", "Methylation", 180, "Read methylation marks"],
    "reads/sort": ["job", "Sort and index", 25, "Coordinate-sort a new copy"],
    "reads/unsort": ["job", "Mark unsorted", 15, "Copy with an unsorted header"],
    "reads/unindex": ["job", "Remove indexes", 0.1, "Delete index files, keeping the reads"],
    "reads/merge": ["job", "Merge runs", 35, "Merge sorted files from one sample"],
    "inspect/build": ["query", "Identify reference", 0.1, "Read the sequence dictionary"],
    "reads/repair": ["job", "Repair FTDNA read names", 20, "Write a repaired BAM copy"],
    "vcf/repair": ["job", "Repair a VCF", 1, "Write a repaired VCF copy"],
    "library/facts/set": ["job", "Set sample overrides", 0.1, "Record sex and platform overrides"],
    "library/facts/unset": ["job", "Remove sample overrides", 0.1, "Return selected facts to detection"],
    "sign/create": ["job", "Create checksums", 5, "Hash files and optionally sign the manifest"],
    "sign/verify": ["job", "Verify checksums", 5, "Verify file hashes and signature trust"],
    "microarray/identify": ["query", "Identify chip", 0.1, "Identify microarray vendor and revision"],
    "workflow/run": ["job", "Whole-sample analysis", 120, "Inspect, call, annotate and filter"],
    "workflow/batch": ["job", "Prepare batch CSV", 0.1, "Group local files into samples"],
    "qc/multiqc": ["job", "MultiQC", 2, "Combine existing quality reports"],
    "vcf/filter": ["job", "Filter variants", 2, "Keep matching variants in a new VCF"],
    "annotate/custom": ["job", "Copy annotations", 3, "Copy columns from a local source"],
    "annotate/chain": ["job", "Annotation chain", 20, "Apply installed annotation steps"],
    "health/acmg": ["job", "Research ACMG", 8, "Research-only automated classification"],
    "annotate/gerp": ["job", "GERP++", 3, "Annotate evolutionary constraint"],
    "annotate/phylop": ["job", "phyloP", 3, "Annotate conservation and acceleration"],
    "annotate/pharmgkb": ["job", "PharmGKB", 3, "Annotate drug-response associations"],
    "annotate/gnomad-sv": ["job", "SV frequencies", 4, "Match structural variants to population data"],
    "consensus/apply": ["job", "Consensus FASTA", 5, "Apply variants to the reference"],
    "reads/subset": ["job", "Random subset", 15, "Downsample reads to a new BAM"],
    "health/panel/bed": ["job", "Gene-panel BED", 0.1, "Pad and merge local gene coordinates"],
    "reads/basecall": ["job", "Basecall signal", 180, "Turn POD5 into an unaligned BAM"],
  };

  function has(table, key) {
    return Object.prototype.hasOwnProperty.call(table, key);
  }

  /* Every operation of the real API (shared/data/api-schema.js); OPS adds
   * how long a run takes. One without an entry is a 10-minute job. */
  /* A reference's catalog code: ref/get's genome, or the name of a
   * FASTA path as other operations send it (…/genomes/hs38.fa.gz) */
  function refName(p) {
    var ref = p.genome || p.ref || p.code;
    return ref ? String(ref).replace(/^.*[\\/]/, "").replace(/\.(fa|fasta|fna)(\.gz)?$/, "") : null;
  }

  function indexAligner(p) {
    return p.aligner || (p.download === false ? root.WGSMSchema.ops["ref/index"].fields.aligner.default : "bwa-mem2");
  }

  function known(op) {
    var schema = root.WGSMSchema && root.WGSMSchema.ops;
    if (has(OPS, op)) return OPS[op];
    return schema && has(schema, op) ? ["job", op, 10, schema[op].summary] : null;
  }

  /* Steps: [name, weight] (CPU: share of the time; downloads: GB) */
  var STEPS = {
    "call/small": [["Call variants", 36], ["Index variants", 4]],
    "reads/realign": [["Extract reads", 37.7], ["Align", 135.1, "reads"], ["Sort and index", 40.4]],
    "reads/align": [["Align", 240, "reads"], ["Sort", 40], ["Index", 20]],
    "microarray/make": [["Call chip positions", 9], ["Write files", 2]],
    "reads/convert": [["Convert", 50], ["Index", 5]],
    "reads/index": [["Index", 1]],
    /* analyze.py's journal steps: info, both haplogroups, snp and indel
     * calling, then annotate and discovery per VCF */
    "workflow/run": [["Sample facts", 6], ["Maternal haplogroup", 3], ["Paternal haplogroup", 3],
      ["Call SNPs", 40], ["Call indels", 44], ["Annotate", 18], ["Find significant variants", 6]],
  };

  var READS_PER_GB = 876231560 / 118;
  var CHAIN_STEPS = ["clinvar", "revel", "phylop", "cadd", "gerp", "gnomad", "spliceai", "alphamissense", "pharmgkb", "vep", "gtex", "regulatory"];
  var REF_GB = { hs38: 0.9, hs37d5: 0.9, T2Tv20: 0.9, hs38d1: 1.0, hs38DH: 1.0, hg38: 0.9, hg19: 0.9, hs37: 0.9 };

  function describe(op) {
    var o = known(op);
    return o && { op: op, kind: o[0] === "query" ? "query" : "job", destructive: false, summary: o[3] };
  }

  function first(name) {
    return String(name || "").trim().split(/\s+/)[0];
  }

  function base(path) {
    return String(path || "").split(/[\\/]/).pop();
  }

  function dirOf(path) {
    return String(path || "").replace(/[\\/][^\\/]*$/, "");
  }

  /* The library file a path names, matched on its file name */
  function fileFor(config, path) {
    if (!path) return null;
    var name = base(path);
    var files = config.files;
    var key = Object.keys(files).filter(function (k) {
      var f = files[k];
      return f.path === path || f.name === name || f.r1 === name || f.r2 === name;
    })[0];
    return key ? Object.assign({ id: key }, files[key]) : null;
  }

  function refDir(machine, ref) {
    return machine.workspace + "/reference/" + ref;
  }

  /* Default outputs: [{path, gb, kind, role, library}] */
  function outputsFor(op, p, file, machine) {
    var source = p.input || p.vcf_input || p.r1 || (p.inputs && p.inputs[0]) || p.manifest || (p.paths && p.paths[0]);
    var stem = file ? file.stem : base(source || "output").replace(/\..*$/, "");
    var folder = file ? dirOf(file.path) : source ? dirOf(source) : machine.workspace;
    var configured = p.outdir || machine.outputDirectory;
    var dir = configured ? String(configured).replace(/[\\/]$/, "") : /(^|[\\/])wgse$/i.test(folder) ? folder : folder + "/wgse";
    var size = file ? file.size || 1 : 1;
    var ext = String(p.format || (p.output_profile && p.output_profile !== "default" ? "CRAM" : "BAM")).toLowerCase();
    switch (op) {
      case "reads/realign":
        return [{ path: dir + "/" + stem + "_aligned." + ext, gb: Math.round(size * (ext === "cram" ? 0.37 : 0.9)), kind: ext, role: "output", library: true }];
      case "reads/align":
        if (p.species === "dog" || p.species === "cat") return operationOutputs(op, p, file, dir, stem, size);
        return [{ path: dir + "/" + stem.replace(/_R?1(_001)?$/, "") + "_aligned." + ext, gb: Math.round(size * (ext === "cram" ? 0.44 : 1.1)), kind: ext, role: "output", library: true }];
      case "reads/convert":
        if (p.to === "cram") return [{ path: dir + "/" + stem + ".cram", gb: Math.round(size * (file && file.tag === "CRAM" ? 1 : 0.38)), kind: "cram", role: "output", library: true }];
        if (p.to === "bam") return [{ path: dir + "/" + stem + ".bam", gb: Math.round(size * (file && file.tag === "CRAM" ? 3 : 1)), kind: "bam", role: "output", library: true }];
        if (p.to === "ubam") return [{ path: dir + "/" + stem + "_unaligned.bam", gb: Math.round(size * (file && file.tag === "CRAM" ? 2.4 : 0.8)), kind: "bam", role: "output" }];
        return ["R1", "R2"].map(function (mate) {
          return { path: p[mate.toLowerCase()] || dir + "/" + stem + "_" + mate + ".fastq.gz", gb: size * (file && file.tag === "CRAM" ? 1.35 : 0.45), kind: "fastq", role: "output" };
        });
      case "reads/index":
        var index = /\.cram$/i.test(p.input) ? "crai" : "bai";
        return [{ path: (file ? file.path : p.input) + "." + index, gb: 0.009, kind: index, role: "index" }];
      case "microarray/make":
        return [
          { path: dir + "/" + stem + "_CombinedKit_v5.txt", gb: 0.024, kind: "tsv", role: "kit" },
          { path: dir + "/" + stem + "_23andMe_v5.txt.zip", gb: 0.006, kind: "zip", role: "kit" },
        ];
      case "call/small":
        return [{ path: dir + "/" + stem + "." + op.split("/")[1] + ".vcf.gz", gb: 0.15, kind: "vcf", role: "calls" }];
      case "call/all":
        var types = (p.types || "snp,indel").split(",");
        var gvcf = p.reference_evidence === "gvcf";
        var names = p.merge ? [gvcf ? "variants.g" : "variants"] : (gvcf ? ["bcftools.g"].concat(types.filter(function (t) { return t === "sv" || t === "cnv"; })) : types.map(function (t) { return t === "snp" ? "snps" : t === "indel" ? "indels" : t; }));
        return names.reduce(function (list, name) {
          return list.concat([{ path: dir + "/" + name + ".vcf.gz", gb: 0.15, kind: "vcf", role: gvcf && /\.g$/.test(name) ? "reference_evidence" : "calls" },
            { path: dir + "/" + name + ".vcf.gz.tbi", gb: 0.001, kind: "tbi", role: "index" }]);
        }, []);
      case "ref/index":
        if (p.download !== false) return netOutputs(op, p, machine);
        var reference = p.ref || refDir(machine, "hs38") + "/hs38.fa.gz";
        var aligner = indexAligner(p);
        var suffixes = aligner === "minimap2" ? ["." + p.preset + ".mmi"] :
          aligner === "bwa-mem2" ? [".0123", ".amb", ".ann", ".bwt.2bit.64", ".pac"] : [".amb", ".ann", ".bwt", ".pac", ".sa"];
        if (p.dense_sa) suffixes = [".wgse-sa" + (p.interval || 16)];
        return suffixes.map(function (suffix) {
          return { path: reference + suffix, gb: 1, kind: "data", role: "index" };
        });
      default:
        if (has(OPS, op) && OPS[op][0] === "net") return netOutputs(op, p, machine);
        var result = operationOutputs(op, p, file, dir, stem, size);
        if (result) return result;
        return [{ path: dir + "/" + stem + "_" + op.replace(/\//g, "_") + ".json", gb: 0.001, kind: "json", role: "report" }];
    }
  }

  /* Mock sizes, not benchmark claims. Read copies scale with the source;
   * annotations scale with the VCF. No fabricated ".op-name" extensions. */
  function operationOutputs(op, p, file, dir, stem, size) {
    function output(name, gb, kind) {
      return [{ path: p.output || dir + "/" + name, gb: gb, kind: kind, role: "output" }];
    }
    var bamSize = size * (file && file.tag === "CRAM" ? 3 : 1);
    if (op === "reads/unindex" || op === "sign/verify" || op === "library/facts/show" || op === "microarray/identify" || op === "inspect/build") return [];
    if (op === "library/facts/set" || op === "library/facts/unset") return output("wgsextract.sample.toml", 0.000001, "toml");
    if (op === "reads/sort" || op === "reads/unsort") {
      var kind = file && file.tag === "CRAM" ? "cram" : "bam";
      return output(stem + (op === "reads/sort" ? "_sorted." : "_unsorted.") + kind, size, kind);
    }
    if (op === "reads/merge") {
      if (p.merge_lanes || p.merge_runs || p.interleave) {
        if (p.interleave) return output(stem + "_interleaved.fastq.gz", size, "fastq");
        return ["R1", "R2"].map(function (mate) {
          return { path: dir + "/" + stem + "_" + mate + ".fastq.gz", gb: size, kind: "fastq", role: "output" };
        });
      }
      return output("merged" + (p.cram ? ".cram" : ".bam"), bamSize * (p.inputs || []).length * (p.cram ? 0.38 : 1), p.cram ? "cram" : "bam");
    }
    if (op === "reads/repair") return output(stem + "_repaired.bam", bamSize, "bam");
    if (op === "vcf/repair") return output(stem + (p.source === "ftdna" ? "_repaired.vcf" : "_prepared.vcf.gz"), size, "vcf");
    if (op === "sign/create") return output("SHA256SUMS", 0.000001, "text");
    if (op === "workflow/batch") return output("batch.csv", 0.00001, "csv");
    if (/^deps\//.test(op)) return [];
    if (op === "qc/multiqc") {
      return p.metrics_only
        ? [{ path: (p.outdir || p.input) + "/wgsextract_metrics_mqc.json", gb: 0.0001, kind: "json", role: "report" }]
        : [{ path: (p.outdir || p.input) + "/multiqc_report.html", gb: 0.005, kind: "html", role: "report" }];
    }
    if (op === "health/panel/bed") return p.list_presets ? [] : output("panel.bed", 0.0001, "bed");
    if (op === "reads/subset") return output(stem + "_subset.bam", bamSize * (p.fraction || 0.1), "bam");
    var associated = p.y_scope === "associated" ? "_associated" : "";
    if (op === "reads/extract" && p.region === "y") return output(stem + "_Y" + (p.poz ? "_poz" : associated) + ".bam", bamSize * (p.poz ? 0.008 : 0.02), "bam");
    if (op === "reads/extract" && p.region === "ymt") return output(stem + (p.t2t ? "_Y_MT_T2T.bam" : "_Y_MT" + associated + ".bam"), bamSize * 0.01, "bam");
    if (op === "reads/region") {
      var target = { mt: "MT", y: "Y", ymt: "Y_MT", autox: "autosomes_X" }[p.target];
      return String(p.formats || "bam").split(",").map(function (format) {
        var name = format === "bam" && p.target === "mt" ? "mtDNA" : target + (format === "bam" && p.poz ? "_poz" : associated);
        return { path: dir + "/" + stem + "_" + name + "." + (format === "vcf" ? "vcf.gz" : format),
          gb: (format === "bam" ? bamSize : format === "fasta" ? 3 : 0.2) * (p.target === "autox" ? 0.98 : p.target === "mt" ? 0.0005 : 0.01), kind: format, role: "output" };
      });
    }
    if (op === "reads/basecall") {
      var model = base(p.model || "hac").replace(/[^a-zA-Z0-9._-]/g, "_");
      return output(stem + "." + model + ".bam", size * 0.25, "bam");
    }
    if (op === "reads/align" && (p.species === "dog" || p.species === "cat")) {
      var petStem = stem.replace(/_R?1(_001)?$/, "") + "_" + p.species;
      var petKind = String(p.format || "BAM").toLowerCase();
      var aligned = output(petStem + "." + petKind, size * (petKind === "cram" ? 0.4 : 1), petKind);
      aligned[0].library = true;
      return aligned.concat(output(petStem + ".vcf.gz", 0.15, "vcf"));
    }
    if (op === "workflow/run") return output("significant_SNP_" + stem + ".vcf.gz", 0.01, "vcf");
    if (op === "consensus/apply") return output(stem + "_consensus.fa.gz", p.region ? 0.001 : 0.9, "fasta");
    if (op === "consensus/cfasta") return output(stem + ".cfa" + (p.compress === false ? "" : ".gz"), p.region ? 0.001 : 0.9, "fasta");
    if (op === "consensus/to-gvcf") return output(stem + ".g.vcf.gz", p.region ? 0.001 : 0.3, "vcf");
    if (op === "vcf/merge") {
      var merged = p.output || dir + "/" + stem + "_merged.vcf.gz";
      return [{ path: merged, gb: 0.15, kind: "vcf", role: "calls" },
        { path: merged + ".tbi", gb: 0.001, kind: "tbi", role: "index" }];
    }
    if (op === "vcf/export") {
      var tableFormat = p.table_format || "tsv";
      return output(stem + "_variants." + tableFormat, 0.4, tableFormat).concat(p.no_sqlite ? [] : output(stem + "_variants.sqlite", 0.4, "sqlite"));
    }
    if (op === "annotate/chain") {
      var sizeHint = p.region || p.bed ? 0.1 : 1;
      var chain = [
        { path: dir + "/chain_annotated.vcf.gz", gb: size * 1.3 * sizeHint, kind: "vcf", role: "annotated_vcf" },
        { path: dir + "/chain_annotated.vcf.gz.tbi", gb: 0.001 * sizeHint, kind: "tbi", role: "index" },
      ];
      var format = p.table_format || "tsv";
      if (p.to_table) chain.push(
        { path: dir + "/chain_annotated_variants." + format, gb: 0.4 * sizeHint, kind: format, role: "variant_table" },
        { path: dir + "/chain_annotated_variants.sqlite", gb: 0.4 * sizeHint, kind: "sqlite", role: "variant_database" });
      if (String(p.annotations || "").toLowerCase().split(",").map(function (track) { return track.trim(); }).indexOf("gtex") >= 0) chain.push(
        { path: dir + "/chain_gtex_eqtl" + (p.pairs ? "_pairs" : "") + ".tsv", gb: 0.01 * sizeHint, kind: "tsv", role: "gtex_eqtl_associations" });
      return chain;
    }
    var names = { "vcf/filter": "filtered", "annotate/custom": "annotated", "health/acmg": "acmg_annotated",
      "annotate/gerp": "gerp_annotated", "annotate/phylop": "phylop_annotated",
      "annotate/pharmgkb": "pharmgkb_annotated", "annotate/gnomad-sv": "sv_freq_annotated" };
    var name = names[op];
    if (name) {
      var results = output(name + ".vcf.gz", size * (op === "vcf/filter" ? 0.2 : 1.3), "vcf");
      if (op === "health/acmg") results = results.concat(output("acmg_summary.json", 0.0001, "json"));
      if (op === "annotate/gnomad-sv") results = results.concat(output("sv_freq.tsv", 0.001, "tsv"));
      return results;
    }
    return null;
  }

  function netOutputs(op, p, machine) {
    var ref = refName(p) || "hs38";
    var gb = OPS[op][2];
    var path;
    if (op === "ref/get") {
      if (p.url) {
        path = p.out || machine.workspace + "/downloads/" + base(p.url || "file");
      } else {
        gb = REF_GB[ref] || gb;
        path = refDir(machine, ref) + "/" + ref + ".fa.gz";
      }
    } else if (op === "ref/index") {
      path = refDir(machine, ref) + "/" + ref + ".fa.gz." + indexAligner(p) + ".tar";
    } else if (op === "data/get" && p.dataset === "vep") {
      gb = p.assembly === "T2T-CHM13v2.0" ? 1 : 26;
      path = machine.workspace + "/reference/vep/" + (p.engine || "vep-rs") + "/" + (p.assembly || "GRCh38") + ".tar";
    } else if (op === "data/get") {
      path = machine.workspace + "/reference/" + (p.dataset || "data") + "/" + (p.assembly || "GRCh38") + ".tar";
    } else {
      path = machine.workspace + "/reference/" + op.split("/")[1] + "/" + (p.assembly || "GRCh38") + ".tar";
    }
    return [{ path: path, gb: gb, kind: "data", role: "download" }];
  }

  function flagsFor(op, p, file) {
    var ref = refName(p);
    if (op === "ref/get" && ref) return ["ref-" + ref];
    if (op === "ref/index" && ref && indexAligner(p) === "bwa-mem2") return ["mem2-" + ref];
    if (op === "data/get" && p.dataset === "imputation") return ["panel-1kg"];
    if (op === "data/get" && p.dataset === "vep") return ["vep-cache", "vepcache-" + (p.engine || "vep-rs") + (p.assembly && p.assembly !== "GRCh38" ? ":" + p.assembly : "")];
    if (op === "data/get" && (p.dataset === "clinvar" || p.dataset === "gnomad" || p.dataset === "gnomad-sv")) return [p.dataset];
    if (op === "reads/index" && file && file.needs) return [file.needs];
    return [];
  }

  function labelFor(op, p, who) {
    var title = known(op)[1];
    var ref = refName(p);
    if (op === "reads/realign") return "Realign " + who + " to " + (ref || "hs38");
    if (op === "reads/align") return "Align " + who + "’s reads to " + (ref || "hs38");
    if (op === "ref/get") return "Download reference " + (ref || "");
    if (op === "ref/index") return (p.download === false ? "Build " : "Download ") + indexAligner(p) + "’s index for " + (ref || "hs38");
    if (op === "reads/index") return "Index " + who + "’s file";
    return who ? title + " for " + who : title;
  }

  /* Normalise "_mock".steps: strings, [name, w] or {name, w|gb, unit} */
  function normSteps(list) {
    return list.map(function (s) {
      if (typeof s === "string") return { name: s, w: 1 };
      if (Array.isArray(s)) return { name: s[0], w: s[1] || 1, unit: s[2] || null };
      return { name: s.name, w: s.w || s.gb || 1, unit: s.unit || null, detail: s.detail || null };
    });
  }

  function chainAnnotations(p) {
    if (p.region && p.bed) M.fail(400, "usage", "--region and --bed cannot be used together.");
    if (p.table_format && !p.to_table) M.fail(400, "usage", "--table-format requires --to-table.");
    var defaults = root.WGSMSchema.ops["annotate/chain"].fields.annotations.default;
    var names = (p.annotations === undefined ? defaults : p.annotations).toLowerCase().split(",").map(function (name) { return name.trim(); }).filter(Boolean);
    if (!names.length || names.some(function (name) { return CHAIN_STEPS.indexOf(name) < 0; })) {
      M.fail(400, "usage", "Choose valid annotation steps: " + CHAIN_STEPS.join(", ") + ".");
    }
    return names;
  }

  /* The job's plan, from defaults and the request's "_mock" hint.
   * work: CPU jobs in simulated ms, downloads in bytes. */
  M.plan = function (op, params, config, machine) {
    var o = known(op);
    if (!o) M.fail(404, "unknown_op", "No operation " + JSON.stringify(op) + ".");
    var p = params || {};
    if (op === "health/acmg" && !p.research_acmg) M.fail(400, "acmg_research_only", "Explicit research-only acknowledgement is required.");
    if (op === "health/acmg" && machine.os === "windows" && machine.arch !== "x86-64") M.fail(400, "unsupported_platform", "Windows fastVEP requires x86-64.");
    if (p.y_scope === "associated" && (p.poz || p.ybrowse || op === "reads/region" && p.target !== "y" && p.target !== "ymt")) {
      M.fail(400, "usage", "Associated Y contigs require a Y target without the chrY mask or yBrowse SNP targets.");
    }
    var hint = p._mock || {};
    var file = fileFor(config, p.input || p.vcf_input || p.r1 || (p.inputs && p.inputs[0]));
    var personId = hint.person !== undefined ? hint.person : file ? file.person : null;
    var person = personId && config.people[personId];
    var who = person ? first(person.name) : "";
    var net = o[0] === "net" && !(op === "ref/index" && p.download === false);
    var outputs = (hint.outputs || outputsFor(op, p, file, machine)).map(function (out) {
      var o2 = Object.assign({ kind: "data", role: "output" }, out);
      o2.disk = M.diskFor(machine, o2.disk || o2.path).id;
      if (hint.targetDisk) {
        var target = M.diskFor(machine, hint.targetDisk);
        o2.disk = target.id;
        o2.path = target.path.replace(/\/$/, "") + "/wgs-extract/" + base(o2.path);
      }
      return o2;
    });
    var annotations = op === "annotate/chain" ? chainAnnotations(p) : null;
    var chain = annotations && annotations.slice();
    if (chain && (p.region || p.bed)) {
      // The demo assumes a FASTA and bigWig phyloP, so neither phyloP, GERP nor VEP needs whole-contig context.
      var lastContext = chain.reduce(function (last, ann, i) {
        return ["phylop", "gerp", "vep"].indexOf(ann) < 0 ? i : last;
      }, -1);
      if (lastContext >= 0) chain.splice(lastContext + 1, 0, "trim");
      chain.unshift("select");
    }
    if (chain && p.to_table) chain.push("Export table");
    var steps = normSteps(hint.steps || chain || (has(STEPS, op) && STEPS[op]) || [[net ? "Download" : "Run", 1]]);
    var total;
    if (net) {
      var gb = hint.gb || outputs.reduce(function (a, out) {
        return a + out.gb;
      }, 0);
      total = Math.round(gb * 1e9);
      if (hint.gb && outputs.length === 1) outputs[0].gb = hint.gb;
    } else {
      var minutes = hint.hours ? hint.hours * 60 : o[2] * (op === "reads/realign" || op === "reads/align" ? (file && file.gb ? file.gb / 118 : 1) : 1);
      total = Math.round(minutes * 60000);
    }
    var sum = steps.reduce(function (a, s) {
      return a + s.w;
    }, 0);
    steps.forEach(function (s) {
      s.work = Math.round((s.w / sum) * total);
      if (s.unit === "reads") s.total = Math.round((file && file.gb ? file.gb : 118) * READS_PER_GB);
    });
    return {
      label: hint.label || labelFor(op, p, who),
      person: personId || null,
      mode: net ? "net" : "cpu",
      work: total,
      steps: steps,
      outputs: outputs,
      tempGB: hint.tempGB !== undefined ? hint.tempGB : op === "reads/realign" || op === "reads/align" ? Math.round((file ? file.size : 90) * 0.45) : 0,
      tempDisk: outputs[0] ? outputs[0].disk : "system",
      memGB: hint.memGB || (op === "reads/realign" || op === "reads/align" ? 18 : 4),
      flags: hint.flags || flagsFor(op, p, file),
      warnings: hint.warnings || [],
      cancelFlags: hint.cancelFlags || (op === "reads/realign" ? ["realign-cancelled"] : []),
      fail: hint.fail ? Object.assign({ at: 0.1, message: "Simulated failure requested for this job." }, hint.fail === true ? {} : hint.fail) : null,
      thenRerun: hint.thenRerun || null,
      url: net ? p.url || "https://mock.wgsextract.invalid/" + op + "/" + base(outputs[0].path) : null,
      inputs: ["input", "vcf_input", "r1", "r2", "manifest"].filter(function (role) {
        return typeof p[role] === "string" && p[role];
      }).map(function (role) {
        var ext = p[role].match(/\.(bam|cram|vcf|bcf|fastq|fq)(?:\.(gz|bgz))?$/i);
        return { path: p[role], kind: ext ? ext[1].toLowerCase() : "file", role: role };
      }).concat((p.inputs || []).map(function (path) {
        return { path: path, kind: /\.cram$/i.test(path) ? "cram" : "bam", role: "inputs" };
      })),
      metrics: hint.metrics || (annotations ? { annotations_applied: annotations.join(","), annotations_skipped: 0 } : {}),
    };
  };

  /* A dry_run request: the real job's plan, with each step marked run or
   * skip and why (earlier runs of the same op and input, restart,
   * force_steps), as the CLI logs it. Nothing is written, so it runs as a
   * quick query that finishes at once. */
  M.dryRun = function (plan, op, params, jobs, machine) {
    var input = params.input || params.vcf_input || params.r1 || "";
    var same = jobs.filter(function (j) {
      var q = j.params;
      return j.op === op && !q.dry_run && (q.input || q.vcf_input || q.r1 || "") === input;
    });
    var forced = params.force_steps || [];
    var done = same.filter(function (j) {
      return j.status === "succeeded";
    }).pop();
    var stopped = same.filter(function (j) {
      return ["failed", "cancelled", "interrupted"].indexOf(j.status) >= 0 && j.stopWork;
    }).pop();
    var active = same.filter(function (j) {
      return j.status === "running" || j.status === "queued";
    })[0];
    var sum = 0;
    var steps = plan.steps.map(function (s) {
      sum += s.work;
      var force = forced.some(function (f) {
        return s.name.toLowerCase().indexOf(String(f).toLowerCase()) >= 0;
      });
      if (/^Call /.test(s.name) && (params.skip_calling || (params.vcf_inputs && params.vcf_inputs.length))) {
        return { name: s.name, action: "skip", why: params.skip_calling ? "Skip variant calling is on" : "Uses the VCFs you supplied instead" };
      }
      if (params.restart) return { name: s.name, action: "run", why: "Start over is on, so earlier results aren’t reused" };
      if (force) return { name: s.name, action: "run", why: "Selected to rerun" };
      if (done) return { name: s.name, action: "skip", why: "Completed in job " + done.id + "; output file is still present" };
      if (stopped && sum <= stopped.stopWork) return { name: s.name, action: "skip", why: "Completed before job " + stopped.id + " was " + stopped.status + "; its output is kept" };
      return { name: s.name, action: "run", why: stopped ? "Not finished when job " + stopped.id + " was " + stopped.status : "No earlier result to reuse" };
    });
    var notes = [];
    if (active) notes.push("Matching job " + active.id + " is already " + active.status + "; starting another will wait in the queue and repeat its work.");
    if (plan.memGB > machine.ramGB) notes.push("Needs about " + Math.round(plan.memGB) + " GB of RAM, and this computer has " + machine.ramGB + " GB; preflight will block the run.");
    else notes.push("Memory: needs about " + Math.round(plan.memGB) + " GB of " + machine.ramGB + " GB.");
    if (plan.tempGB) notes.push("Temporary space: about " + Math.round(plan.tempGB) + " GB, removed when it finishes.");
    plan.outputs.forEach(function (o) {
      notes.push("Would write " + o.path + (o.gb ? " (about " + o.gb + " GB)" : "") + ".");
    });
    return Object.assign({}, plan, {
      label: "Dry run: " + plan.label, mode: "cpu", work: 0, steps: [{ name: "Plan", w: 1, work: 0 }],
      outputs: [], tempGB: 0, memGB: 0.2, flags: [], cancelFlags: [], fail: null, thenRerun: null, url: null,
      dryRun: { steps: steps, notes: notes },
    });
  };

  M.ops = {
    names: function () {
      var schema = root.WGSMSchema && root.WGSMSchema.ops;
      return schema ? Object.keys(schema).sort() : Object.keys(OPS);
    },
    describe: describe, fileFor: fileFor, first: first,
  };
})(typeof globalThis !== "undefined" ? globalThis : this);
