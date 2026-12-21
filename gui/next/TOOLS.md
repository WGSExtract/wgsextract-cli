# Tools inventory

Every `tools.html` / `tool-*.html` page on `mockups/v2` is listed below.
`tools.html` shows the catalog and selects Realign in the mock; the Realign
form is one of the catalog routes in Next. A row can have multiple operation
IDs when the mock offers a choice.

Verified on integration commit `1ec67613e` by running `pixi run wgsextract
--config <local-config> --network off serve --ready-json` and querying
`GET /v1/ops` with the returned bearer credential. IDs come from `ops` in
the mock `tools-*.js` definitions; the server generates its operation
registry from typed API functions and their `Params` specs. All mapped
operations are on the server and typed. None are typed-only or CLI-only,
so no command-family adapter PRs are needed for this inventory. In particular
`microarray/make` serves BAM/CRAM input through the typed API. Server presence
does not guarantee an installed external engine, access to a reference or
permission to use a feature. For example, `reads/unindex` requires server
destructive opt-in; the catalog must not grant it.

Next also exposes ten Classic file and quality operations outside the mockup
inventory: FASTQ merge and split; DNA-test compare, liftOver and merge;
VCF/BCF index removal; gVCF to VCF conversion; DISCVRSeq VariantQC; Granite QC;
and reference FASTA N counts. Index removal remains subject to the job server’s
destructive policy. The specialist QC reports use tools already installed on
the computer.

Run `npm --prefix gui/next run test:tools -- python3` from the repository root
with the CLI installed in that Python environment. The test reads the
checkout’s operation schemas and CLI-supported choice values directly. To
also check the wire schemas, append the URL of an isolated loopback desktop
host, such as `http://127.0.0.1:8805`.

Write desktop help for main and source rows. More options may use the
schema’s help when no recipe copy is provided. If a field changes behavior,
restricts inputs, or adds an output, preserve that meaning in its copy and
pin the important phrases in the recipe contract test.

Recipe compatibility combines the live parameter schema with the Library
picker’s format constraints. It is not a substitute for the offline
preflight, which checks the selected files and available tools. A saved
result is read by operation and job ID. Readers use typed manifest fields
and recorded output roles; they do not infer outcome counts from names.
Variant search needs a saved index. Annotation-chain steps and explicit
PGS Catalog ID lists preserve the chosen order.

| v2 page                          | Operation ID(s)                                                                                                                         | Status    |
| -------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------- | --------- |
| `tools.html`                     | `reads/realign`                                                                                                                         | On server |
| `tool-align.html`                | `reads/align`                                                                                                                           | On server |
| `tool-ancestry-proportions.html` | `ancestry/admixture`                                                                                                                    | On server |
| `tool-annotate-vcf.html`         | `annotate/custom`                                                                                                                       | On server |
| `tool-annotation-chain.html`     | `annotate/chain`                                                                                                                        | On server |
| `tool-basecall.html`             | `reads/basecall`                                                                                                                        | On server |
| `tool-batch-file.html`           | `workflow/batch`                                                                                                                        | On server |
| `tool-call-variants.html`        | `call/all`                                                                                                                              | On server |
| `tool-callability.html`          | `health/callability`                                                                                                                    | On server |
| `tool-chip-info.html`            | `microarray/identify`                                                                                                                   | On server |
| `tool-chromosome-set.html`       | `reads/region`                                                                                                                          | On server |
| `tool-clair3.html`               | `call/small`                                                                                                                            | On server |
| `tool-clinvar.html`              | `annotate/clinvar`                                                                                                                      | On server |
| `tool-cnv.html`                  | `call/cnv`                                                                                                                              | On server |
| `tool-comprehensive.html`        | `workflow/run`                                                                                                                          | On server |
| `tool-consensus.html`            | `consensus/apply`                                                                                                                       | On server |
| `tool-contamination.html`        | `qc/contamination`                                                                                                                      | On server |
| `tool-convert-format.html`       | `reads/convert`                                                                                                                         | On server |
| `tool-coverage-sample.html`      | `qc/coverage`                                                                                                                           | On server |
| `tool-coverage.html`             | `qc/coverage`                                                                                                                           | On server |
| `tool-deepvariant.html`          | `call/small`                                                                                                                            | On server |
| `tool-consensus-fasta.html`      | `consensus/cfasta`, `consensus/to-gvcf`                                                                                                 | On server |
| `tool-file-info.html`            | `inspect`, `inspect/build`                                                                                                              | On server |
| `tool-filter-vcf.html`           | `vcf/filter`                                                                                                                            | On server |
| `tool-freebayes.html`            | `call/small`                                                                                                                            | On server |
| `tool-gatk.html`                 | `call/small`                                                                                                                            | On server |
| `tool-gene.html`                 | `lookup/gene`                                                                                                                           | On server |
| `tool-impute.html`               | `call/impute`                                                                                                                           | On server |
| `tool-merge-reads.html`          | `reads/merge`                                                                                                                           | On server |
| `tool-merge-vcf.html`            | `vcf/merge`                                                                                                                             | On server |
| `tool-methylation.html`          | `methylation/pileup`                                                                                                                    | On server |
| `tool-microarray.html`           | `microarray/make`                                                                                                                       | On server |
| `tool-mt-haplogroup.html`        | `lineage/mt`                                                                                                                            | On server |
| `tool-mtdna.html`                | `consensus/mt`, `call/mt`, `reads/extract`                                                                                              | On server |
| `tool-multiqc.html`              | `qc/multiqc`                                                                                                                            | On server |
| `tool-panel-audit.html`          | `health/panel/audit`                                                                                                                    | On server |
| `tool-panel-bed.html`            | `health/panel/bed`                                                                                                                      | On server |
| `tool-pet-align.html`            | `reads/align`                                                                                                                           | On server |
| `tool-pgs.html`                  | `health/pgs`                                                                                                                            | On server |
| `tool-pharmacogenomics.html`     | `health/pgx`                                                                                                                            | On server |
| `tool-pharmgkb.html`             | `annotate/pharmgkb`                                                                                                                     | On server |
| `tool-phase.html`                | `call/phase`                                                                                                                            | On server |
| `tool-read-quality.html`         | `qc/fastqc`, `qc/fastp`                                                                                                                 | On server |
| `tool-read-subset.html`          | `reads/subset`                                                                                                                          | On server |
| `tool-region.html`               | `reads/extract`                                                                                                                         | On server |
| `tool-relatedness.html`          | `ancestry/relate`                                                                                                                       | On server |
| `tool-repair-ftdna.html`         | `reads/repair`, `vcf/repair`                                                                                                            | On server |
| `tool-report.html`               | `report/make`                                                                                                                           | On server |
| `tool-research-acmg.html`        | `health/acmg`                                                                                                                           | On server |
| `tool-sample-facts.html`         | `library/facts`, `library/facts/set`, `library/facts/unset`, `library/facts/detect-sex`                                                 | On server |
| `tool-scores.html`               | `annotate/gnomad`, `annotate/revel`, `annotate/alphamissense`, `annotate/cadd`, `annotate/spliceai`, `annotate/gerp`, `annotate/phylop` | On server |
| `tool-sign-verify.html`          | `sign/create`, `sign/verify`                                                                                                            | On server |
| `tool-sort-index.html`           | `reads/sort`, `reads/unsort`, `reads/index`, `reads/unindex`                                                                            | On server |
| `tool-structural-variants.html`  | `call/sv`                                                                                                                               | On server |
| `tool-sv-frequency.html`         | `annotate/gnomad-sv`                                                                                                                    | On server |
| `tool-trio.html`                 | `vcf/trio`                                                                                                                              | On server |
| `tool-typing.html`               | `health/hla`, `health/cyp2d6`, `health/smn`, `health/repeats`                                                                           | On server |
| `tool-unmapped.html`             | `reads/extract`                                                                                                                         | On server |
| `tool-variant-table.html`        | `vcf/export`                                                                                                                            | On server |
| `tool-vcf-quality.html`          | `qc/vcf`                                                                                                                                | On server |
| `tool-vep.html`                  | `annotate/vep`                                                                                                                          | On server |
| `tool-y-chromosome.html`         | `reads/extract`, `call/y`                                                                                                               | On server |
| `tool-y-haplogroup.html`         | `lineage/y`                                                                                                                             | On server |
| `tool-y-str.html`                | `lineage/y-str`                                                                                                                         | On server |
| `tool-yfull.html`                | `reads/extract`                                                                                                                         | On server |
