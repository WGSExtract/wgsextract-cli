# Command name changes

This is the complete historical crosswalk for the 181 commands in
[#2181 (task-based command organisation)](https://github.com/WGSExtract/wgsextract-cli/issues/2181),
plus commands added or reconciled during implementation. It records **shipped
names**, not the original proposal. Unchanged commands are included so that
no original entry is omitted. Alternatives separated by semicolons select
different actions or inputs, not aliases; replace placeholders with your own values.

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

## All command names

The **Origin** column distinguishes the original 181 entries from the 11 later
saved-name mappings. Every changed row links its phase notes. Phase notes are
historical: this table resolves intermediate names to the current invocation.

| Old command | Current invocation | Origin | Shipped phase | Notes |
| --- | --- | --- | --- | --- |
| `info` | `inspect` | Original | [0.17.0](release-notes/v0.17.0.md#changed) | Input format is detected by inspect. |
| `info calculate-coverage` | `qc coverage` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `info coverage-sample` | `qc coverage --quick` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `info gene` | `lookup gene` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `info chip` | `microarray identify` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `microarray` | `microarray make` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `microarray compare` | `microarray compare` | Original | Unchanged | Unchanged. |
| `microarray merge` | `microarray merge` | Original | Unchanged | Unchanged. |
| `microarray liftover` | `microarray liftover` | Original | Unchanged | Unchanged. |
| `lineage y-haplogroup` | `lineage y` | Original | [0.15.0](release-notes/v0.15.0.md#changed) |  |
| `lineage y-str` | `lineage y-str` | Original | Unchanged | Unchanged. |
| `lineage mt-haplogroup` | `lineage mt` | Original | [0.15.0](release-notes/v0.15.0.md#changed) |  |
| `extract mito-fasta` | `consensus mt` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `extract mito-vcf` | `call mt` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `extract mt-bam` | `reads extract --region mt` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `extract ydna-bam` | `reads extract --region y` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `extract ydna-vcf` | `call y` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `extract y-mt-extract` | `reads extract --region ymt` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `extract unmapped` | `reads extract --region unmapped` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `extract custom` | `reads extract --region LOCUS; reads extract --gene GENE; reads extract --literal-region LOCUS` | Original | [0.17.0](release-notes/v0.17.0.md#changed) | Choose the selector matching the input; literal regions bypass gene lookup. |
| `extract region` | `reads region` | Original | [0.17.0](release-notes/v0.17.0.md#changed) | Later approved destination, not the original proposed split; retains the regional workflow. |
| `realign` | `reads realign` | Original | [0.15.0](release-notes/v0.15.0.md#changed) |  |
| `align` | `reads align` | Original | [0.15.0](release-notes/v0.15.0.md#changed) |  |
| `vcf snp` | `call small --caller bcftools --variants snp` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `vcf indel` | `call small --caller bcftools --variants indel` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `vcf call` | `call all` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `vcf annotate` | `annotate custom` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `vcf filter` | `vcf filter` | Original | Unchanged | Unchanged. |
| `vcf table` | `vcf export` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `vcf prepare` | `vcf repair` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `vcf compare` | `vcf compare` | Original | Unchanged | Unchanged. |
| `vcf clinvar` | `annotate clinvar` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `vcf revel` | `annotate revel` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `vcf gnomad` | `annotate gnomad` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `vcf sv-freq` | `annotate gnomad-sv` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `vcf pharmgkb` | `annotate pharmgkb` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `vcf regulatory` | `annotate regulatory` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `vcf gtex` | `annotate gtex` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `vcf info` | `inspect` | Original | [0.17.0](release-notes/v0.17.0.md#changed) | Input format is detected by inspect. |
| `vcf index` | `vcf index` | Original | Unchanged | Unchanged. |
| `vcf unindex` | `vcf unindex` | Original | Unchanged | Unchanged. |
| `vcf bgzf` | `vcf compress` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `vcf gvcf-to-vcf` | `vcf convert --to vcf` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `vcf merge` | `vcf merge` | Original | Unchanged | Unchanged. |
| `vcf variantqc` | `qc vcf --engine variantqc` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `vcf granite-qc` | `qc vcf --engine granite` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `vep download` | `data get vep` | Original | [Data](release-notes/unreleased/2181-data-group.md) | Choose the verb matching the former action; only supported actions are listed. |
| `vep verify` | `data check vep` | Original | [Data](release-notes/unreleased/2181-data-group.md) | Choose the verb matching the former action; only supported actions are listed. |
| `vep delete` | `data remove vep` | Original | [Data](release-notes/unreleased/2181-data-group.md) | Choose the verb matching the former action; only supported actions are listed. |
| `vep run` | `annotate vep` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `report` | `report make` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `ref aadr` | `data get aadr; data check aadr; data remove aadr` | Original | [Data](release-notes/unreleased/2181-data-group.md) | Choose the verb matching the former action; only supported actions are listed. |
| `ref ybrowse` | `data get ybrowse; data check ybrowse; data remove ybrowse` | Original | [Data](release-notes/unreleased/2181-data-group.md) | Choose the verb matching the former action; only supported actions are listed. |
| `ref somalier` | `data get somalier; data check somalier; data remove somalier` | Original | [Data](release-notes/unreleased/2181-data-group.md) | Choose the verb matching the former action; only supported actions are listed. |
| `ref ancestry` | `data get ancestry; data check ancestry; data remove ancestry` | Original | [Data](release-notes/unreleased/2181-data-group.md) | Choose the verb matching the former action; only supported actions are listed. |
| `ref gnomad-sv` | `data get gnomad-sv; data check gnomad-sv; data remove gnomad-sv` | Original | [Data](release-notes/unreleased/2181-data-group.md) | Choose the verb matching the former action; only supported actions are listed. |
| `ref imputation` | `data get imputation; data check imputation; data remove imputation` | Original | [Data](release-notes/unreleased/2181-data-group.md) | Choose the verb matching the former action; only supported actions are listed. |
| `ref download` | `ref get --url URL` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `ref index` | `ref index` | Original | Unchanged | Unchanged. |
| `ref clair3-onnx` | `tools model clair3-onnx` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `ref dense-sa` | `ref index --dense-sa` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `ref count-ns` | `ref check --count-ns` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `ref verify` | `ref check` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `ref library` | `ref list; ref get; ref remove` | Original | [0.17.0](release-notes/v0.17.0.md#changed) | Choose the verb matching the former list/get/delete action. |
| `ref status` | `ref status` | Original | Unchanged | Ordinary genome status is unchanged. Dataset verification uses `data check DATASET`; see the status-option reconciliation above. |
| `ref recheck` | `data recheck` | Original | [Data](release-notes/unreleased/2181-data-group.md) | Rechecks annotation and analysis datasets. |
| `ref test-genome` | `library examples list --test-genome` | Original | [0.17.0](release-notes/v0.17.0.md#changed) | The 0.17.0 name was a flag of `library examples`; use `get` or `remove` for its install and delete modes. |
| `ref needs` | `tools needs` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `ref gene-map` | `data get gene-map; data check gene-map; data remove gene-map` | Original | [Data](release-notes/unreleased/2181-data-group.md) | Choose the verb matching the former action; only supported actions are listed. |
| `ref cytobands` | `data get cytobands; data check cytobands; data remove cytobands` | Original | [Data](release-notes/unreleased/2181-data-group.md) | Choose the verb matching the former action; only supported actions are listed. |
| `ref regulatory` | `data get regulatory; data check regulatory; data remove regulatory` | Original | [Data](release-notes/unreleased/2181-data-group.md) | Choose the verb matching the former action; only supported actions are listed. |
| `ref gtex` | `data get gtex; data check gtex` | Original | [Data](release-notes/unreleased/2181-data-group.md) | Choose the verb matching the former action; only supported actions are listed. |
| `ref clinvar` | `data get clinvar; data check clinvar; data remove clinvar` | Original | [Data](release-notes/unreleased/2181-data-group.md) | Choose the verb matching the former action; only supported actions are listed. |
| `ref dbsnp` | `data get dbsnp; data check dbsnp; data remove dbsnp` | Original | [Data](release-notes/unreleased/2181-data-group.md) | Choose the verb matching the former action; only supported actions are listed. |
| `ref revel` | `data get revel; data check revel; data remove revel` | Original | [Data](release-notes/unreleased/2181-data-group.md) | Choose the verb matching the former action; only supported actions are listed. |
| `ref phylop` | `data get phylop; data check phylop; data remove phylop` | Original | [Data](release-notes/unreleased/2181-data-group.md) | Choose the verb matching the former action; only supported actions are listed. |
| `ref gnomad` | `data get gnomad; data check gnomad; data remove gnomad` | Original | [Data](release-notes/unreleased/2181-data-group.md) | Choose the verb matching the former action; only supported actions are listed. |
| `ref spliceai` | `data get spliceai; data check spliceai; data remove spliceai` | Original | [Data](release-notes/unreleased/2181-data-group.md) | Choose the verb matching the former action; only supported actions are listed. |
| `ref alphamissense` | `data get alphamissense; data check alphamissense; data remove alphamissense` | Original | [Data](release-notes/unreleased/2181-data-group.md) | Choose the verb matching the former action; only supported actions are listed. |
| `ref pharmgkb` | `data get pharmgkb; data check pharmgkb; data remove pharmgkb` | Original | [Data](release-notes/unreleased/2181-data-group.md) | Choose the verb matching the former action; only supported actions are listed. |
| `ref cadd` | `data get cadd; data check cadd; data remove cadd` | Original | [Data](release-notes/unreleased/2181-data-group.md) | Choose the verb matching the former action; only supported actions are listed. |
| `ref gerp` | `data get gerp; data check gerp; data remove gerp` | Original | [Data](release-notes/unreleased/2181-data-group.md) | Choose the verb matching the former action; only supported actions are listed. |
| `ref bootstrap` | `data get bootstrap` | Original | [Data](release-notes/unreleased/2181-data-group.md) | Choose the verb matching the former action; only supported actions are listed. |
| `ref acmg-data` | `data get acmg-data; data check acmg-data; data remove acmg-data` | Original | [Data](release-notes/unreleased/2181-data-group.md) | Choose the verb matching the former action; only supported actions are listed. |
| `ref microarray-targets` | `data check microarray-targets; data remove microarray-targets` | Original | [Data](release-notes/unreleased/2181-data-group.md) | Choose the verb matching the former action; only supported actions are listed. |
| `deps check` | `tools check` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `deps list` | `tools list` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `deps ready` | `tools ready` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `deps install` | `tools get` | Original | [0.17.0](release-notes/v0.17.0.md#changed) | The 0.17.0 name was `tools install`. |
| `deps uninstall` | `tools remove` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `example-genome list` | `library examples list` | Original | [0.17.0](release-notes/v0.17.0.md#changed) | The 0.17.0 name was `library examples`. |
| `example-genome download` | `library examples get` | Original | [0.17.0](release-notes/v0.17.0.md#changed) | The 0.17.0 name was a flag of `library examples`. |
| `mygenomes list` | `library list` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `mygenomes show` | `library show` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `mygenomes scan` | `library scan` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `mygenomes import` | `library import` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `mygenomes add` | `library add` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `mygenomes remove` | `library remove` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `mygenomes set` | `library set` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `sample show` | `library facts show` | Original | [0.17.0](release-notes/v0.17.0.md#changed) | The 0.17.0 name was `library facts`. |
| `sample set` | `library facts set` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `sample unset` | `library facts unset` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `config` | `config` | Original | Unchanged | Unchanged. |
| `report-issue` | `report-issue` | Original | Unchanged | Unchanged. |
| `help` | `help` | Original | Unchanged | Unchanged. |
| `lineage y-private` | `lineage y-private` | Original | Unchanged | Unchanged. |
| `extract bam-subset` | `reads subset` | Original | [0.15.0](release-notes/v0.15.0.md#changed) |  |
| `vcf callability` | `health callability` | Original | [0.15.0](release-notes/v0.15.0.md#changed) |  |
| `vcf to-fasta` | `consensus apply` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `vcf trio` | `vcf trio` | Original | Unchanged | Unchanged. |
| `vcf cnv` | `call cnv` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `vcf sv` | `call sv` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `vcf freebayes` | `call small --caller freebayes` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `vcf gatk` | `call small --caller gatk` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `vcf deepvariant` | `call small --caller deepvariant` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `vcf clair3` | `call small --caller clair3` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `vcf clair3-onnx` | `call clair3-onnx` | Original | [0.17.0](release-notes/v0.17.0.md#changed) | Later approved standalone ONNX workflow, not a call small caller or a dev command. |
| `vcf phase` | `call phase` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `vcf impute` | `call impute` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `vcf phylop` | `annotate phylop` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `vcf cadd` | `annotate cadd` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `vcf gerp` | `annotate gerp` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `vcf spliceai` | `annotate spliceai` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `vcf alphamissense` | `annotate alphamissense` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `vcf acmg` | `health acmg` | Original | [0.15.0](release-notes/v0.15.0.md#changed) |  |
| `vcf pharmcat` | `health pgx` | Original | [0.15.0](release-notes/v0.15.0.md#changed) |  |
| `vcf chain-annotate` | `annotate chain` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `bam sort` | `reads sort` | Original | [0.15.0](release-notes/v0.15.0.md#changed) |  |
| `bam index` | `reads index` | Original | [0.15.0](release-notes/v0.15.0.md#changed) |  |
| `bam unindex` | `reads unindex` | Original | [0.15.0](release-notes/v0.15.0.md#changed) |  |
| `bam unsort` | `reads unsort` | Original | [0.15.0](release-notes/v0.15.0.md#changed) |  |
| `bam to-cram` | `reads convert --to cram` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `bam to-bam` | `reads convert --to bam` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `bam unalign` | `reads convert --to fastq` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `bam identify` | `inspect build` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `bam merge` | `reads merge` | Original | [0.15.0](release-notes/v0.15.0.md#changed) |  |
| `bam to-ubam` | `reads convert --to ubam` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `qc fastp` | `qc fastp` | Original | Unchanged | Unchanged. |
| `qc fastqc` | `qc fastqc` | Original | Unchanged | Unchanged. |
| `qc multiqc` | `qc multiqc` | Original | Unchanged | Unchanged. |
| `qc multiqc-metrics` | `qc multiqc --metrics-only` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `qc vcf` | `qc vcf` | Original | Unchanged | Unchanged. |
| `qc relate` | `ancestry relate` | Original | [0.15.0](release-notes/v0.15.0.md#changed) |  |
| `qc ancestry` | `ancestry admixture` | Original | [0.15.0](release-notes/v0.15.0.md#changed) |  |
| `qc contamination` | `qc contamination` | Original | Unchanged | Unchanged. |
| `qc roh` | `ancestry roh` | Original | [0.15.0](release-notes/v0.15.0.md#changed) |  |
| `qc fake-data` | `dev fake-data` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `fastq info` | `inspect` | Original | [0.17.0](release-notes/v0.17.0.md#changed) | Input format is detected by inspect. |
| `fastq archive` | `reads archive` | Original | [0.15.0](release-notes/v0.15.0.md#changed) |  |
| `fastq restore` | `reads restore` | Original | [0.15.0](release-notes/v0.15.0.md#changed) |  |
| `fastq merge` | `reads merge` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `fastq split` | `reads split` | Original | [0.15.0](release-notes/v0.15.0.md#changed) |  |
| `raw to-fasta` | `consensus cfasta` | Original | [0.17.0](release-notes/v0.17.0.md#changed) | The 0.17.0 name was consensus dfasta; the [cFASTA notes](release-notes/unreleased/2883-cfasta-part-1.md) record the current name. |
| `raw from-fasta` | `consensus to-gvcf` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `cohort summarize` | `cohort summarize` | Original | Unchanged | Unchanged. |
| `cohort export-beacon` | `cohort export-beacon` | Original | Unchanged | Unchanged. |
| `cohort export-burden` | `cohort export-burden` | Original | Unchanged | Unchanged. |
| `repair ftdna-bam` | `reads repair` | Original | [0.15.0](release-notes/v0.15.0.md#changed) |  |
| `repair ftdna-vcf` | `vcf repair --source ftdna` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `analyze comprehensive` | `workflow run` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `analyze batch-gen` | `workflow batch` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `typing cyp2d6` | `health cyp2d6` | Original | [0.15.0](release-notes/v0.15.0.md#changed) |  |
| `typing hla` | `health hla` | Original | [0.15.0](release-notes/v0.15.0.md#changed) |  |
| `typing paraphase` | `health paralogs` | Original | [0.15.0](release-notes/v0.15.0.md#changed) |  |
| `typing smn` | `health smn` | Original | [0.15.0](release-notes/v0.15.0.md#changed) |  |
| `typing str` | `health repeats` | Original | [0.15.0](release-notes/v0.15.0.md#changed) |  |
| `typing target-cnv` | `health target-cnv` | Original | [0.15.0](release-notes/v0.15.0.md#changed) |  |
| `methylation pileup` | `methylation pileup` | Original | Unchanged | Unchanged. |
| `methylation regions` | `methylation regions` | Original | Unchanged | Unchanged. |
| `basecall` | `reads basecall` | Original | [0.15.0](release-notes/v0.15.0.md#changed) |  |
| `panel bed` | `health panel bed` | Original | [0.15.0](release-notes/v0.15.0.md#changed) |  |
| `panel check` | `health panel check` | Original | [0.15.0](release-notes/v0.15.0.md#changed) |  |
| `panel audit` | `health panel audit` | Original | [0.15.0](release-notes/v0.15.0.md#changed) |  |
| `pet-align` | `reads align --species cat; reads align --species dog` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `sign create` | `sign create` | Original | Unchanged | Unchanged. |
| `sign verify` | `sign verify` | Original | Unchanged | Unchanged. |
| `score pgs` | `health pgs` | Original | [0.15.0](release-notes/v0.15.0.md#changed) |  |
| `lookup` | `lookup variant` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `report-delta` | `report diff` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `benchmark` | `dev benchmark` | Original | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `serve` | `serve` | Original | Unchanged | Unchanged. |
| `consensus dfasta` | `consensus cfasta` | Later | [cFASTA](release-notes/unreleased/2883-cfasta-part-1.md) | Renamed from diploid FASTA to consensus FASTA. |
| `extract hirisplex-s` | `report hirisplex-s` | Later | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `mygenomes migrate` | `library migrate` | Later | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `raw compare` | `consensus compare` | Later | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `raw info` | `inspect` | Later | [0.17.0](release-notes/v0.17.0.md#changed) | Input format is detected by inspect. |
| `raw phase` | `consensus phase` | Later | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `ref haplogrep` | `data get haplogrep; data check haplogrep; data remove haplogrep` | Later | [Data](release-notes/unreleased/2181-data-group.md) | Choose the verb matching the former action; only supported actions are listed. |
| `ref library-delete` | `ref remove` | Later | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `ref library-list` | `ref list` | Later | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `ref yleaf` | `data get yleaf; data check yleaf; data remove yleaf` | Later | [Data](release-notes/unreleased/2181-data-group.md) | Choose the verb matching the former action; only supported actions are listed. |
| `sample detect-sex` | `library facts detect-sex` | Later | [0.17.0](release-notes/v0.17.0.md#changed) |  |
| `library examples` | `library examples list` | Later | [Get and remove](release-notes/unreleased/3074-command-spellings.md) | Use `library examples get` for `--download` and `library examples remove` for `--test-genome --delete`. |
| `library facts` | `library facts show` | Later | [Get and remove](release-notes/unreleased/3074-command-spellings.md) |  |
| `tools install` | `tools get` | Later | [Get and remove](release-notes/unreleased/3074-command-spellings.md) |  |
