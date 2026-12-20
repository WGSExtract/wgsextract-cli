---
output: 'workflows.html'
title: 'Workflows | WGS Extract CLI'
description: 'Common WGS Extract workflows for ancestry, SNP chip simulation, variant calling, extraction, references, and storage.'
eyebrow: 'Goal-oriented recipes'
heading: 'Start with what you want to produce.'
lede: 'Whole genome workflows are easier when you choose the output first: an uploadable microarray / SNP chip file, a smaller Y/MT extract, a VCF, a storage-friendly CRAM, or a full FASTQ-to-BAM alignment. Examples write plain `wgsextract`; see [Running the CLI](install.html#running) for your launcher.'
toc: 'Report & workflow|report; Ancestry & imputation|ancestry; Microarray / SNP chip|microarray; Y/MT|ymt; Variants|variants; FASTQ|fastq; Storage|storage'
footer_title: 'WGS Extract Workflows'
footer_text: 'Goal-oriented genome recipes.'
footer_link_text: 'Next: WGS guide'
footer_link_href: 'wgs-guide.html'
---

::: section id=report
::: split
::: block
{{ kicker-p: End-to-end analysis }}
## Check prerequisites, run a workflow, and build a personal report
{{ lede: Start by inspecting your file and asking `tools needs` what references or optional tools are missing. Use `workflow run` to run repeatable multi-step analyses and `report make` to compile a local HTML/JSON personal report from the results. }}

`tools needs` inspects a command line without running it and prints the exact `wgsextract ref get`, `data get`, or `tools install` lines for anything missing (add `--check` in scripts to exit 3 when anything is missing). `tools ready` confirms offline readiness before starting a long job.

Use `library` to register your sample folders so later commands can select a genome by name (`--genome`), or run `library examples` to install a small public test genome before touching real files.
For a CRAM, replace `/path/to/matching.fa` with the exact reference FASTA
used to create your file.
:::

::: code-panel title=workflow-report.sh subtitle="start here"
```
# 1. Inspect the file and check what your command needs
wgsextract inspect --input sample.cram --detailed --ref /path/to/matching.fa
wgsextract tools needs -- workflow run --input sample.cram --outdir out/sample
wgsextract tools ready -- workflow run --input sample.cram --outdir out/sample

# 2. Run the resumable multi-step workflow and build a local personal report
wgsextract workflow run --input sample.cram --outdir out/sample
wgsextract report make --input sample.cram --outdir out/sample

# 3. Manage saved genomes or try the public example genome
wgsextract library list
wgsextract library examples --test-genome --install
```
:::
:::
:::

::: section id=ancestry
::: split
::: block
{{ kicker-p: Ancestry, relatives & low-pass data }}
## Ancestral Roots (Admixture), relatedness, and genotype imputation
{{ lede: Estimate continental and regional Ancestral Roots (Admixture) from WGS or microarray files, check sex and family relationships with `ancestry relate`, and impute low-pass WGS or consumer microarray raw-data files against the GRCh38 1000 Genomes 30x panel with `call impute`. }}

`ancestry admixture` projects your genome onto the pinned HGDP+1KG reference (`data get ancestry` or `--download` once) and reports your Ancestral Roots (Admixture) mixture locally without uploading genotypes. `ancestry relate` uses somalier (`data get somalier`) to verify sex and estimate relatedness reliably out to about third-degree relatives.

`call impute` accepts low-coverage BAM/CRAM reads (`--input`, GLIMPSE2), a genotype-only VCF (`--vcf-input`, Beagle 5), or a consumer microarray raw-data file (`--raw-input`, automatically lifted to GRCh38, conformed to the panel, and imputed with Beagle 5). Imputed genotypes are clearly marked `INFO/IMP` and low-confidence calls are filtered `ImpLowConf`.
:::

::: code-panel title=ancestry-impute.sh subtitle="local ancestry and imputation"
```
# Ancestral Roots (Admixture)
wgsextract data get ancestry
wgsextract ancestry admixture --input sample.cram --outdir out/ancestry

# Sex, relatedness and continental group (somalier)
wgsextract data get somalier
wgsextract ancestry relate sample.cram relative.cram --outdir out/relate

# Impute low-pass reads (GLIMPSE2) or a microarray raw-data file (Beagle 5)
wgsextract data get imputation --chromosomes chr20
wgsextract call impute --input lowpass.cram --chromosomes chr20 --outdir out/impute
wgsextract call impute --raw-input 23andme_raw.txt --chromosomes chr20 --outdir out/impute-raw
```
:::
:::
:::

::: section id=microarray
::: split
::: block
{{ kicker-p: Ancestry uploads }}
## Simulate microarray / SNP chip files
{{ lede: Use this when you have WGS data but need a raw-data style file for services expecting 23andMe, AncestryDNA, FTDNA, MyHeritage, CombinedKit files for GEDmatch, or research panels. These files are also commonly called SNP chip files because they represent selected single-marker sites. }}

A microarray or SNP chip file is not a complete genome. It is a compact table of markers that a downstream service knows how to read. WGS Extract builds these files by looking up target positions in your aligned WGS data and writing the requested vendor-style format.

See the [microarray guide](https://github.com/WGSExtract/wgsextract-cli/blob/main/docs/microarray.md){.inline-link} for quality gates, coordinate projection, output reuse and vendor identity/strand policies.

Start with one target format and a small region if you are checking plumbing. Every run writes the CombinedKit file (all chips' markers); `--formats all` writes only that, and a comma-separated list adds vendor files. If a target site has too little coverage or ambiguous data, the simulated result may be missing or no-called depending on the format and command behavior.

Each output gets an `.inputs.json` file beside it recording what made it: the input and reference files, the formats and every option that changes genotypes. Running the same command again reuses outputs whose inputs are unchanged. A changed input, reference or option regenerates them. Adding a format generates only that format, from the kept CombinedKit file.

Consumer exports use hg19 coordinates. hg38 input needs the liftover chain from `data get bootstrap`; the command fails early if it is missing. Native CHM13v2 input can also project to GRCh37/rCRS exports, but only with the exact **original chrM, masked-Y** analysis reference and required installed assets. Other CHM13 variants are rejected; ambiguous mappings stay no-calls. See [CHM13 requirements](https://github.com/WGSExtract/wgsextract-cli/blob/main/docs/microarray-chm13.md){.inline-link}.

Haploid calls follow vendor conventions: 23andMe and SelfDecode write chrY, chrM, and male non-PAR chrX as one letter (`A`), Genera only chrY and chrM; the other formats double them (`AA`). Heterozygous calls are alphabetical. Chip variants are named by letter (`ancestry_v2ab`, `ancestry_v2cd`, `ancestry_v2e`, `ftdna_v4`, `myheritage_v3`), merging similar minor variants; FTDNA's separate Y files (`ftdna_v2y`, `ftdna_v3y`, `ftdna_v4y`) keep their GRCh38 positions. Older date- or size-named IDs still work. Optional quality thresholds, `--strand-ambiguous no-call`, `--resolve-rsids` and `--call-reasons` add conservative filtering and diagnostics without changing defaults. Calls are written on the GRCh37 forward strand; `--quirks vendor` instead writes the markers a template's vendor revision is publicly known to have reported on the reverse strand that way.

AADR 1240K, HO and 1240K+HO research panels write both PLINK and EIGENSTRAT files. The opt-in `aadr_2m` panel needs an explicit `data get aadr --ref LIBRARY` first; it is not included in `all`, requires an installed forward chain for hg38, and does not support CHM13/T2T. See [AADR coordinates and allele conventions](https://github.com/WGSExtract/wgsextract-cli/blob/main/docs/aadr.md){.inline-link}.

Insertion/deletion probes are opt-in with `--indel-manifest FORMAT=PATH`, using an applicable, sequence-defined manufacturer manifest. Unsupported probes or missing evidence stay no-calls; this is not unrestricted indel discovery. See [manifest requirements](https://github.com/WGSExtract/wgsextract-cli/blob/main/docs/microarray-indels.md){.inline-link}.
:::

::: code-panel title=microarray-snp-chip.sh subtitle="common formats"
```
wgsextract --input sample.bam microarray make --formats all
wgsextract --input sample.bam microarray make --formats 23andme_v5
wgsextract --input sample.bam microarray make --formats 23andme_v5,ancestry_v2cd,ftdna_v3
wgsextract --input sample.bam microarray make --formats aadr_1240k,aadr_ho
```
:::
:::
:::

::: section id=ymt
::: wrap
::: section-head
## Extract mitochondrial and Y-DNA data
These outputs are much smaller than a whole genome and are useful for haplogroup tools, genealogy services, and quick validation.
:::

Mitochondrial DNA and Y-DNA workflows are common first checks because they are smaller than autosomal whole-genome jobs. They can confirm that the file is readable, that chromosome naming matches expectations, and that the output directory is configured correctly.

Chromosome naming matters here. Some files use `chrM` and `chrY`; others use `MT` and `Y`. If a command cannot find a region, inspect the alignment header or run `inspect` before assuming the data is absent.

::: grid three
::: card
### mtDNA FASTA
Consensus sequence for mitochondrial analysis.

A mitochondrial FASTA is useful when a downstream tool wants a sequence rather than a variant table. It is a compact output, but the consensus still depends on coverage, read quality, and how heteroplasmy or ambiguous positions are handled.

```
wgsextract --input sample.bam consensus mt
```
:::

::: card
### mtDNA VCF
Mitochondrial variants for Haplogrep-style workflows.

A mitochondrial VCF records differences from the reference. The command finds the mitochondrial contig itself and calls it as haploid.

```
wgsextract --input sample.bam call mt
```
:::

::: card
### Y-DNA BAM / VCF
Paternal-lineage inputs for Y-focused tools and services.

Y-DNA extraction can produce smaller alignment or variant files for lineage tools; Y VCFs are called as haploid. Coverage can vary widely by sample, sex chromosome composition, sequencing method, and aligner behavior, so inspect outputs before treating a missing marker as meaningful.

```
wgsextract --input sample.bam reads extract --region y
wgsextract --input sample.bam call y
wgsextract --input sample.bam lineage y
wgsextract --input sample.bam lineage y-str --panel Y-37
```

Native Yleaf-derived results go to `<outdir>/yleaf/`: prediction TSV, marker tables and `run.json` record the upstream/data tag, build, tree and QC settings. No external Yleaf installation is needed. Missing tables require explicit download permission (`--download` or `allow_reference_downloads` in `config.toml`); downloads use pinned SHA-256 verification and go into the configured reference library. CRAM and variant-only VCF inference require the matching `--ref`; targeted VCF panels should use `--no-ref-inference`. Choose `--tree yfull|ftdna|isogg` (comma-separate several to call them in one run; note that the ISOGG tree has not been updated since 2020); the default `yfull` is a pinned YFull YTree release (14.06.0), whose tree (CC-BY-4.0) and YBrowse-derived marker tables (CC-BY-SA) are separate [data modules](reference.html#licences){.inline-link}, and results and `run.json` record the tree's name, version, date and license. Register your own trees in config.toml `[y_trees.<id>]` tables (local files, or URLs pinned by SHA-256), or pass a one-off `--tree-file` with `--pos-file`; the `y_tree` setting picks the default tree (see the native Yleaf README). A missing or `NA` haplogroup is an error, not a successful prediction. Credits: Yleaf authors at Erasmus MC; Ralf et al., *Mol Biol Evol* (2018), [doi:10.1093/molbev/msy032](https://doi.org/10.1093/molbev/msy032). Use `lineage mt` for the maternal haplogroup with Haplogrep 3 (version 3 or later is required).

`lineage mt` classifies against `--tree phylotree-fu-rcrs` (PhyloTree 17 Forensic Update 1.3, the default), `phylotree-rcrs` (PhyloTree 17.3), `mitotree-rcrs` (Mitotree 2026.05.06) or `yfull-mtree-rcrs` (YFull MTree 1.02.24222); set the default with the `haplogrep_tree` setting. Every run also calls the YFull tree and reports its haplogroup beside the selected trees'. Missing trees require explicit download permission (`--download` or `allow_reference_downloads` in `config.toml`); downloads come from their upstream GitHub releases, with pinned SHA-256 verification of the archive and every file, into `<reference library>/haplogrep3/trees/`. `haplogrep_results.txt` and the result manifest record the tree and the Haplogrep version. `--contamination` also runs haplocheck (Weissensteiner et al., *Genome Research* 2021): from a BAM/CRAM it calls heteroplasmies with mutserve first; a VCF must carry heteroplasmy levels (FORMAT/AF). Its report, `haplocheck_contamination.txt`, gives the contamination status and level, and a `YES` adds an `mt_contamination` warning. Haplogrep 3 and haplocheck are Java tools from Bioconda; native Windows ARM64 runs restricted builds of them that accept VCF and BAM/CRAM input but not FASTA.

`lineage y-str` writes FamilyTreeDNA Y-12 to Y-111, PowerPlex Y23 or Yfiler Plus repeat counts to `<outdir>/ystr/`, including an FTDNA-ordered CSV. Markers that short reads cannot span are reported as no-calls rather than guessed. 99.9% of calls on 30x 1000 Genomes samples match their published PowerPlex Y23 typings.
:::
:::
:::
:::

::: section id=variants
::: wrap
::: section-head
## Call, annotate, and filter variants
VCF workflows produce the file type most downstream variant tools understand. Choose callers based on variant type, sequencing technology, runtime, and accuracy needs.
:::

Variant calling is where small test regions are especially important. A command can be syntactically correct but still fail because the BAM is unsorted, the CRAM cannot find its reference, the contig names do not match, or the caller needs more memory than expected. A fast mitochondrial or small-gene test catches those problems before a whole-genome run consumes hours.

Annotation is a separate step from calling. A caller says what appears to differ from the reference. Annotation adds context such as gene names, transcript consequences, population frequencies, or clinical database matches. Filtering then narrows the result to records that match a quality threshold, region, gene, consequence, or expression.

SNP/indel calling uses per-contig workers when `--threads` is above 1, and their VCF records match a single-stream run's. `--no-parallel` calls in one stream; `--threads 1`, `--region` and unindexed inputs always do.

::: code-panel title=variants.sh subtitle="small first, then full genome"
```
# Fast region test
wgsextract --input sample.bam --ref /refs/hs38.fa call small --region chrM

# Whole-genome small variants
wgsextract --input sample.bam --ref /refs/hs38.fa call small
wgsextract --input sample.bam --ref /refs/hs38.fa call small --variants indel

# Structural variants (Delly; --pacbio uses pbsv or Sniffles)
wgsextract --input sample.bam --ref /refs/hs38.fa call sv

# Annotation and filtering
wgsextract data get vep --assembly GRCh38
wgsextract --input calls.vcf.gz annotate vep
wgsextract annotate chain --vcf-input calls.vcf.gz --annotations clinvar,gnomad,revel
wgsextract data get gene-map
wgsextract vcf filter --vcf-input calls.vcf.gz --gene BRCA1
wgsextract vcf filter --vcf-input calls.vcf.gz --expr 'QUAL>30'

# Pharmacogenomics: CYP2D6 and HLA from the reads, the rest from the VCF
wgsextract --input sample.cram --outdir out health cyp2d6
wgsextract --input sample.cram --outdir out health hla
wgsextract health pgx --vcf-input calls.vcf.gz \
  --outside-call out/sample.cyp2d6.pharmcat.tsv --outside-call out/sample.hla.pharmcat.tsv
```
:::

::: grid three
::: card
### SNP and InDel calls
SNP and InDel workflows target small sequence changes. They are often the first full-genome variant calls people run, but they still need a matching reference, sorted/indexed alignments, and enough coverage.

DeepVariant uses an already-installed local runner or Docker image (standard x86 image `google/deepvariant:1.10.0`); Docker/images are never installed by calling. On Apple Silicon the x86 image runs under slow emulation; native Windows DeepVariant is unsupported. Since v0.6.6, native Linux ARM64 CPU calling supports **WGS only**, using `localhost/wgsextract-deepvariant:1.10.0-arm64`, built locally with `bash packaging/deepvariant-arm64/build.sh out/deepvariant-arm64-build`. Other models and `--checkpoint` are refused; GATK and Parabricks remain gated on ARM64. See [native ARM64 DeepVariant setup and qualification](https://github.com/WGSExtract/wgsextract-cli/blob/main/docs/deepvariant-arm64.md){.inline-link}.
:::

::: card
### Structural and copy-number calls
SV and CNV workflows look for larger changes. These can be sensitive to sequencing technology, read length, depth, and caller assumptions, so compare outputs cautiously. `call cnv` runs Delly 2, which estimates mappability from the reads itself (no map file needed), and takes an integer `--ploidy` (default 2). For PacBio data, `call sv --pacbio` uses pbsv or Sniffles, and combining `--pacbio` with `--caller delly` is an error.
:::

::: card
### Annotation and filtering
Annotation tools such as VEP add biological context. Download annotation data with `data get` first; `data get spliceai` fetches Ensembl's open hg38 scores, while hg19 needs a manual BaseSpace download. Gene filters need gene maps from `data get gene-map` (hg19/hg38 only). A filtered list is not a diagnosis. Some genes need reads rather than a VCF: `health` calls CYP2D6, HLA and repeat expansions from a whole-genome BAM/CRAM.

For research on noncoding variants, `annotate regulatory` adds offline [SCREEN cCRE overlap](https://github.com/WGSExtract/wgsextract-cli/blob/main/docs/regulatory-annotation.md){.inline-link} on GRCh38, including promoter-like and enhancer-like elements.
`annotate gtex` separately writes offline [GTEx v10 eQTL matches](https://github.com/WGSExtract/wgsextract-cli/blob/main/docs/gtex-annotation.md){.inline-link} for exact GRCh38 alleles.
:::
:::

::: callout
{{ text: **DeepVariant and CRAM 3.1:** the DeepVariant container's older htslib cannot decode CRAM 3.1. Since v0.6.6, [#294](https://github.com/WGSExtract/wgsextract-cli/pull/294){.inline-link} automatically stages CPU DeepVariant CRAM 3.1+ input as indexed CRAM 3.0, honors requested regions, checks disk space and cleans up afterward. The original stays unchanged; allow extra disk and transcode time. BAM, CRAM 3.0 and Parabricks inputs are unchanged. }}
:::

::: callout
{{ text: **NVIDIA GPU option:** `reads align`, `reads realign`, `call small --caller gatk` and `call small --caller deepvariant` accept `--gpu` for Parabricks on Linux x86_64. Prepare Docker, NVIDIA Container Toolkit, a suitable GPU (16 GB+), and the Parabricks image yourself; the CLI only validates them. Native Windows/macOS and Linux ARM64 GPU paths are unsupported; WSL2 is untested. Ultima flow workflows are not supported by this path. See [GPU setup](https://github.com/WGSExtract/wgsextract-cli/blob/main/docs/hardware.md#nvidia-gpus-parabricks){.inline-link} and [hardware and acceleration](https://github.com/WGSExtract/wgsextract-cli/blob/main/docs/hardware.md){.inline-link}. }}
:::
:::
:::

::: section id=fastq
::: split
::: block
{{ kicker-p: Raw reads }}
## From FASTQ to an aligned file
{{ lede: FASTQ files are raw reads. Quality-check and trim them before alignment, then align to the reference build you intend to use for downstream VCF, extraction, and SNP chip simulation work. }}

Raw reads are closest to the sequencer output. They preserve information before alignment choices, but they are large and require more processing. A typical workflow checks read quality, optionally trims adapters or low-quality ends, aligns reads to a reference, then sorts and indexes the resulting alignment.

If you plan to compare outputs with third-party services, choose the reference build intentionally. Aligning to hg38 and then trying to use hg19-specific annotations or SNP chip positions can produce confusing results unless you lift over or regenerate the appropriate files.

An explicit `--aligner` is always used as given, and combinations that make no sense (for example `--aligner bwa` with a PacBio platform) are rejected rather than silently changed. minimap2 accepts the PacBio preset names `ccs` and `subread`, mapped to `map-hifi` and `map-pb`. `reads realign` checks free disk space before starting and reuses previously extracted FASTQs when they exist. Ultima Genomics BAM/CRAMs (`PL:ULTIMA`) are recognized and aligned with BWA-MEM, preserving available flow tags (`tp`, `t0`) in the correct orientation. GATK supplies flow-mode duplicate marking; without it, samtools marking is used with a warning. bcftools uses `-X ultima`; GATK flow calling and DeepVariant's `ULTIMA` model additionally require flow metadata and tags.

Ultima data includes MyHeritage and Nebula/DNA360 WGS. Automatic DeepVariant `ULTIMA` selection requires an Ultima read group, its flow order (`FO`), and detected flow tags; prepare the experimental `google/deepvariant:gh1100-ultima` image for that path, which is not enabled on ARM64. MyHeritage CRAMs without flow tags are called as ordinary short reads instead: by default DeepVariant selects `WGS`, using `google/deepvariant:1.10.0` on Linux x86_64/macOS or the locally built ARM64 image on Linux ARM64. The selected image must already be installed for the Docker path. Low-pass MyHeritage WGS (about 2x) is too shallow for direct diploid genotyping without imputation; use `call impute` with the GRCh38 1000 Genomes panel for low-pass autosomal reads. `inspect` recognizes MyHeritage's Ultima read names (v0.6.6 and later).

Oxford Nanopore reads are detected from `PL:ONT` read groups or UUID read names (or set `--platform ont`): alignment uses minimap2's `map-ont` preset and keeps MM/ML methylation tags, DeepVariant selects `ONT_R104` on x86-64, `call sv` uses Sniffles, and `call small --caller clair3` is an optional caller on Linux and Apple Silicon macOS. Whole-genome ONT calling is still **unvalidated**, not a supported end-to-end promise; see the [Nanopore guide](https://github.com/WGSExtract/wgsextract-cli/blob/main/docs/ont.md){.inline-link}. Track real-data validation and caller/model work in [#301](https://github.com/WGSExtract/wgsextract-cli/issues/301){.inline-link}.

Paired short-read realignment streams into BWA/BWA-MEM2 without FASTQ intermediates whenever one collate bucket fits in RAM beside alignment, including 30x genomes; otherwise it uses the file-based path. Fixed BWA batches and memory/disk preflight help reproducibility and planning, but do not guarantee runtime.
:::

::: code-panel title=fastq-to-bam.sh subtitle="raw data path"
```
wgsextract --input sample_R1.fastq.gz qc fastqc
wgsextract qc fastp --r1 sample_R1.fastq.gz --r2 sample_R2.fastq.gz
wgsextract reads align --r1 sample_fp_1.fastq.gz --r2 sample_fp_2.fastq.gz --ref /refs/hs38.fa

# Long reads: pick the platform; the aligner follows (pbmm2 or minimap2)
wgsextract reads align --r1 sample.hifi.fastq.gz --platform hifi --ref /refs/hs38.fa

# Ultima Genomics reads (single-end FASTQ): flow-aware alignment and duplicates
wgsextract reads align --r1 sample.ultima.fastq.gz --platform ultima --ref /refs/hs38.fa

# Re-align an existing BAM/CRAM to a different reference (Ultima detected from its read group)
wgsextract --input sample.hg19.bam --ref /refs/hs38.fa reads realign
```
:::
:::
:::

::: section id=storage
::: wrap
::: section-head
## Clean up and store alignment files
Coordinate-sorted, indexed CRAM is usually a better long-term storage format than BAM when you have the matching reference genome.
:::

Storage workflows are not just housekeeping. Sorting makes records usable by coordinate-based tools. Indexing enables fast region access. CRAM conversion can save substantial disk space, but it makes the matching reference FASTA part of the file's long-term readability story.

Before deleting a larger original file, make sure the converted file opens, indexes, and reports expected metadata. Preserve checksums and notes about the reference build, because future failures often come from not knowing which reference a compressed alignment expects.

::: grid three
::: card
### Sort
```
wgsextract --input sample.bam reads sort
```
Required by most variant callers and random-access tools. Writes `sample_sorted.bam` (or `_sorted.cram` for CRAM input). Coordinate sorting is different from name sorting; use the one expected by your downstream command.
:::

::: card
### Index
```
wgsextract --input sample_sorted.bam reads index
```
Creates `.bai` or `.crai` random-access indexes. Keep indexes beside the primary alignment file so tools can find them automatically.
:::

::: card
### Compress to CRAM
```
wgsextract --input sample_sorted.bam --ref /refs/hs38.fa reads convert --to cram
```
Smaller storage if the reference is preserved. Record the reference path, build, and checksum when possible.
:::
:::
:::
:::
