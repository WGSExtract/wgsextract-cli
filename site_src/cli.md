---
output: 'cli.html'
title: 'CLI Guide | WGS Extract CLI'
description: 'WGS Extract CLI command guide with command groups, global options, common recipes, and Pixi environments.'
eyebrow: 'Command reference'
heading: 'A map of the WGS Extract command line.'
lede: 'The CLI is the best interface for repeatable work: scripts, batch jobs, remote machines, AI-agent workflows, and long-running analyses where exact commands matter.'
toc: 'Global options|global; Start from what you have|journeys; Command groups|groups; Recipes|recipes; Pixi environments|environments; Best practices|patterns'
footer_title: 'WGS Extract CLI'
footer_text: 'Command guide and recipes.'
footer_link_text: 'Next: workflows'
footer_link_href: 'workflows.html'
---

::: section id=global
::: split
::: block
## Global options
{{ lede: Shared options can go before or after the subcommand. `--threads` and `--memory` accept `auto` (the default). Every command exits non-zero on failure (1 general failure, 2 usage error, 3 recognized missing prerequisite), so commands can be chained safely in scripts. `--json` prints a machine-readable result manifest on stdout instead of human text; commands that write files also save it under `manifests/` in the output folder. Examples write plain `wgsextract`; see [Running the CLI](install.html#running){.inline-link} for the launcher that matches your install. }}

Exit `3` covers missing tools and environments, download-required errors, and the structured `reference_missing`, `public_data_missing`, and `vep_cache_missing` errors. It does not cover every missing-data path: missing gnomAD SV tables and a missing vep-rs cache reported by `data check vep` still exit `1`. Do not rely on exit `3` alone to detect all missing public data.

For long jobs, `--log-file out/run.log` records diagnostics and provenance, `--tmp-dir /data/work` selects a writable staging volume, and opt-in `--keep-awake` requests sleep inhibition. `--atomic-output` protects existing results for supported writers. Memory/disk preflight is advisory; it does not replace existing safety guards.
:::

::: code-panel title=global-options.sh subtitle="common flags"
```
wgsextract \
  --input /data/sample.cram \
  --outdir /data/out/sample \
  --ref /refs/hs38.fa \
  --threads auto \
  --memory 2G \
  inspect --detailed
```
:::
:::
:::

<!-- command cards -->

::: section id=recipes
::: wrap
::: section-head
## Common CLI recipes
For CRAM examples, `/path/to/matching.fa` must be the exact reference FASTA used to create your file, or that reference must already be installed. These examples are intentionally small and explicit. Replace paths and references with your own. Output names keep the full input stem, so `HG002.chr20.bam` produces `HG002.chr20_sorted.bam`.
:::

::: code-panel title=recipes.sh subtitle="copy, edit, run"
```
# Identify a BAM/CRAM, inspect metadata, and check prerequisites before running
wgsextract --input sample.cram inspect --detailed --ref /path/to/matching.fa
wgsextract tools needs -- microarray make --input sample.cram --formats 23andme_v5
wgsextract tools ready -- call small --input sample.cram

# Try the public example genome or manage your saved genome library
wgsextract library examples --test-genome --install
wgsextract library list

# Run an end-to-end analysis workflow and build a personal report
wgsextract workflow run --input sample.cram --outdir out/sample
wgsextract report make --input sample.cram --outdir out/sample

# Ancestral Roots (Admixture), relatedness, and genotype imputation
wgsextract ancestry admixture --input sample.cram --download
wgsextract ancestry relate sample.cram relative.cram
wgsextract call impute --raw-input 23andme_raw.txt --chromosomes chr20

# Sort and index an alignment (sample.bam -> out/sample/sample_sorted.bam)
wgsextract --input sample.bam --outdir out/sample reads sort
wgsextract --input out/sample/sample_sorted.bam reads index

# Convert BAM to CRAM for storage
wgsextract --input sample.bam --ref /refs/hs38.fa reads convert --to cram

# Generate consumer microarray-style outputs
wgsextract --input sample.bam microarray make --formats 23andme_v5,ancestry_v2

# Extract mitochondrial variants and Y-DNA reads
wgsextract --input sample.bam call mt
wgsextract --input sample.bam reads extract --region y

# Call and filter variants (preview first with --dry-run)
wgsextract --input sample.bam --ref /refs/hs38.fa call small --dry-run
wgsextract --input sample.bam --ref /refs/hs38.fa call small
wgsextract vcf filter --vcf-input calls.vcf.gz --expr 'QUAL>30'

# Show the full command tree
wgsextract help
```
:::
:::
:::

::: section id=environments
::: wrap
::: section-head
## Pixi environments
Some specialized tools live in dedicated Pixi environments. Install them explicitly with `pixi install --locked -e <environment>` before use. WGS Extract can route tools such as `vep` or `pbsv` through an existing environment, but validates dependencies rather than installing them during a feature. You can also run a whole command inside an installed environment, from the `app/` folder or a source checkout.
:::

::: grid three
::: card
### default
General CLI, samtools/bcftools, bwa/minimap2, fastp/fastqc, Delly where supported, native Yleaf-derived analysis, Haplogrep, and common workflows. Yleaf tables are verified on-demand data assets, not an external tool or bundle dependency. GATK and FreeBayes are separate.

```
pixi run wgsextract tools check
```
:::

::: card
### pacbio
PacBio-aware structural variant workflows using pbmm2, pbsv, and sniffles where available.

```
pixi run -e pacbio wgsextract call sv --pacbio
```
:::

::: card
### vep-rs and vep
The default VEP engine (`vep-rs`) runs natively on Linux, macOS, and Windows, but requires its separate `vep-rs` Pixi environment and its own cache. From the app folder or a source checkout, install the environment and explicitly download/build the cache for your assembly before annotation. The CLI routes tools through the installed environment; it does not install it for you.

```
pixi install --locked -e vep-rs
pixi run wgsextract data get vep --assembly GRCh38
pixi run wgsextract annotate vep --input calls.vcf.gz --assembly GRCh38
```

Optional Ensembl VEP (`--engine ensembl`) uses the separate `vep` environment and Ensembl cache: install with `pixi install --locked -e vep`, then prepare the cache with `pixi run wgsextract data get vep --engine ensembl --assembly GRCh38`. This Perl engine is unavailable on native Windows. See [VEP engines](https://github.com/WGSExtract/wgsextract-cli/blob/main/docs/vep-engines.md){.inline-link} for cache requirements and assembly selection.

```
pixi run -e vep wgsextract annotate vep --input calls.vcf.gz --engine ensembl --assembly GRCh38
```
:::

::: card
### gatk and freebayes
GATK (Python 3.10, Java 17) and FreeBayes live in their own environments. Install the locked environment before calling; neither is downloaded on first use. The Windows installer prepares GATK with its native GKL sidecar. FreeBayes is not supported on native Windows; GATK is gated on Linux ARM64.
:::

::: card
### cyrius, t1k, and expansionhunter
Gene and repeat typing: `health cyp2d6` (Cyrius), `health hla` (T1K), and `health repeats` (ExpansionHunter). Linux x86_64 and macOS, where packaged; not qualified on Linux ARM64. Install once with `pixi install --locked -e <environment>`; Cyrius's PolyForm Strict license allows noncommercial use only, and no distribution or modification; WGS Extract doesn't bundle it.
:::

::: card
### paraphase
`health paralogs` calls copy number and haplotypes at paralogous loci from PacBio HiFi reads. ONT is experimental and unvalidated. Install pinned BSD-licensed Paraphase 3.3.1 on Linux or macOS with `pixi install --locked -e paraphase`.
:::

::: card
### modkit
`methylation pileup` tabulates CpG methylation from Nanopore and PacBio MM/ML tags with ONT's modkit. Linux and macOS only; install it with `pixi install --locked -e modkit`.
:::

::: card
### dev
Contributor tooling: pytest, ruff, mypy, pre-commit, actionlint. Development tasks select it automatically.

```
pixi run test
pixi run lint
```
:::
:::
:::
:::

::: section id=patterns
::: wrap
::: section-head
## CLI best practices
Genome jobs are expensive. These habits prevent wasted hours and corrupted assumptions.
:::

::: grid four
::: card
### Use regions first
Try `chrM`, `chrY`, or a small gene region before whole-genome commands.
:::

::: card
### Keep outputs isolated
Use `--outdir` per sample or `--genome` folders to avoid mixing files.
:::

::: card
### Match builds
Keep BAM/CRAM, FASTA, VCF, gene maps, and annotations on the same reference build.
:::

::: card
### Log the command
Save exact commands, Pixi environment, reference build, and tool versions for repeatability.
:::
:::
:::
:::
