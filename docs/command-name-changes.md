# Command name changes

This is the complete historical crosswalk for the 181 commands in
[#2181 (task-based command organisation)](https://github.com/WGSExtract/wgsextract-cli/issues/2181),
plus commands added or reconciled during implementation. It records **shipped
names**, not the original proposal. Unchanged commands are included so that
no original entry is omitted. Alternatives separated by semicolons are distinct
resource actions, not aliases; replace placeholders with your own values.

Only current names are accepted by the CLI and public Python/HTTP APIs. There
are no retired-name aliases or read-time fallbacks. Existing saved results and
jobs are rewritten once on disk by `core/command_migration.py`; that module is
the only runtime source of old-to-current names. This document is a historical
reference, not another runtime registry. HTTP operation names follow current
command paths with `/` separators; Python operations live in task-named API
modules.

## Shipped phases and reconciliations

- [v0.15.0 phase notes](release-notes/v0.15.0.md) record the first task groups
  and saved-name migration ([PR #2216](https://github.com/WGSExtract/wgsextract-cli/pull/2216)).
- [v0.17.0 phase tables](release-notes/v0.17.0.md) record calling, annotation,
  consensus, reads, library, inspect, ref, microarray and other consolidations
  ([PR #2553](https://github.com/WGSExtract/wgsextract-cli/pull/2553),
  [PR #2628](https://github.com/WGSExtract/wgsextract-cli/pull/2628),
  [PR #2750](https://github.com/WGSExtract/wgsextract-cli/pull/2750),
  [PR #2752](https://github.com/WGSExtract/wgsextract-cli/pull/2752),
  [PR #2765](https://github.com/WGSExtract/wgsextract-cli/pull/2765),
  [PR #2781](https://github.com/WGSExtract/wgsextract-cli/pull/2781),
  [PR #2788](https://github.com/WGSExtract/wgsextract-cli/pull/2788)).
- [Data group phase notes](release-notes/unreleased/2181-data-group.md) record
  dataset verbs and VEP cache management
  ([PR #2815](https://github.com/WGSExtract/wgsextract-cli/pull/2815)).
- The owner's later approved mappings supersede the draft: regional extraction
  uses `reads region`, and ONNX calling uses `call clair3-onnx`. The combined
  Y/mitochondrial selector is `ymt`, SNP/indel filtering uses `--variants`, and
  the VEP cache dataset is named `vep`. `dev` visibility and resource HTTP
  endpoints are tracked separately in #2834 and #2835.
- Dataset verification formerly requested as `ref status --verify-resource DATASET`
  now uses `data check DATASET`; `--resource-build` and `--resource-release`
  become `--build` and `--release` for that check. Ordinary `ref status` remains
  genome status; inert resource build/release options are discarded from saved
  status requests, as described in the
  [status-option migration notes](release-notes/unreleased/2181-status-resource-options.md).
- For resource rows, choose `get`, `check` or `remove` according to the former
  download/install, verification or delete action. These verbs do not imply
  that every dataset supports every action; `data <verb> --help` documents
  dataset-specific requirements. Library destination options formerly named
  `--target-root`, `--dataset-library` or `--genome-library` now use `--library`.

Internal runner ownership is tracked in the
[task-module inventory](internal-command-modules.md#split-mixed-domain-implementations).
Regional extraction runners now live under `commands/reads/extract.py` and
`commands/reads/region.py`, mitochondrial/Y calls under `commands/call/extract.py`
and mitochondrial consensus under `commands/consensus/mt.py`, with shared
mechanics in `commands/_extract_common.py` and `_extract_helpers.py`.
Read-name repair now lives under `commands/reads/repair.py`; FTDNA VCF repair
lives under `commands/vcf/repair_ftdna.py`, alongside generic VCF repair.
Report creation, comparison and HIrisPlex-S export now live under
`commands/report/make.py`, `diff.py` and `hirisplex.py`, respectively.
Clair3 ONNX inference lives under `commands/call/clair3_onnx.py`; local model
export lives under `commands/tools/model_clair3_onnx.py`, with shared worker
support in `commands/_clair3_onnx_common.py`.
Developer benchmark runners and supporting mechanics live under
`commands/dev/benchmark/`, matching the shipped `dev benchmark` task.
Private extraction parameters now follow `api/_specs/reads/extract.py`,
`api/_specs/call.py` and `api/_specs/consensus.py`; Clair3 ONNX parameters
follow `api/_specs/call_clair3_onnx.py` and
`api/_specs/tools_model_clair3_onnx.py`, preserving evaluated annotations.
Private variant-calling parameters now live in
`api/_specs/call_variants.py`, including imputation; annotation parameters
live in `api/_specs/annotate.py`, including custom annotations. VCF consensus
application parameters live in `api/_specs/consensus.py`. Shared fields remain
in private common modules and `api/vcf_specs/shared.py`; the remaining VCF
specs describe file-format operations. These internal splits do not change
the invocations below or the public API.

## Original 181 commands

| Old command | Current invocation | Notes |
| --- | --- | --- |
| `info` | `inspect` | Input format is detected by inspect. |
| `info calculate-coverage` | `qc coverage` |  |
| `info coverage-sample` | `qc coverage --quick` |  |
| `info gene` | `lookup gene` |  |
| `info chip` | `microarray identify` |  |
| `microarray` | `microarray make` |  |
| `microarray compare` | `microarray compare` | Unchanged. |
| `microarray merge` | `microarray merge` | Unchanged. |
| `microarray liftover` | `microarray liftover` | Unchanged. |
| `lineage y-haplogroup` | `lineage y` |  |
| `lineage y-str` | `lineage y-str` | Unchanged. |
| `lineage mt-haplogroup` | `lineage mt` |  |
| `extract mito-fasta` | `consensus mt` |  |
| `extract mito-vcf` | `call mt` |  |
| `extract mt-bam` | `reads extract --region mt` |  |
| `extract ydna-bam` | `reads extract --region y` |  |
| `extract ydna-vcf` | `call y` |  |
| `extract y-mt-extract` | `reads extract --region ymt` |  |
| `extract unmapped` | `reads extract --region unmapped` |  |
| `extract custom` | `reads extract --region LOCUS / --gene GENE / --literal-region LOCUS` | Choose the selector matching the input; literal regions bypass gene lookup. |
| `extract region` | `reads region` | Later approved destination, not the original proposed split; retains the regional workflow. |
| `realign` | `reads realign` |  |
| `align` | `reads align` |  |
| `vcf snp` | `call small --caller bcftools --variants snp` |  |
| `vcf indel` | `call small --caller bcftools --variants indel` |  |
| `vcf call` | `call all` |  |
| `vcf annotate` | `annotate custom` |  |
| `vcf filter` | `vcf filter` | Unchanged. |
| `vcf table` | `vcf export` |  |
| `vcf prepare` | `vcf repair` |  |
| `vcf compare` | `vcf compare` | Unchanged. |
| `vcf clinvar` | `annotate clinvar` |  |
| `vcf revel` | `annotate revel` |  |
| `vcf gnomad` | `annotate gnomad` |  |
| `vcf sv-freq` | `annotate gnomad-sv` |  |
| `vcf pharmgkb` | `annotate pharmgkb` |  |
| `vcf regulatory` | `annotate regulatory` |  |
| `vcf gtex` | `annotate gtex` |  |
| `vcf info` | `inspect` | Input format is detected by inspect. |
| `vcf index` | `vcf index` | Unchanged. |
| `vcf unindex` | `vcf unindex` | Unchanged. |
| `vcf bgzf` | `vcf compress` |  |
| `vcf gvcf-to-vcf` | `vcf convert --to vcf` |  |
| `vcf merge` | `vcf merge` | Unchanged. |
| `vcf variantqc` | `qc vcf --engine variantqc` |  |
| `vcf granite-qc` | `qc vcf --engine granite` |  |
| `vep download` | `data get vep` |  |
| `vep verify` | `data check vep` |  |
| `vep delete` | `data remove vep` |  |
| `vep run` | `annotate vep` |  |
| `report` | `report make` |  |
| `ref aadr` | `data get aadr; data check aadr; data remove aadr` | Use the resource verb for the former download/check/delete action. |
| `ref ybrowse` | `data get ybrowse; data check ybrowse; data remove ybrowse` | Use the resource verb for the former download/check/delete action. |
| `ref somalier` | `data get somalier; data check somalier; data remove somalier` | Use the resource verb for the former download/check/delete action. |
| `ref ancestry` | `data get ancestry; data check ancestry; data remove ancestry` | Use the resource verb for the former download/check/delete action. |
| `ref gnomad-sv` | `data get gnomad-sv; data check gnomad-sv; data remove gnomad-sv` | Use the resource verb for the former download/check/delete action. |
| `ref imputation` | `data get imputation; data check imputation; data remove imputation` | Use the resource verb for the former download/check/delete action. |
| `ref download` | `ref get --url URL` |  |
| `ref index` | `ref index` | Unchanged. |
| `ref clair3-onnx` | `tools model clair3-onnx` |  |
| `ref dense-sa` | `ref index --dense-sa` |  |
| `ref count-ns` | `ref check --count-ns` |  |
| `ref verify` | `ref check` |  |
| `ref library` | `ref list; ref get; ref remove` | Choose the verb matching the former list/get/delete action. |
| `ref status` | `ref status` | Unchanged. |
| `ref recheck` | `data recheck` | Rechecks annotation and analysis datasets. |
| `ref test-genome` | `library examples --test-genome` |  |
| `ref needs` | `tools needs` |  |
| `ref gene-map` | `data get gene-map; data check gene-map; data remove gene-map` | Use the resource verb for the former download/check/delete action. |
| `ref cytobands` | `data get cytobands; data check cytobands; data remove cytobands` | Use the resource verb for the former download/check/delete action. |
| `ref regulatory` | `data get regulatory; data check regulatory; data remove regulatory` | Use the resource verb for the former download/check/delete action. |
| `ref gtex` | `data get gtex; data check gtex` | Use the resource verb for the former download/check/delete action. |
| `ref clinvar` | `data get clinvar; data check clinvar; data remove clinvar` | Use the resource verb for the former download/check/delete action. |
| `ref dbsnp` | `data get dbsnp; data check dbsnp; data remove dbsnp` | Use the resource verb for the former download/check/delete action. |
| `ref revel` | `data get revel; data check revel; data remove revel` | Use the resource verb for the former download/check/delete action. |
| `ref phylop` | `data get phylop; data check phylop; data remove phylop` | Use the resource verb for the former download/check/delete action. |
| `ref gnomad` | `data get gnomad; data check gnomad; data remove gnomad` | Use the resource verb for the former download/check/delete action. |
| `ref spliceai` | `data get spliceai; data check spliceai; data remove spliceai` | Use the resource verb for the former download/check/delete action. |
| `ref alphamissense` | `data get alphamissense; data check alphamissense; data remove alphamissense` | Use the resource verb for the former download/check/delete action. |
| `ref pharmgkb` | `data get pharmgkb; data check pharmgkb; data remove pharmgkb` | Use the resource verb for the former download/check/delete action. |
| `ref cadd` | `data get cadd; data check cadd; data remove cadd` | Use the resource verb for the former download/check/delete action. |
| `ref gerp` | `data get gerp; data check gerp; data remove gerp` | Use the resource verb for the former download/check/delete action. |
| `ref bootstrap` | `data get bootstrap` | Use the resource verb for the former download/check/delete action. |
| `ref acmg-data` | `data get acmg-data; data check acmg-data; data remove acmg-data` | Use the resource verb for the former download/check/delete action. |
| `ref microarray-targets` | `data check microarray-targets; data remove microarray-targets` | Use the resource verb for the former download/check/delete action. |
| `deps check` | `tools check` |  |
| `deps list` | `tools list` |  |
| `deps ready` | `tools ready` |  |
| `deps install` | `tools install` |  |
| `deps uninstall` | `tools remove` |  |
| `example-genome list` | `library examples` |  |
| `example-genome download` | `library examples --download` |  |
| `mygenomes list` | `library list` |  |
| `mygenomes show` | `library show` |  |
| `mygenomes scan` | `library scan` |  |
| `mygenomes import` | `library import` |  |
| `mygenomes add` | `library add` |  |
| `mygenomes remove` | `library remove` |  |
| `mygenomes set` | `library set` |  |
| `sample show` | `library facts` |  |
| `sample set` | `library facts set` |  |
| `sample unset` | `library facts unset` |  |
| `config` | `config` | Unchanged. |
| `report-issue` | `report-issue` | Unchanged. |
| `help` | `help` | Unchanged. |
| `lineage y-private` | `lineage y-private` | Unchanged. |
| `extract bam-subset` | `reads subset` |  |
| `vcf callability` | `health callability` |  |
| `vcf to-fasta` | `consensus apply` |  |
| `vcf trio` | `vcf trio` | Unchanged. |
| `vcf cnv` | `call cnv` |  |
| `vcf sv` | `call sv` |  |
| `vcf freebayes` | `call small --caller freebayes` |  |
| `vcf gatk` | `call small --caller gatk` |  |
| `vcf deepvariant` | `call small --caller deepvariant` |  |
| `vcf clair3` | `call small --caller clair3` |  |
| `vcf clair3-onnx` | `call clair3-onnx` | Later approved standalone ONNX workflow, not a call small caller or a dev command. |
| `vcf phase` | `call phase` |  |
| `vcf impute` | `call impute` |  |
| `vcf phylop` | `annotate phylop` |  |
| `vcf cadd` | `annotate cadd` |  |
| `vcf gerp` | `annotate gerp` |  |
| `vcf spliceai` | `annotate spliceai` |  |
| `vcf alphamissense` | `annotate alphamissense` |  |
| `vcf acmg` | `health acmg` |  |
| `vcf pharmcat` | `health pgx` |  |
| `vcf chain-annotate` | `annotate chain` |  |
| `bam sort` | `reads sort` |  |
| `bam index` | `reads index` |  |
| `bam unindex` | `reads unindex` |  |
| `bam unsort` | `reads unsort` |  |
| `bam to-cram` | `reads convert --to cram` |  |
| `bam to-bam` | `reads convert --to bam` |  |
| `bam unalign` | `reads convert --to fastq` |  |
| `bam identify` | `inspect build` |  |
| `bam merge` | `reads merge` |  |
| `bam to-ubam` | `reads convert --to ubam` |  |
| `qc fastp` | `qc fastp` | Unchanged. |
| `qc fastqc` | `qc fastqc` | Unchanged. |
| `qc multiqc` | `qc multiqc` | Unchanged. |
| `qc multiqc-metrics` | `qc multiqc --metrics-only` |  |
| `qc vcf` | `qc vcf` | Unchanged. |
| `qc relate` | `ancestry relate` |  |
| `qc ancestry` | `ancestry admixture` |  |
| `qc contamination` | `qc contamination` | Unchanged. |
| `qc roh` | `ancestry roh` |  |
| `qc fake-data` | `dev fake-data` |  |
| `fastq info` | `inspect` | Input format is detected by inspect. |
| `fastq archive` | `reads archive` |  |
| `fastq restore` | `reads restore` |  |
| `fastq merge` | `reads merge` |  |
| `fastq split` | `reads split` |  |
| `raw to-fasta` | `consensus cfasta` |  |
| `raw from-fasta` | `consensus to-gvcf` |  |
| `cohort summarize` | `cohort summarize` | Unchanged. |
| `cohort export-beacon` | `cohort export-beacon` | Unchanged. |
| `cohort export-burden` | `cohort export-burden` | Unchanged. |
| `repair ftdna-bam` | `reads repair` |  |
| `repair ftdna-vcf` | `vcf repair --source ftdna` |  |
| `analyze comprehensive` | `workflow run` |  |
| `analyze batch-gen` | `workflow batch` |  |
| `typing cyp2d6` | `health cyp2d6` |  |
| `typing hla` | `health hla` |  |
| `typing paraphase` | `health paralogs` |  |
| `typing smn` | `health smn` |  |
| `typing str` | `health repeats` |  |
| `typing target-cnv` | `health target-cnv` |  |
| `methylation pileup` | `methylation pileup` | Unchanged. |
| `methylation regions` | `methylation regions` | Unchanged. |
| `basecall` | `reads basecall` |  |
| `panel bed` | `health panel bed` |  |
| `panel check` | `health panel check` |  |
| `panel audit` | `health panel audit` |  |
| `pet-align` | `reads align --species cat/dog` |  |
| `sign create` | `sign create` | Unchanged. |
| `sign verify` | `sign verify` | Unchanged. |
| `score pgs` | `health pgs` |  |
| `lookup` | `lookup variant` |  |
| `report-delta` | `report diff` |  |
| `benchmark` | `dev benchmark` |  |
| `serve` | `serve` | Unchanged. |

## Later commands and saved-name mappings

| Old command | Current invocation | Notes |
| --- | --- | --- |
| `consensus dfasta` | `consensus cfasta` |  |
| `extract hirisplex-s` | `report hirisplex-s` |  |
| `mygenomes migrate` | `library migrate` |  |
| `raw compare` | `consensus compare` |  |
| `raw info` | `inspect` | Input format is detected by inspect. |
| `raw phase` | `consensus phase` |  |
| `ref haplogrep` | `data get haplogrep; data check haplogrep; data remove haplogrep` | Use the resource verb for the former download/check/delete action. |
| `ref library-delete` | `ref remove` |  |
| `ref library-list` | `ref list` |  |
| `ref yleaf` | `data get yleaf; data check yleaf; data remove yleaf` | Use the resource verb for the former download/check/delete action. |
| `sample detect-sex` | `library facts detect-sex` |  |
