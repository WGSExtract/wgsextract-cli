# WGS Extract CLI documentation

> **Scope:** This `docs/` folder documents **WGS Extract CLI** — the command-line
> back-end, Python API and local server.
>
> Looking for the desktop app (GUI front-end)? See the
> **[desktop app user guides](../gui/docs/README.md)**
> ([rendered web docs](https://wgse.bio/wgsextract-cli/app/docs/index.html)) or the
> [desktop app developer docs](../gui/devdocs/README.md).

Start with the [README quick start](../README.md#quick-start), the
[CLI documentation site](https://wgse.bio/wgsextract-cli/), or
`wgsextract help --all`. This index lists every top-level CLI guide; the
[command reference](https://wgse.bio/wgsextract-cli/commands.html),
[API](https://wgse.bio/wgsextract-cli/api.html) and
[configuration reference](https://wgse.bio/wgsextract-cli/configuration.html)
are generated from their sources.

## Set up and run

| Guide | Task |
| --- | --- |
| [Installation](installation.md) | Install, pin versions, update or uninstall |
| [Migrating from v4](migrating-from-v4.md) | Map WGS Extract v4 buttons to current pages/commands and read what changed |
| [Running commands](usage.md) | Discover help, understand outputs/progress, log runs or report a problem |
| [Troubleshooting](error-codes.md) | Look up error and warning codes and learn how to recover |
| [Privacy](privacy.md) | Review network permissions and destinations |
| [Windows](windows.md) | Use native Windows tools and GATK |
| [Linux ARM64](linux-arm64.md) | Check supported tools and qualification |
| [Hardware](hardware.md) | Choose CPU/native/GPU acceleration and align safely |
| [Resource estimates](resource_estimates.md) | Plan RAM/disk and benchmark workflows |
| [Apple Silicon 16 GB](apple-silicon-16gb.md) | Read constrained-memory measurements |
| [Configuration](https://wgsextract.github.io/wgsextract-cli/configuration.html) | Set paths, resources, temp placement and keep-awake |
| [Sample workspace](sample-workspace.md) | Organise the dataset library, example genomes and sample facts |
| [My Genomes library](mygenomes.md) | Catalog each tester's lab results, Microarray Singlets and outputs |
| [Reference genomes](reference-genomes.md) | List, install, verify and delete references; inspect source rights |
| [Calling reference](calling-reference.md) | Choose and verify a reference for calling |
| [Download mirrors](resource-mirrors.md) | Review resource provenance and redistribution rights |
| [Step resume](step-resume.md) | Recover interrupted workflows |

## Export and interpret

| Guide | Task |
| --- | --- |
| [Commands](https://wgsextract.github.io/wgsextract-cli/commands.html) | Find a command starting from your input |
| [Quality-score binning](quality-binning.md) | Write smaller read files with lossy Illumina-style quality bins |
| [FASTQ archives](fastq-archive.md) | Compress and restore reads offline without changing FASTQ bytes |
| [Haploid consensus FASTA](haploid-consensus-fasta.md) | Generate and inspect coordinate-preserving mtDNA and chrY consensus files |
| [Merging and splitting FASTQs](fastq-merge-split.md) | Join a vendor's per-lane or per-run FASTQs, or split one by mate, lane or run |
| [Microarray](microarray.md) | Export consumer files with explicit call/identity policies |
| [Microarray indels](microarray-indels.md) | Supply sequence-defined insertion/deletion probes |
| [CHM13 microarrays](microarray-chm13.md) | Project qualified CHM13 input to hg19/rCRS |
| [Microarray benchmarks](microarray-benchmarks.md) | Review concordance and parallel parity |
| [AADR](aadr.md) | Export research panels as PLINK/EIGENSTRAT |
| [Lineage](lineage.md) | Extract Y/mtDNA, call haplogroups/STRs, set up yBrowse and review data licences |
| [FTDNA VCF repair](ftdna-vcf-repair.md) | Turn legacy Big Y FILTER expressions into declared IDs |
| [Variant workflows](variants.md) | Call/annotate, analyse trios and type pharmacogenes/repeats |
| [Choosing an advanced analysis](advanced-analysis.md) | Decide when to call, annotate, phase, impute, type or use a research panel |
| [Compare local VCFs](variant-comparison.md) | Compare calls across callers or family members |
| [Variant confidence](variant-confidence.md) | Understand technical evidence labels and caller accuracy |
| [Built-in genome viewer](../gui/docs/genome-viewer.md) | Inspect local reads and variants, or open an extraction result at its locus |
| [Gene page](../gui/docs/gene-page.md) | One gene's transcripts, your variants in it and its exon coverage, offline |
| [Caller ploidy](caller-ploidy.md) | Handle sex, PARs and policy masks |
| [Reference evidence](reference-evidence.md) | Distinguish assessed reference from absent calls |
| [Genotype QC](genotype-qc.md) | Interpret depth, homozygosity and no-call warnings |
| [ONT/PacBio](ont.md) | Align, basecall, call, phase and read methylation |
| [DeepVariant ARM64](deepvariant-arm64.md) | Build and validate the native CPU image |
| [Pangenome-aware calling spike](pangenome-calling-spike.md) | Research notes and hardware benchmarks needed before adding pangenome-aware DeepVariant |
| [VEP engines](vep-engines.md) | Annotate with vep-rs or Ensembl VEP |
| [Exon callability](exon-callability.md) | See which coding exons a gVCF read, and what an unreported gene means |
| [SV frequencies](sv-frequency.md) | Match structural variants to population frequencies |
| [ACMG](acmg.md) | Use research-only classification with fastVEP |
| [Site read evidence](site-evidence.md) | Check SNP read support without inferring genotypes |
| [Research panels](panel.md) | Write and check a research panel file of genes, filters, sites and haplotypes |
| [Personal report](personal-report.md) | Read findings with links to evidence, not diagnoses |
| [Lookup](lookup.md) | Check a genotype, its evidence and report findings at an rsID, locus or gene |
| [Recheck and delta](recheck-and-delta.md) | Check for newer ClinVar releases; see what changed between reports |
| [Contamination](contamination.md) | Screen for another person's DNA |
| [Relatedness](relate.md) | Check sex, relatedness and continental ancestry; list the segments each pair shares |
| [Shared autosomal segments](qc-segments.md) | Compare two VCFs or microarray files; lengths in Mb with a linear cM estimate |
| [Ancestral Roots](ancestry.md) | Estimate HGDP+1KG reference mixture shares (an Admixture calculator) |
| [Runs of homozygosity](roh.md) | Find ROH with population frequencies; review isodisomy flags |
| [Imputation](imputation.md) | Review phasing/imputation workflows and limits |
| [Polygenic scores](pgs.md) | Calculate research scores and inspect their limitations |

## Integrate

| Guide | Task |
| --- | --- |
| [Professional pipelines / MultiQC](interop.md) | Hand off BAM/CRAM, bring back VCFs and combine QC |
| [Python API](https://wgsextract.github.io/wgsextract-cli/api.html) | Call typed operations from Python |
| [Local server](server.md) | Use HTTP/JSON or MCP with allowed-path restrictions |
| [Result manifest](result-manifest.md) | Consume structured results, warnings and provenance |
| [Output contracts](output-contracts.md) | Know which output fields are stable, experimental or internal |
| [Output location rules](standards/output-locations.md) | Choose result folders consistently across interfaces |
| [Variant table](variant-table.md) | Query TSV/SQLite output |
| [Parquet](parquet.md) | Use typed tables with DuckDB, Polars or other tools |

## Contribute and maintain

| Guide | Task |
| --- | --- |
| [Developer setup](developer_setup.md) | Prepare environments, change code and run tests |
| [Install testing](install_testing.md) | Exercise installation and removal |
| [CI routing](ci_routing.md) | Understand selection, certification and readiness |
| [CI failures](ci_failures.md) | Observe failures and apply audited retries |
| [Compiler caches](compiler_caches.md) | Understand build-cache boundaries |
| [Site generation](site_generation.md) | Edit and build website sources |
| [Architecture](architecture.md) | System-wide layers, repository layout and key design decisions |
| [Terminology rules](terminology.md) | Choose user-facing terms and reference-genome names |
| [AI-isms ban list](ai-isms.md) | Avoid AI phrasing in app, CLI and docs text; add new entries |
| [Resource licences](standards/resource-licences.md) | Use-type rules (`personal`, `academic`, `commercial`) and resource licence register |
| [Releasing](releasing.md) | Release the CLI and desktop app together |
| [Bootstrap compression results](bootstrap_compression_results.md) | Read historical compression measurements |
| [Improvement audit, December 2026](improvement-audit-2026-12.md) | Pick up researched improvement suggestions with evidence |

Release notes: [unreleased](release-notes/unreleased/README.md),
[v0.12.0](release-notes/v0.12.0.md), [v0.9.0](release-notes/v0.9.0.md),
[v0.8.10](release-notes/v0.8.10.md),
[v0.8.9](release-notes/v0.8.9.md), [v0.8.8](release-notes/v0.8.8.md),
[v0.8.7](release-notes/v0.8.7.md), [v0.8.6](release-notes/v0.8.6.md).
Documentation inputs under `data/` include the
[configuration guide source](data/configuration-guide.md) (rendered into
`configuration.md`) and the [ONT HG002 manifest](data/ont_hg002_manifest.json).
Desktop app user guides start at [gui/docs/README.md](../gui/docs/README.md);
developer documentation is in [gui/devdocs/README.md](../gui/devdocs/README.md)
and [gui/README.md](../gui/README.md).
