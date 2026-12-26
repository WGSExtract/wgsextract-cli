package classic

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
)

var (
	provHTSLib = Provenance{
		Source:       "https://www.htslib.org/",
		Organization: "SAMtools / HTSlib team (Wellcome Sanger Institute & Genome Research Ltd)",
		License:      "MIT / Expat (permissive open source; free for personal, academic, and commercial use).",
	}
	provOpenJDK = Provenance{
		Source:       "https://openjdk.org/",
		Organization: "OpenJDK Community",
		License:      "GPL-2.0 with Classpath Exception (free to run and distribute; linking does not force GPL on apps).",
	}
	provGlimpse2 = Provenance{
		Source:       "https://odelaneau.github.io/GLIMPSE/",
		Organization: "Olivier Delaneau Lab (University of Lausanne)",
		License:      "MIT (permissive open source; free for personal, academic, and commercial use).",
	}
	provVepRS = Provenance{
		Source:       "https://github.com/natera-open-source/vep-rs",
		Organization: "Natera Open Source",
		License:      "Apache-2.0 (permissive open source; free for personal, academic, and commercial use).",
	}
	provPython = Provenance{
		Summary:      "Python 3 interpreter powering WGS Extract scripts and workflows.",
		Source:       "https://www.python.org/",
		Organization: "Python Software Foundation (PSF)",
		License:      "PSF License v2 (permissive open source; free for personal, academic, and commercial use).",
	}
	provDeepVariant = Provenance{
		Source:       "https://github.com/google/deepvariant",
		Organization: "Google Health Genomics / WGS Extract native build",
		License:      "BSD-3-Clause (permissive open source; free for personal, academic, and commercial use).",
	}
	provIlluminaPolyform = Provenance{
		Organization: "Illumina, Inc.",
		License:      "PolyForm Strict 1.0.0 (source-available; non-commercial / restricted redistribution—check Illumina license for commercial use).",
	}

	toolProvenanceMap = map[string]Provenance{
		"WGSExtract-cli": {
			Summary:      "Core WGS Extract command-line engine powering all genome analysis, extraction, and reporting workflows. Updated via Settings: Setup.",
			Source:       "https://github.com/WGSExtract/wgsextract-cli",
			Organization: "WGS Extract Contributors",
			License:      "GPL-3.0-or-later (open source; free to use; redistributed modifications must stay GPL-3.0-or-later).",
		},
		"Python Runtime": provPython,
		"python3":        provPython,
		"samtools":       withSummary("Reads, writes, indexes, sorts, and inspects SAM/BAM/CRAM alignment files.", provHTSLib),
		"bcftools": {
			Summary:      "Calls, filters, merges, queries, and manipulates VCF/BCF variant files.",
			Source:       "https://www.htslib.org/",
			Organization: "SAMtools / HTSlib team (Wellcome Sanger Institute & Genome Research Ltd)",
			License:      "MIT / GPL-3.0 (dual-licensed; free for personal, academic, and commercial use; GPL-3.0 applies when built with GSL).",
		},
		"tabix":   withSummary("Builds and queries position indexes (.tbi/.csi) on BGZF-compressed VCF/BED/TSV files.", provHTSLib),
		"bgzip":   withSummary("Block-level gzip compressor (BGZF) required for indexed BAM/VCF/BED files.", provHTSLib),
		"htsfile": withSummary("Identifies SAM/BAM/CRAM/VCF/BCF and compression formats.", provHTSLib),
		"bwa": {
			Summary:      "Burrows-Wheeler Aligner (BWA-MEM) for short-read DNA alignment. Very memory efficient; under 10 GB on a 20-core processor.",
			Source:       "https://github.com/lh3/bwa",
			Organization: "Heng Li (Dana-Farber Cancer Institute / Harvard Medical School)",
			License:      "GPL-3.0 (open source; free to use; redistributed modifications must stay GPL-3.0).",
		},
		"bwa-mem2": {
			Summary:      "SIMD-accelerated successor to BWA-MEM producing identical alignments faster. Requires large amounts of RAM (40 GB or more for a 30x WGS).",
			Source:       "https://github.com/bwa-mem2/bwa-mem2",
			Organization: "Intel Labs & Heng Li",
			License:      "MIT (permissive open source; free for personal, academic, and commercial use).",
		},
		"bwa-mem3": {
			Summary:      "High-performance BWA-MEM3 short-read aligner compatible with bwa-mem2 indexes. New, experimental, buggy, early release.",
			Source:       "https://github.com/fg-labs/bwa-mem3",
			Organization: "Fulcrum Genomics (fg-labs)",
			License:      "MIT (permissive open source; free for personal, academic, and commercial use).",
		},
		"tar": {
			Summary:      "Archive utility used to unpack downloaded reference and data bundles.",
			Source:       "https://www.gnu.org/software/tar/",
			Organization: "GNU Project / OS vendor (BSD tar on macOS)",
			License:      "GPL-3.0 (GNU tar) or BSD-2-Clause (libarchive/macOS bsdtar); free to use.",
		},
		"minimap2": {
			Summary:      "Versatile aligner for PacBio HiFi, Oxford Nanopore long reads, and assemblies.",
			Source:       "https://github.com/lh3/minimap2",
			Organization: "Heng Li (Dana-Farber Cancer Institute / Harvard Medical School)",
			License:      "MIT (permissive open source; free for personal, academic, and commercial use).",
		},
		"bonefish": {
			Summary:      "Open-source, Rust-based long-read sequence aligner designed as a fast, drop-in replacement for minimap2.",
			Source:       "https://github.com/DylanCosto/bonefish",
			Organization: "Dylan Costo",
			License:      "MIT (permissive open source; free for personal, academic, and commercial use).",
		},
		"pbmm2": {
			Summary:      "PacBio minimap2 front-end tuned for HiFi/CCS and CLR long reads.",
			Source:       "https://github.com/PacificBiosciences/pbmm2",
			Organization: "Pacific Biosciences (PacBio)",
			License:      "BSD-3-Clause-Clear (permissive open source with no implicit patent grant).",
		},
		"pbsv": {
			Summary:      "PacBio structural variant caller for HiFi/CLR alignments.",
			Source:       "https://github.com/PacificBiosciences/pbsv",
			Organization: "Pacific Biosciences (PacBio)",
			License:      "BSD-3-Clause-Clear (permissive open source with no implicit patent grant).",
		},
		"sniffles": {
			Summary:      "Fast structural variant caller (Sniffles2) for long-read alignments.",
			Source:       "https://github.com/fritzsedlazeck/Sniffles",
			Organization: "Fritz Sedlazeck Lab (Baylor College of Medicine)",
			License:      "MIT (permissive open source; free for personal, academic, and commercial use).",
		},
		"sambamba": {
			Summary:      "Multi-threaded tool for sorting, indexing, and marking duplicates in BAM files.",
			Source:       "https://lomereiter.github.io/sambamba/",
			Organization: "Artem Tarasov & Pjotr Prins (BioD / Sambamba contributors)",
			License:      "GPL-2.0+ (open source; free to use; redistributed modifications must stay GPL-2.0+).",
		},
		"samblaster": {
			Summary:      "Streams paired-end SAM alignments to mark duplicates and extract split/discordant reads.",
			Source:       "https://github.com/GregoryFaust/samblaster",
			Organization: "Gregory Faust & Ira Hall Lab (University of Virginia / WashU)",
			License:      "MIT (permissive open source; free for personal, academic, and commercial use).",
		},
		"fastp": {
			Summary:      "All-in-one FASTQ preprocessor for adapter trimming, quality filtering, and QC reports.",
			Source:       "https://github.com/OpenGene/fastp",
			Organization: "OpenGene (Shifu Chen et al.)",
			License:      "MIT (permissive open source; free for personal, academic, and commercial use).",
		},
		"fastqc": {
			Summary:      "Per-base quality control report generator for raw FASTQ sequencing reads.",
			Source:       "https://www.bioinformatics.babraham.ac.uk/projects/fastqc/",
			Organization: "Babraham Bioinformatics (Babraham Institute)",
			License:      "GPL-3.0 (open source; free to use; redistributed modifications must stay GPL-3.0).",
		},
		"multiqc": {
			Summary:      "Aggregates QC metrics and plots from multiple bioinformatics tools into one HTML report.",
			Source:       "https://multiqc.info/",
			Organization: "Seqera Labs / Phil Ewels & MultiQC contributors",
			License:      "GPL-3.0 (open source; free to use; redistributed modifications must stay GPL-3.0).",
		},
		"delly": {
			Summary:      "Integrated structural variant caller for paired-end short-read and long-read WGS.",
			Source:       "https://github.com/dellytools/delly",
			Organization: "Tobias Rausch (EMBL)",
			License:      "BSD-3-Clause (permissive open source; free for personal, academic, and commercial use).",
		},
		"freebayes": {
			Summary:      "Bayesian haplotype-based small-variant (SNP/indel) caller.",
			Source:       "https://github.com/freebayes/freebayes",
			Organization: "Erik Garrison & Gabor Marth Lab",
			License:      "MIT (permissive open source; free for personal, academic, and commercial use).",
		},
		"vep": {
			Summary:      "Ensembl Variant Effect Predictor (Perl) for transcript consequence annotation.",
			Source:       "https://www.ensembl.org/info/docs/tools/vep/",
			Organization: "EMBL-EBI / Ensembl",
			License:      "Apache-2.0 (permissive open source; free for personal, academic, and commercial use).",
		},
		"vep-rs":            withSummary("Fast Rust reimplementation of Ensembl VEP supporting GRCh37, GRCh38, and T2T-CHM13.", provVepRS),
		"vep-cache-builder": withSummary("Builds local offline transcript caches for vep-rs from Ensembl release files.", provVepRS),
		"fastvep": {
			Summary:      "High-speed Rust variant annotation and research ACMG/AMP classification engine.",
			Source:       "https://github.com/Huang-lab/fastVEP",
			Organization: "Huang Lab",
			License:      "Apache-2.0 (permissive open source; free for personal, academic, and commercial use).",
		},
		"gatk": {
			Summary:      "Genome Analysis Toolkit (GATK4) for HaplotypeCaller variant calling and BAM/VCF utilities.",
			Source:       "https://gatk.broadinstitute.org/",
			Organization: "Broad Institute of MIT and Harvard",
			License:      "BSD-3-Clause (permissive open source; free for personal, academic, and commercial use).",
		},
		"run_deepvariant":  withSummary("Deep-learning small-variant caller (DeepVariant) for short and long reads.", provDeepVariant),
		"wgse-deepvariant": withSummary("Native (Docker-free) build of Google DeepVariant for Apple Silicon and Linux.", provDeepVariant),
		"run_clair3.sh": {
			Summary:      "Fast deep-learning germline small-variant caller for Nanopore, PacBio HiFi, and Illumina reads.",
			Source:       "https://github.com/HKU-BAL/Clair3",
			Organization: "Luo Lab, The University of Hong Kong (HKU-BAL)",
			License:      "BSD-3-Clause (permissive open source; free for personal, academic, and commercial use).",
		},
		"modkit": {
			Summary:      "Oxford Nanopore toolkit for summarizing and converting base-modification (5mC/5hmC) calls.",
			Source:       "https://github.com/nanoporetech/modkit",
			Organization: "Oxford Nanopore Technologies (ONT)",
			License:      "Oxford Nanopore Technologies PLC Public License v1.0 (source-available; check ONT terms for commercial/redistribution limits).",
		},
		"verifybamid2": {
			Summary:      "Estimates DNA sample contamination and ancestry PCs directly from BAM/CRAM alignments.",
			Source:       "https://github.com/Griffan/VerifyBamID",
			Organization: "Hyun Min Kang Lab (University of Michigan)",
			License:      "MIT (permissive open source; free for personal, academic, and commercial use).",
		},
		"somalier": {
			Summary:      "Fast sample-swap, relatedness, sex, and ancestry check across BAM/CRAM/VCF files.",
			Source:       "https://github.com/brentp/somalier",
			Organization: "Brent Pedersen / Aaron Quinlan Lab (University of Utah)",
			License:      "MIT (permissive open source; free for personal, academic, and commercial use).",
		},
		"plink2": {
			Summary:      "PLINK 2.0 genome-wide association and polygenic score (PGS) calculation toolkit.",
			Source:       "https://www.cog-genomics.org/plink/2.0/",
			Organization: "Christopher Chang & Shaun Purcell (COG Genomics)",
			License:      "GPL-3.0 (open source; free to use; redistributed modifications must stay GPL-3.0).",
		},
		"whatshap": {
			Summary:      "Read-backed haplotype phasing and haplotagging for long and short reads.",
			Source:       "https://whatshap.readthedocs.io/",
			Organization: "Tobias Marschall & Alexander Schönhuth groups",
			License:      "MIT (permissive open source; free for personal, academic, and commercial use).",
		},
		"longphase": {
			Summary:      "Ultra-fast long-read phasing for SNPs, indels, structural variants, and methylation.",
			Source:       "https://github.com/twolinin/longphase",
			Organization: "Yao-Ting Huang Lab (National Chung Cheng University)",
			License:      "GPL-3.0 (open source; free to use; redistributed modifications must stay GPL-3.0).",
		},
		"GLIMPSE2_phase":           withSummary("GLIMPSE2 low-coverage whole-genome imputation and phasing engine.", provGlimpse2),
		"GLIMPSE2_ligate":          withSummary("GLIMPSE2 utility that ligates imputed chromosome chunks into whole-chromosome VCFs.", provGlimpse2),
		"GLIMPSE2_chunk":           withSummary("GLIMPSE2 utility that partitions chromosomes into imputation windows.", provGlimpse2),
		"GLIMPSE2_split_reference": withSummary("GLIMPSE2 utility that converts reference panels into compact binary chunks.", provGlimpse2),
		"curl": {
			Summary:      "Command-line HTTP/HTTPS/FTP transfer tool used for resumable downloads.",
			Source:       "https://curl.se/",
			Organization: "Daniel Stenberg & the curl Project",
			License:      "curl License (MIT-style permissive open source; free for any use).",
		},
		"java":   withSummary("Default OpenJDK Java runtime used by Haplogrep3, Haplocheck, GATK, and FastQC.", provOpenJDK),
		"java17": withSummary("OpenJDK 17 runtime required by DISCVRSeq VariantQC (GATK4-based JAR).", provOpenJDK),
		"haplogrep3": {
			Summary:      "Mitochondrial DNA (mtDNA) haplogroup classification engine.",
			Source:       "https://haplogrep.i-med.ac.at/ (https://github.com/genepi/haplogrep3)",
			Organization: "Institute of Genetic Epidemiology, Medical University of Innsbruck",
			License:      "MIT (permissive open source; free for personal, academic, and commercial use).",
		},
		"haplocheck": {
			Summary:      "Detects mitochondrial DNA contamination and heteroplasmy from BAM/VCF files.",
			Source:       "https://github.com/genepi/haplocheck",
			Organization: "Institute of Genetic Epidemiology, Medical University of Innsbruck",
			License:      "MIT (permissive open source; free for personal, academic, and commercial use).",
		},
		"pharmcat_python": {
			Summary:      "PharmCAT pharmacogenomics allele caller and guideline report generator.",
			Source:       "https://pharmcat.org/ (https://github.com/PharmGKB/PharmCAT)",
			Organization: "PharmGKB / ClinPGx & University of Pennsylvania",
			License:      "MPL-2.0 (weak copyleft open source; free to use; modified MPL source files must stay MPL-2.0).",
		},
		"cyrius":        withSummaryAndSource("CYP2D6 star-allele and copy-number caller for short-read WGS.", "https://github.com/Illumina/Cyrius", provIlluminaPolyform),
		"smn_caller.py": withSummaryAndSource("SMN1/SMN2 copy-number and spinal muscular atrophy carrier caller.", "https://github.com/Illumina/SMNCopyNumberCaller", provIlluminaPolyform),
		"run-t1k": {
			Summary:      "Fast HLA and KIR genotyping from short-read or long-read WGS/RNA-seq.",
			Source:       "https://github.com/mourisl/T1K",
			Organization: "Li Song (Dartmouth College / Dana-Farber Cancer Institute)",
			License:      "MIT (permissive open source; free for personal, academic, and commercial use).",
		},
		"ExpansionHunter": withSummaryAndSource("Short tandem repeat (STR) expansion caller for short-read WGS.", "https://github.com/Illumina/ExpansionHunter", provIlluminaPolyform),
		"LongTR": {
			Summary:      "Tandem repeat (TR) genotyper for PacBio HiFi and Oxford Nanopore long reads.",
			Source:       "https://github.com/gymrek-lab/LongTR",
			Organization: "Gymrek Lab (UC San Diego)",
			License:      "GPL-2.0 (open source; free to use; redistributed modifications must stay GPL-2.0).",
		},
		"strkit": {
			Summary:      "Short tandem repeat genotyper with read-level support for long reads.",
			Source:       "https://github.com/davidlougheed/strkit",
			Organization: "David Lougheed (McGill University / C3G)",
			License:      "GPL-3.0 (open source; free to use; redistributed modifications must stay GPL-3.0).",
		},
		"dorado": {
			Summary:      "Oxford Nanopore high-performance POD5 basecaller and modified-base caller.",
			Source:       "https://github.com/nanoporetech/dorado",
			Organization: "Oxford Nanopore Technologies (ONT)",
			License:      "Oxford Nanopore Technologies PLC. Public License Version 2.0 (research use only, with data from Oxford Nanopore devices).",
		},
		"discvrseq": {
			Summary:      "DISCVRSeq GATK4 toolkit providing VariantQC HTML reports for single or multi-VCF QC.",
			Source:       "https://github.com/BimberLab/DISCVRSeq",
			Organization: "Bimber Lab (Oregon Health & Science University)",
			License:      "Apache-2.0 (permissive open source; free for personal, academic, and commercial use).",
		},
		"granite": {
			Summary:      "Granite VCF quality-control (qcVCF) and manipulation suite for single-sample and family VCFs.",
			Source:       "https://github.com/dbmi-bgm/granite",
			Organization: "Department of Biomedical Informatics (DBMI), Harvard Medical School",
			License:      "MIT (permissive open source; free for personal, academic, and commercial use).",
		},
		"cnvpytor": {
			Summary:      "Read-depth copy-number variant (CNV) caller for short-read WGS BAM/CRAM files, detecting large deletions and duplications.",
			Source:       "https://github.com/abyzovlab/CNVpytor",
			Organization: "Abyzov Lab (Mayo Clinic)",
			License:      "MIT (permissive open source; free for personal, academic, and commercial use).",
		},
		"spectre": {
			Summary:      "Long-read copy-number variant (CNV) caller using binned read-depth coverage from mosdepth for PacBio and Nanopore genomes.",
			Source:       "https://github.com/fritzsedlazeck/Spectre",
			Organization: "Sedlazeck Lab (Baylor College of Medicine)",
			License:      "MIT (permissive open source; free for personal, academic, and commercial use).",
		},
		"mosdepth": {
			Summary:      "Fast read-depth coverage calculator for BAM/CRAM alignments, generating binned depth tracks used by long-read CNV calling (Spectre).",
			Source:       "https://github.com/brentp/mosdepth",
			Organization: "Brent Pedersen (Quinlan Lab, University of Utah)",
			License:      "MIT (permissive open source; free for personal, academic, and commercial use).",
		},
		"rgatk": {
			Summary:      "Fast, Java-free Rust replacement for GATK/Picard (MarkDuplicates, HaplotypeCaller, GenotypeGVCFs) used for alignment and short-read variant calling.",
			Source:       "https://github.com/teepean/rgatk",
			Organization: "teepean",
			License:      "GPL-3.0-or-later (open source; free to use; redistributed modifications must stay GPL-3.0).",
		},
		"paraphase": {
			Summary:      "PacBio HiFi haplotype-based caller for medically relevant segmental duplications and paralogous genes (e.g., SMN1/SMN2, CYP2D6, PMS2).",
			Source:       "https://github.com/PacificBiosciences/paraphase",
			Organization: "Pacific Biosciences (PacBio)",
			License:      "BSD-3-Clause-Clear (permissive open source with no implicit patent grant).",
		},
	}

	toolDisplayNames = map[string]string{
		"wgse-deepvariant": "deepvariant-WGSE",
		"run_deepvariant":  "deepvariant",
	}

	cmdTokenRe   = regexp.MustCompile(`"([^"]*)"|'([^']*)'|(\S+)`)
	pixiPrefixRe = regexp.MustCompile(`(?i)^pixi(?:\.exe)?\s`)
	pixiEnvsRe   = regexp.MustCompile(`(?i)^(.+?[\\/]\.pixi[\\/]envs)(?:[\\/]|$)`)
)

func withSummary(summary string, base Provenance) Provenance {
	base.Summary = summary
	return base
}

func withSummaryAndSource(summary, source string, base Provenance) Provenance {
	base.Summary = summary
	base.Source = source
	return base
}

func lookupToolProvenance(name, group string) Provenance {
	if meta, ok := toolProvenanceMap[name]; ok {
		return meta
	}
	if group == "" {
		group = "optional"
	}
	return Provenance{
		Summary:      fmt.Sprintf("External bioinformatics tool (%s).", group),
		Source:       "https://github.com/WGSExtract/wgsextract-cli",
		Organization: "External / Bioconda package",
		License:      "See the upstream package documentation for license terms.",
	}
}

// ToolsProvenance maps a list of tool names to `{ tools: { <name>: Provenance } }`,
// matching provenance() in gui/examples/WGSExtract/transforms/tools.mjs.
func ToolsProvenance(toolNames []string) map[string]any {
	out := make(map[string]any, len(toolNames))
	for _, name := range toolNames {
		out[name] = lookupToolProvenance(name, "")
	}
	return map[string]any{"tools": out}
}

func toolTooltip(tool map[string]any) string {
	meta := lookupToolProvenance(asString(tool["name"]), asString(tool["group"]))
	if p := asString(tool["path"]); p != "" {
		return FormatProvenanceTooltip(meta, ExtraField{Label: "Installed path", Value: p})
	}
	return FormatProvenanceTooltip(meta)
}

func toolDisplayName(tool map[string]any) string {
	name := asScalarString(tool["name"])
	if label, ok := toolDisplayNames[name]; ok {
		return label
	}
	return name
}

func isToolPreinstalled(tool map[string]any) bool {
	if asString(tool["group"]) == "mandatory" {
		return false
	}
	if tool["preinstalled"] == true {
		return true
	}
	return asString(tool["status"]) == "installed" && !isTruthy(tool["can_uninstall"])
}

func toolGroupRank(tool map[string]any) int {
	if asString(tool["name"]) == "WGSExtract-cli" {
		return 0
	}
	if asString(tool["group"]) == "mandatory" {
		return 1
	}
	if isToolPreinstalled(tool) {
		return 2
	}
	return 3
}

func toolGroupTag(tool map[string]any) map[string]any {
	group := asString(tool["group"])
	builtIn := ""
	if group == "mandatory" {
		builtIn = "mandatory"
	} else if isToolPreinstalled(tool) {
		builtIn = "pre-installed"
	}
	if builtIn == "" {
		return makeTag(group, group, "secondary")
	}
	style := "secondary"
	if builtIn == "mandatory" {
		style = "primary"
	}
	status := asString(tool["status"])
	id := builtIn
	if status != "installed" {
		id = builtIn + "-" + status
	}
	return makeTag(id, builtIn, style)
}

func toolAction(tool map[string]any) string {
	if isTruthy(tool["can_uninstall"]) {
		return "uninstall"
	}
	if isTruthy(tool["can_install"]) {
		if isTruthy(tool["license_acceptance_required"]) {
			return "install-licensed"
		}
		return "install"
	}
	status := asString(tool["status"])
	if status == "unavailable" {
		return "unavailable"
	}
	if status == "missing" && asString(tool["group"]) == "optional" && asString(tool["note"]) != "" {
		return "manual"
	}
	return ""
}

func toolSource(tool map[string]any) string {
	if env := asString(tool["environment"]); env != "" {
		return env
	}
	if asString(tool["status"]) != "installed" {
		return ""
	}
	rt := asString(tool["runtime"])
	if rt == "pixi" {
		return "default"
	}
	return rt
}

func buildToolRow(tool map[string]any) map[string]any {
	installed := asString(tool["status"]) == "installed"
	label := toolDisplayName(tool)
	name := asScalarString(tool["name"])

	usedBySlice := asSlice(tool["used_by"])
	usedBy := make([]string, 0, len(usedBySlice))
	for _, u := range usedBySlice {
		usedBy = append(usedBy, asScalarString(u))
	}

	envToolsSlice := asSlice(tool["environment_tools"])
	envTools := make([]string, 0, len(envToolsSlice))
	for _, e := range envToolsSlice {
		envTools = append(envTools, asScalarString(e))
	}

	details := asString(tool["note"])
	if installed {
		details = asString(tool["version"])
		if details == "Unknown" || details == "Available" {
			details = ""
		}
	}

	license := asMap(tool["license"])

	return map[string]any{
		"id":      name,
		"title":   label,
		"status":  asString(tool["status"]),
		"tags":    []map[string]any{toolGroupTag(tool)},
		"tooltip": toolTooltip(tool),
		"values": map[string]any{
			"name":             label,
			"tool":             name,
			"usedBy":           strings.Join(usedBy, ","),
			"details":          details,
			"environment":      toolSource(tool),
			"size":             asString(tool["download_size"]),
			"environmentTools": strings.Join(envTools, ", "),
			"action":           toolAction(tool),
			"note":             asString(tool["note"]),
			"license":          asString(license["name"]),
			"licenseTerms":     asString(license["terms"]),
			"licenseUrl":       asString(license["url"]),
		},
	}
}

// ToolsItems maps `wgsextract --json tools list` to Tools table rows and host/storage facts,
// matching items() in gui/examples/WGSExtract/transforms/tools.mjs.
func ToolsItems(doc map[string]any) (map[string]any, error) {
	return ToolsItemsWithStorage(doc, nil)
}

// ToolsItemsWithStorage is ToolsItems with the "Tools storage" fact from toolsStorage
// (nil: ToolsStorage), so a caller can reuse a walk it already made for the same tool list.
func ToolsItemsWithStorage(doc map[string]any, toolsStorage ToolsStorageFunc) (map[string]any, error) {
	toolsList, details, err := toolsListDocument(doc)
	if err != nil {
		return nil, err
	}
	if toolsStorage == nil {
		toolsStorage = ToolsStorage
	}
	facts := ToolsHostFacts(asMap(details["host"]))
	if storage := toolsStorage(toolsList); storage != "" {
		facts = append(facts, map[string]any{"label": "Tools storage", "value": storage})
	}
	sorted := make([]map[string]any, len(toolsList))
	copy(sorted, toolsList)
	sort.SliceStable(sorted, func(i, j int) bool {
		ri, rj := toolGroupRank(sorted[i]), toolGroupRank(sorted[j])
		if ri != rj {
			return ri < rj
		}
		return compareEnBase(toolDisplayName(sorted[i]), toolDisplayName(sorted[j])) < 0
	})
	rows := make([]map[string]any, len(sorted))
	for i, tool := range sorted {
		rows[i] = buildToolRow(tool)
	}
	return map[string]any{"items": rows, "facts": facts}, nil
}

// ToolsListStorage decodes `wgsextract --json tools list` stdout and returns its "Tools storage"
// fact, as the items transform would show it. On an incomplete walk the fact is
// still usable for this response, but must not be cached.
func ToolsListStorage(ctx context.Context, stdout []byte) (string, error) {
	if err := ctx.Err(); err != nil {
		return "", err
	}
	if len(stdout) > MaxTransformInputBytes {
		return "", fmt.Errorf("tools list output exceeds %d byte limit", MaxTransformInputBytes)
	}
	raw, err := decodeBoundedJSON(stdout)
	if err != nil {
		return "", err
	}
	toolsList, _, err := toolsListDocument(asMap(raw))
	if err != nil {
		return "", err
	}
	walk := diskUsageWalk{ctx: ctx}
	value := walk.toolsStorage(toolsList)
	if err := ctx.Err(); err != nil {
		return value, err
	}
	return value, walk.err
}

// CheckToolsList reports whether stdout is a `wgsextract --json tools list` document the
// tools.mjs transforms can read.
func CheckToolsList(stdout []byte) error {
	if len(stdout) > MaxTransformInputBytes {
		return fmt.Errorf("tools list output exceeds %d byte limit", MaxTransformInputBytes)
	}
	raw, err := decodeBoundedJSON(stdout)
	if err != nil {
		return err
	}
	_, _, err = toolsListDocument(asMap(raw))
	return err
}

func toolsListDocument(doc map[string]any) ([]map[string]any, map[string]any, error) {
	if doc == nil {
		return nil, nil, errors.New("wgsextract tools list printed no tool list.")
	}
	details := asMap(doc["details"])
	rawTools, ok := details["tools"].([]any)
	if details == nil || !ok {
		return nil, nil, errors.New("wgsextract tools list printed no tool list.")
	}
	toolsList := make([]map[string]any, 0, len(rawTools))
	for _, item := range rawTools {
		if m := asMap(item); m != nil {
			toolsList = append(toolsList, m)
		}
	}
	return toolsList, details, nil
}

// ToolsToolStatus maps `wgsextract --json tools list` to `{ tools: { <name>: { status, canInstall, note } } }`,
// matching toolStatus() in gui/examples/WGSExtract/transforms/tools.mjs.
func ToolsToolStatus(doc map[string]any) (map[string]any, error) {
	if doc == nil {
		return nil, errors.New("wgsextract tools list printed no tool list.")
	}
	details := asMap(doc["details"])
	rawTools, ok := details["tools"].([]any)
	if details == nil || !ok {
		return nil, errors.New("wgsextract tools list printed no tool list.")
	}
	status := make(map[string]any, len(rawTools))
	for _, item := range rawTools {
		tool := asMap(item)
		if tool == nil {
			continue
		}
		st := asString(tool["status"])
		if st == "" {
			st = "missing"
		}
		status[asScalarString(tool["name"])] = map[string]any{
			"status":     st,
			"canInstall": tool["can_install"] == true,
			"note":       asString(tool["note"]),
		}
	}
	return map[string]any{"tools": status}, nil
}

// ToolsHostFacts formats host OS/CPU/memory/disk facts from `tools list`,
// matching hostFacts() in gui/examples/WGSExtract/transforms/tools.mjs.
func ToolsHostFacts(host map[string]any) []map[string]any {
	if host == nil {
		return []map[string]any{}
	}
	coreParts := make([]string, 0, 2)
	if isTruthy(host["cpu_cores"]) {
		coreParts = append(coreParts, asScalarString(host["cpu_cores"])+" cores")
	}
	if isTruthy(host["cpu_threads"]) {
		coreParts = append(coreParts, asScalarString(host["cpu_threads"])+" threads")
	}
	memStr := ""
	if isTruthy(host["memory_total"]) {
		memStr = fmt.Sprintf("%s total, %s available", formatHostBytes(asFloat64(host["memory_total"])), formatHostBytes(asFloat64(host["memory_available"])))
	}
	diskParts := make([]string, 0)
	for _, rawDisk := range asSlice(host["disks"]) {
		disk := asMap(rawDisk)
		if disk == nil {
			continue
		}
		usedFor := make([]string, 0)
		for _, u := range asSlice(disk["used_for"]) {
			usedFor = append(usedFor, asScalarString(u))
		}
		diskParts = append(diskParts, fmt.Sprintf("%s of %s (%s)",
			formatHostBytes(asFloat64(disk["free"])),
			formatHostBytes(asFloat64(disk["total"])),
			strings.Join(usedFor, ", "),
		))
	}
	pairs := []struct {
		label string
		value string
	}{
		{"Operating system", asScalarString(host["os"])},
		{"Architecture", asScalarString(host["architecture"])},
		{"CPU", strings.Join(coreParts, ", ")},
		{"Memory", memStr},
		{"Free disk", strings.Join(diskParts, "; ")},
	}
	facts := make([]map[string]any, 0, len(pairs))
	for _, p := range pairs {
		if p.value != "" {
			facts = append(facts, map[string]any{"label": p.label, "value": p.value})
		}
	}
	return facts
}

func formatHostBytes(count float64) string {
	const (
		gib = 1024.0 * 1024.0 * 1024.0
		tib = 1024.0 * 1024.0 * 1024.0 * 1024.0
	)
	if count/tib >= 1 {
		return formatFixed(count/tib, 2) + " TiB"
	}
	return formatFixed(count/gib, 1) + " GiB"
}

func unquoteToken(value string) string {
	trimmed := strings.TrimSpace(value)
	if len(trimmed) >= 2 && ((trimmed[0] == '"' && trimmed[len(trimmed)-1] == '"') || (trimmed[0] == '\'' && trimmed[len(trimmed)-1] == '\'')) {
		return trimmed[1 : len(trimmed)-1]
	}
	return trimmed
}

func splitCommandTokens(command string) []string {
	matches := cmdTokenRe.FindAllStringSubmatch(command, -1)
	tokens := make([]string, 0, len(matches))
	for _, m := range matches {
		switch {
		case m[1] != "":
			tokens = append(tokens, m[1])
		case m[2] != "":
			tokens = append(tokens, m[2])
		default:
			tokens = append(tokens, m[3])
		}
	}
	return tokens
}

func isInsideJartools(filePath string) bool {
	resolved, err := filepath.Abs(filePath)
	if err != nil {
		resolved = filePath
	}
	for _, seg := range fileSplitRe.Split(resolved, -1) {
		if strings.EqualFold(seg, "jartools") {
			return true
		}
	}
	return false
}

// ToolsStorage sums the disk space of the installed tools' Pixi environments and jar folders,
// walking them recursively, and formats it as the Tools table's "Tools storage" fact ("" for none).
func ToolsStorage(tools []map[string]any) string {
	walk := diskUsageWalk{ctx: context.Background()}
	return walk.toolsStorage(tools)
}

func (w *diskUsageWalk) toolsStorage(tools []map[string]any) string {
	// The catalog names possible environments even for missing or externally
	// installed tools. Only expect a directory when a tool points into it.
	type envRoot struct{ path, required string }
	rawEnvRoots := make([]envRoot, 0, 2)
	toolEnvs := map[string]struct{}{"default": {}}
	rawJarTargets := make([]string, 0, 4)

	if appDir := strings.TrimSpace(os.Getenv("WGSEXTRACT_APP_DIR")); appDir != "" && !isUnsafeFSPath(appDir) {
		if abs, err := filepath.Abs(filepath.Join(appDir, ".pixi", "envs")); err == nil {
			rawEnvRoots = append(rawEnvRoots, envRoot{path: abs})
		}
	}

	for _, tool := range tools {
		if w.ctx.Err() != nil {
			return ""
		}
		env := asString(tool["environment"])
		if env != "" && env != "jartools" {
			toolEnvs[env] = struct{}{}
		}
		toolPath := strings.TrimSpace(asString(tool["path"]))
		if toolPath == "" {
			continue
		}
		tokens := splitCommandTokens(toolPath)
		manifestIdx := -1
		for i, tok := range tokens {
			if tok == "--manifest-path" {
				manifestIdx = i
				break
			}
		}
		if manifestIdx >= 0 && manifestIdx+1 < len(tokens) && tokens[manifestIdx+1] != "" {
			mp := unquoteToken(tokens[manifestIdx+1])
			if !isUnsafeFSPath(mp) {
				if abs, err := filepath.Abs(filepath.Join(filepath.Dir(mp), ".pixi", "envs")); err == nil {
					rawEnvRoots = append(rawEnvRoots, envRoot{path: abs, required: env})
				}
			}
		} else {
			candidates := []string{toolPath}
			if pixiPrefixRe.MatchString(toolPath) {
				candidates = tokens
			}
			for _, candidate := range candidates {
				cleaned := unquoteToken(candidate)
				if m := pixiEnvsRe.FindStringSubmatch(cleaned); len(m) > 1 && !isUnsafeFSPath(m[1]) {
					if abs, err := filepath.Abs(m[1]); err == nil {
						name, _, _ := strings.Cut(filepath.ToSlash(cleaned[len(m[0]):]), "/")
						rawEnvRoots = append(rawEnvRoots, envRoot{path: abs, required: name})
					}
				}
			}
		}

		if env == "jartools" {
			jarIdx := -1
			for i, tok := range tokens {
				if tok == "-jar" {
					jarIdx = i
					break
				}
			}
			if jarIdx >= 0 && jarIdx+1 < len(tokens) && tokens[jarIdx+1] != "" {
				jp := unquoteToken(tokens[jarIdx+1])
				if !isUnsafeFSPath(jp) {
					if abs, err := filepath.Abs(jp); err == nil {
						rawJarTargets = append(rawJarTargets, abs)
					}
				}
			} else {
				executable := unquoteToken(toolPath)
				if !isUnsafeFSPath(executable) && isInsideJartools(executable) {
					parentDir := filepath.Dir(executable)
					parentName := strings.ToLower(filepath.Base(parentDir))
					var target string
					switch parentName {
					case "bin":
						target = filepath.Dir(parentDir)
					case "jartools":
						target = executable
					default:
						target = parentDir
					}
					if abs, err := filepath.Abs(target); err == nil {
						rawJarTargets = append(rawJarTargets, abs)
					}
				}
			}
		}
	}

	requiredEnvs := make(map[string]bool)
	envRoots := make(map[string]string, len(rawEnvRoots))
	envRootOrder := make([]string, 0, len(rawEnvRoots))
	for _, candidate := range rawEnvRoots {
		if w.ctx.Err() != nil {
			return ""
		}
		canon := CanonicalPath(candidate.path)
		if canon == "" {
			w.failed(os.ErrInvalid)
			continue
		}
		if candidate.required != "" {
			requiredEnvs[PathKey(filepath.Join(canon, candidate.required))] = true
		}
		key := PathKey(canon)
		if _, exists := envRoots[key]; !exists {
			envRootOrder = append(envRootOrder, key)
		}
		envRoots[key] = canon
	}

	uniqueJars := make(map[string]string, len(rawJarTargets))
	jarOrder := make([]string, 0, len(rawJarTargets))
	for _, candidate := range rawJarTargets {
		if w.ctx.Err() != nil {
			return ""
		}
		canon := CanonicalPath(candidate)
		if canon == "" {
			w.failed(os.ErrInvalid)
			continue
		}
		key := PathKey(canon)
		if _, exists := uniqueJars[key]; !exists {
			jarOrder = append(jarOrder, key)
		}
		uniqueJars[key] = canon
	}

	jarList := make([]string, 0, len(jarOrder))
	for _, k := range jarOrder {
		jarList = append(jarList, uniqueJars[k])
	}
	topJarTargets := make([]string, 0, len(jarList))
	for _, target := range jarList {
		if w.ctx.Err() != nil {
			return ""
		}
		nested := false
		for _, other := range jarList {
			if other != target && PathContains(other, target) {
				nested = true
				break
			}
		}
		if !nested {
			topJarTargets = append(topJarTargets, target)
		}
	}

	opts := &DiskUsageOptions{SeenInodes: make(map[string]struct{})}
	var defaultBytes, optionalBytes int64
	sortedEnvs := make([]string, 0, len(toolEnvs))
	for env := range toolEnvs {
		if env != "default" {
			sortedEnvs = append(sortedEnvs, env)
		}
	}
	sort.Strings(sortedEnvs)

	envBytes := func(path string) int64 {
		return w.directoryBytes(path, opts, !requiredEnvs[PathKey(path)])
	}
	for _, key := range envRootOrder {
		if w.ctx.Err() != nil {
			break
		}
		envsRoot := envRoots[key]
		defaultBytes += envBytes(filepath.Join(envsRoot, "default"))
		for _, env := range sortedEnvs {
			optionalBytes += envBytes(filepath.Join(envsRoot, env))
		}
	}
	for _, target := range topJarTargets {
		optionalBytes += w.directoryBytes(target, opts, false)
	}

	total := defaultBytes + optionalBytes
	if total <= 0 {
		return ""
	}
	formattedTotal := FormatDiskBytes(float64(total), false)
	if defaultBytes > 0 && optionalBytes > 0 {
		return fmt.Sprintf("%s (default: %s, optional: %s)",
			formattedTotal,
			FormatDiskBytes(float64(defaultBytes), false),
			FormatDiskBytes(float64(optionalBytes), false),
		)
	}
	return formattedTotal
}
