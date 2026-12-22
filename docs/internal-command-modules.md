# Internal task-module migration

Public task names and typed API facades have already shipped. This inventory
tracks internal implementation paths for
[#2836 (remaining command-module moves)](https://github.com/WGSExtract/wgsextract-cli/issues/2836),
without adding public aliases or changing command behavior. The historical
[command-name crosswalk](command-name-changes.md) covers public names separately.

## Moved single-domain implementations

| Task | Implementation modules |
| --- | --- |
| Reads | `commands/reads/align.py`, `realign.py`, `basecall.py`, `pet.py`, `files.py`, `fastq.py`, `fastq_sets.py`, `_merge.py`, `_ubam.py` |
| Workflow | `commands/workflow/run.py`, `_results.py`, `_sample.py`, `_types.py`, `_workflows.py` |
| Tools | `commands/tools/manage.py`, `_status.py`, `needs.py` |
| Library | `commands/library/manage.py`, `facts.py`, `examples.py`, `mini_genome.py` |
| Data resources | `commands/data_resources/datasets.py`, `status.py`, `acmg_data.py`, `cytobands.py`, `gtex.py`, `recheck.py`, `regulatory.py`, `vep.py`, `vep_rs_cache.py` |
| Developer synthetic data | `commands/dev/fake_data_cmd.py`, `fake_data.py`, `bam_writer.py` |
| Dev benchmarks | `commands/dev/benchmark/` (runner, datasets, execution, reports and supporting benchmark mechanics) |
| Consensus | `commands/consensus/compare.py`, `phase.py` |
| Inspect | `commands/inspect/` (polymorphic runner, alignment and VCF inspection, format readers and shared alignment reporting helpers) |
| Microarray | `commands/microarray/` (make, identify, compare, merge, liftover and VCF export, with combined-kit, CHM13, output and reuse mechanics) |
| Lookup | `commands/lookup/variant.py`, `gene.py` |
| Annotation support | `commands/annotate/bigwig_scores.py`, `resource_ref_check.py`, `annotation_helpers.py`, `matching.py`, `matching_tables.py`, `resource_cache.py` |
| VCF QC engines | `commands/qc/vcf_tools.py` |
| Reads parameter implementation | `api/_specs/reads/_alignment.py` (shared alignment fields; no public BAM API module) |

Imports, lazy registration targets, generator inputs, test monkeypatch targets,
and platform-selection paths use these destinations. The public `api.reads`,
`api.workflow`, `api.tools`, `api.library`, `api.consensus` and `api.inspect`
facades retain their names and parameter exports. The `api.dev.benchmark` facade
and `dev benchmark` CLI retain their parameters and dispatch to
`commands/dev/benchmark/runner.py`. Benchmark subprocess setup retains its
package-directory lookup and loaded execution-module overrides.

## Split mixed-domain implementations

| Boundary | Implementation modules |
| --- | --- |
| Inspection and coverage QC | `commands/inspect/` owns inspection; `commands/qc/coverage.py`, `bins.py` and `targets.py` own coverage entrypoints and reports. `inspect/runner.py` retains the shared alignment setup and reporting workflow, and `inspect/render.py` retains shared rendering and coverage-sampling mechanics without duplication. |
| Read extraction | `commands/reads/extract.py` owns extraction and subset runners; `commands/reads/region.py` owns regional BAM/VCF/FASTA exports with `_locus.py`, `_poz.py`, `_ybrowse.py` and `_yfull.py` beside it. |
| Regional calling and consensus | `commands/call/extract.py` owns mitochondrial/Y calls; `commands/consensus/mt.py` owns mitochondrial consensus. `commands/_extract_common.py` retains shared setup, regional extraction, publication and haploid calling mechanics; `commands/_extract_helpers.py` retains alignment/FASTQ staging helpers. |
| Read-name repair | `commands/reads/repair.py` owns SAM stdin and BAM/CRAM file runners. |
| VCF repair | `commands/vcf/repair_ftdna.py` owns FTDNA stdin and VCF/BCF file runners; `commands/vcf/_ftdna.py` holds FILTER rewriting beside generic `commands/vcf/repair.py`. |
| Shared repair mechanics | `commands/_repair_common.py` retains staging/publication, result recording, pipe-mode JSON checks and subprocess error tails without either task runner. |
| Report workflows | `commands/report/hirisplex.py` owns the local HIrisPlex-S export; `commands/report/make.py` and `commands/report/diff.py` own report creation and semantic comparison. |
| Small-variant callers | `commands/call/gatk.py` and `freebayes.py` own their runners; `gatk_scatter.py` and `_gatk_gather.py` retain GATK scatter and bounded gathering beside the GATK runner. `commands/call/setup.py` owns shared setup, reference staging and record publication used by other callers; `bcftools.py` owns small-variant calling, `commands/annotate/custom.py` owns custom annotation, and `commands/vcf/inputs.py` owns VCF input dispatch; VCF naming, ploidy partitioning and contig-calling mechanics remain format helpers without duplication. |
| Clair3 ONNX | `commands/call/clair3_onnx.py` owns tensor inference; `commands/tools/model_clair3_onnx.py` owns model export. `commands/_clair3_onnx_common.py` retains shared validation and isolated worker execution. |

`BedTarget` now lives in `commands/qc/targets.py`; its former defining module
`commands/info/targets.py` retains an import-only pickle compatibility export.
No parameter declarations moved in the inspect/QC split.

Microarray identification and gene lookup now live beside their task runners,
without module/package shadowing. The public microarray and lookup facades and
CLI invocations are unchanged. `Unit` lives in `commands/microarray/reuse.py`;
`commands/_microarray/reuse.py` retains its import-only pickle export.
All moved runner annotations retain runtime bindings.

Extraction CLI registration, API runner imports and reference-checksum probes use the task-owned modules. No public parameter declarations moved; shared helper classes retain their defining module and runtime annotation bindings.

Both stdin pipelines and the public `api.reads.repair` / `api.vcf.repair`
facades are unchanged. Static selector dependencies follow the updated imports
and lazy registration targets; repair and report have no separate platform override maps.
The report CLI and `api.report` facades retain their existing invocations,
parameter types and behavior. The ONNX CLI and `api.call` / `api.tools` facades
also retain their invocations and parameter types; ARM64 platform selection
tracks both task runners and their shared support module.

## Tools readiness and dataset release rechecks (part 24)

`commands/tools/needs.py` owns `tools needs` and its checked-command parsing
and configuration helpers. `commands/data_resources/recheck.py` owns the
`data recheck` runner. These implementations formerly lived under `commands/ref/`
but do not manage reference genomes. Their core reference-readiness and release
comparison mechanics remain shared, without duplication.

The two former modules retain only import-only pickle lookups for their moved
functions. CLI registration, API runner imports, data dispatch and command
readiness use the task-owned implementations. Direct test imports and dependency
guards follow the real bindings. Former-path pickle identities and round-trips,
tracked consumer references (including dotted-string monkeypatches) and literal
selector paths are covered by the move tests. Runtime annotations, function-local
imports, tool arguments, CLI/help output and public declarations are unchanged.
This slice does not alter the library examples or bigWig annotation moves in
parts 22–23.

## Split private parameter declarations

Extraction fields live in `api/_specs/reads/extract.py`, `api/_specs/call.py`
and `api/_specs/consensus.py`, matching reads extraction, mitochondrial/Y
calling and mitochondrial consensus. `api/_specs/_extract_common.py` retains
the shared alignment fields and Y-contig selection mechanics.

Clair3 ONNX calling and model-export parameters live in
`api/_specs/call_clair3_onnx.py` and `api/_specs/tools_model_clair3_onnx.py`;
`api/_specs/_clair3_onnx_common.py` retains their shared stage field. The
separate ONNX modules preserve evaluated annotations. Public parameter exports
and field definitions are unchanged. Root lazy exports, CLI registration, server spec-only loaders and
the ONNX workflow path filters use the task-owned declarations.

Calling declarations formerly in `api/vcf_specs/calling.py` now live in
`api/_specs/call_variants.py`, including `CallImputeParams` from the file specs.
Annotation declarations formerly in `api/vcf_specs/annotations.py` now live
in `api/_specs/annotate.py`, including `AnnotateCustomParams` from the file
specs. `ConsensusApplyParams` and its haplotype choices live in the existing
`api/_specs/consensus.py`. Shared VCF field factories remain in
`api/vcf_specs/shared.py`; VCF file handling, comparison and site-evidence
specs remain under their format name. All moved declarations retain their
postponed annotation representations and runtime constructor type bindings.
Public facades, root lazy exports, CLI registration and server spec-only
loaders use the task-owned declarations. No workflow path filter or explicit
platform-selector entry referred to these retired spec paths.

Part 13 is complete: reference parameters live in `api/_specs/ref.py`, with
shared library mechanics in `api/_specs/_ref_library.py`. Public facades, CLI
registration, server spec-only loaders and reference consumers use these
modules. The former `api/_ref_genomes.py` and `api/_ref_library.py` retain
import-only pickle compatibility exports; runtime annotations still resolve.

Parts 12–16 are complete: small-variant callers and custom annotation (12),
reference parameter declarations (13), private server read conversion (14),
VEP data resources (15), and the ACMG, cytoband, GTEx and regulatory dataset
runners (16).

## Remaining internal work

The post-part-28 inventory still finds three task boundaries to move. These
are proposed follow-up slices, not completed moves; each needs import, API,
selection, pickle and regeneration checks.

| Current implementation | Proposed task destination and callers | Size and risk |
| --- | --- | --- |
| `commands/qc/fake_data_cmd.py`, `fake_data.py`, `bam_writer.py` | Move together under `commands/dev/`. The dev CLI and API currently dispatch through the lazy `commands.qc` exports; dev benchmarks also import the fake contig helper. | 947 lines, 16 functions. Preserve deterministic synthetic reads/variants, reference-backed sequence fetching, subprocess streaming and real test patch bindings. |
| `commands/vcf/info.py` | `commands/inspect/vcf.py`; the inspect dispatcher calls this complete VCF inspection runner. | 336 lines, 7 functions. Preserve bounded unindexed scans, indexed counts, build/model detection and rendering. |
| `commands/vcf/qc_tools.py` | `commands/qc/vcf_tools.py`; the QC dispatcher calls its DISCVRSeq and granite runners. | 488 lines, 12 functions. Preserve temporary inputs, pedigree handling, diploid fallback and report publication. |

No remaining retired-domain API implementation was found: concrete declarations
and facades use the task groups, with VCF-format fields and reference-library
helpers retained under their existing shared owners. Former API definition
paths are import-only pickle lookups, not public aliases.

Calling and annotation moves through parts 27–28 are complete. Actual VCF-format
helpers remain in `commands/vcf/`, including shared ploidy and reference-evidence
mechanics; they must not be duplicated into each caller. The historical
[command-name table](command-name-changes.md#all-command-names) now checks
all original and later mappings against the migration table and live catalog.
That public-name coverage does not complete the three internal moves above.


| Current implementation | Task destination or boundary still to extract |
| --- | --- |
| Remaining `commands/vcf/` runners and mixed helpers | GATK, FreeBayes, bcftools small-variant calling and custom annotation are split, as are Clair3 and DeepVariant (parts 19–20) and the bcftools contig-calling and cleanup helpers (part 21); bigWig scoring, resource/reference concordance, annotation preparation, matching, table adapters and normalized-resource caching are annotation-owned (parts 23, 27–28); VCF inspection is inspect-owned (part 30). Retain actual VCF-format helpers in `commands/vcf/` without duplicating shared machinery; these moves do not complete the other remaining boundaries or the historical rename table. |

Format names such as BAM, FASTQ and VCF remain valid for actual file-format
helpers; only retired task/domain ownership needs changing. Internal function
names and message-catalog keys have not been renamed merely for spelling.
The saved-name table remains solely in the one-time migration module; its
version and rewriting behavior are unchanged.

The GATK/FreeBayes split changes no public classes or parameter declarations,
so it introduces no new former-module pickle exports. Runtime parameter
bindings, scatter helper script lookup and function-local imports are preserved.

The mixed VCF basic module now contains only import-only former-definition
lookups for pickle compatibility. Caller setup and custom annotation retain
runtime annotation bindings; CLI and API imports use the task-owned runners.

Part 14 is complete: private server read-conversion operations live in
`api/_server_reads.py`, with
job parameters in `api/_specs/_server_reads.py`. Server runner discovery,
spec-only loaders and path checks use these modules. The existing
`bam/verify-conversion` and `bam/remove-source` operation names, validation and
removal confirmation behavior are unchanged. Former `_server_bam` modules
retain import-only class and function exports for pickle compatibility; runtime
annotations still resolve in the task-owned modules.

## Part 17: VCF specification boundary complete

The `api/vcf_specs/` inventory row is closed. The package now owns VCF-format
parameter declarations and reusable field helpers, not the retired calling,
annotation or consensus task implementations. No further module move is needed.

| Module | Ownership evidence | Decision |
| --- | --- | --- |
| [`files.py`](../src/wgsextract_cli/api/vcf_specs/files.py) | Defines index, unindex, compress, sort, convert, merge, filter, export, repair and trio parameters, all with `COMMAND = "vcf …"`. Conversion removes gVCF reference blocks; export reads existing annotations rather than running an annotator. `VcfTrioParams` describes the retained `vcf trio` operation, including its joint-calling input mode. | Retain VCF file operations. The [command-name crosswalk](command-name-changes.md#all-command-names) explicitly keeps `vcf trio` under VCF; its BAM/CRAM input mode does not create a new task destination. |
| [`compare.py`](../src/wgsextract_cli/api/vcf_specs/compare.py) | `VcfCompareParams.COMMAND` is `vcf compare`; inputs are labelled local VCF, gVCF or BCF callsets. It selects normalized alleles and concordance/partition outputs, not consensus sequences. | Retain VCF comparison, as the crosswalk requires; do not move it to `consensus`. |
| [`site_evidence.py`](../src/wgsextract_cli/api/vcf_specs/site_evidence.py) | `VcfSiteEvidenceParams.COMMAND` is `vcf site-evidence`. It accepts a sites file and either alignment or gVCF evidence, and reports SNP evidence without assigning genotypes. | Retain site evidence beside VCF operations; accepting reads does not make this a variant caller. |
| [`shared.py`](../src/wgsextract_cli/api/vcf_specs/shared.py) | Provides VCF input/output fields, resource/score/region field factories and reference-evidence choices. Consumers include task-owned calling, annotation and consensus specs, plus QC and health specs. Caller-specific region parsers and `_AnnotatorParams` are reusable field mechanics, not concrete command declarations or runners. | Retain shared mechanics without duplicating them into task modules. |
| [`calling.py`](../src/wgsextract_cli/api/vcf_specs/calling.py), [`annotations.py`](../src/wgsextract_cli/api/vcf_specs/annotations.py) | Contain only a docstring and import-only former-definition exports from `api/_specs/call_variants.py` and `api/_specs/annotate.py`. `files.py` likewise imports the former `CallImputeParams`, `AnnotateCustomParams` and `ConsensusApplyParams` definitions. | Retain pickle compatibility lookups, not task implementations. |
| [`__init__.py`](../src/wgsextract_cli/api/vcf_specs/__init__.py) | Contains only the package docstring; it neither registers commands nor imports task implementations. | Retain the lightweight format-helper package. |

The public [`api.vcf`](../src/wgsextract_cli/api/vcf.py) facade and
[`cli/registration/vcf.py`](../src/wgsextract_cli/cli/registration/vcf.py) use
these VCF declarations. Concrete calling, annotation and consensus declarations
remain in `api/_specs/call_variants.py`, `api/_specs/annotate.py` and
`api/_specs/consensus.py`, consumed by their own public facades and registrations.
The existing `test_task_parameter_pickle_compatibility` tests cover the
former-definition imports; `test_vcf_basic`, `test_vcf_compare`,
`test_site_evidence`, `test_trio_vcfs` and `test_trio_gvcfs` exercise the retained
VCF operations. This audit changes only the inventory: declarations, imports,
runtime annotations, selectors, generated references, pickle identities and the
one-time saved-name migration remain unchanged.

## VEP data resources (part 15)

`commands/data_resources/vep.py` owns VEP cache get, check and remove operations
and the chromosome-prefix staging used by annotation. `vep_rs_cache.py` owns
the vep-rs transcript cache build and verification. Shared dataset inventory
and verification remain in `commands/ref/managed_resources.py`; parts 16 and 25
completed the remaining reference dataset implementation moves.

`commands/data.py` remains the data task runner: turning it into a package would
collide with the existing module, and restoring former function pickle lookups
in the package initializer would violate the docstring-only initializer rule.
The data-resource package initializer contains only its docstring. The former
VEP modules retain import-only pickle exports for all moved functions and their
existing core-object exports. Data and annotation runners, mutation inputs and
tests use the new modules; parameter types are bound at runtime.

## Data-resource dataset runners (part 16)

| Boundary | Implementation modules |
| --- | --- |
| Annotation datasets | `commands/data_resources/acmg_data.py`, `cytobands.py`, `gtex.py` and `regulatory.py` own the `data get`, `check` and `remove` runners, separately from reference-genome management. |

The four former `commands/ref/` modules retain only import-only pickle
lookups for every moved function. The data dispatcher and direct test imports
use the data-resource implementations; parameter declarations and runtime
annotation bindings are unchanged. Shared reference-library inventory,
verification and removal support stays in its existing modules.

## Reference-genome boundary audit and split (part 18)

Catalog genome installation and removal now live in `commands/ref/genomes.py`.
Part 25 subsequently moved the remaining concrete dataset runners to
`commands/data_resources/datasets.py`, leaving `library_commands.py` import-only.
Part 26 split the mixed `status.py` entrypoints into reference and data owners,
with shared library reporting in `ref/library_status.py`. No parameter declarations
moved in these slices.

| Module | Ownership evidence | Decision |
| --- | --- | --- |
| [`genomes.py`](../src/wgsextract_cli/commands/ref/genomes.py) | `run_get` and `run_remove` accept `RefGetParams` and `RefRemoveParams`; their helpers select catalog entries, try mirrors, record FASTA/sidecar outputs and remove a genome's files. | Own `ref get` and `ref remove`, extracted from `library_commands.py`. API calls and lazy CLI registration use this module. |
| [`core_commands.py`](../src/wgsextract_cli/commands/ref/core_commands.py), [`dense_sa.py`](../src/wgsextract_cli/commands/ref/dense_sa.py) | Own reference FASTA index/check/list operations and optional dense suffix-array indexing. Listing also reports related annotation availability. | Retain reference task runners and their reference-processing helpers; no duplicate indexing or download implementation. |
| [`library_commands.py`](../src/wgsextract_cli/commands/ref/library_commands.py) | Contains only former-definition imports for genome and dataset functions, CLI handlers and the dataset parameter union. Part 25 moved all 29 dataset definitions to [`data_resources/datasets.py`](../src/wgsextract_cli/commands/data_resources/datasets.py). | Retain pickle lookups, not active dispatch targets. The data-owned implementation handles AADR, ancestry, Somalier, lineage trees, imputation, yBrowse, gene maps, annotation resources, bootstrap and microarray targets. The shared `_library` resolver retains one definition in `ref/genomes.py`, reused by dataset runners. |
| [`managed_resources.py`](../src/wgsextract_cli/commands/ref/managed_resources.py), [`library_status.py`](../src/wgsextract_cli/commands/ref/library_status.py) | Inventory, byte accounting, bootstrap/annotation verification and status building report the shared reference library. Part 26 separated reference entrypoints into `ref/status_runner.py` and the data adapter into `data_resources/status.py`. | Retain shared library support once. The former `ref/status.py` holds only import-only compatibility exports, not active dispatch targets. |
| `mini_genome.py` | Contains only the former-definition import from `commands/library/mini_genome.py` (part 22). | Retain the pickle lookup; shared dataset mechanics remain in `core/mini_genome.py`. |
| `needs.py`, `recheck.py` | Contain only former-definition imports from `commands/tools/` and `commands/data_resources/`, respectively, completed in part 24. | Retain pickle compatibility lookups, not task implementations. |
| `acmg_data.py`, `cytobands.py`, `gtex.py`, `regulatory.py` | Contain only former-definition imports from `commands/data_resources/`, completed in part 16. | Retain pickle compatibility lookups, not dataset implementations. |
| [`__init__.py`](../src/wgsextract_cli/commands/ref/__init__.py) | Empty initializer, with no runtime imports or registration. | Retain the lightweight task package; this slice adds no package initializer. |

The moved functions retain runtime annotations and former-module pickle
resolution, covered by `test_task_parameter_pickle_compatibility`. No classes
or module-level TypeVars were defined in the extracted block. The command tests
and online-only checksum/planning tests patch the task-owned catalog bindings;
`test_ci_selection` verifies those consumers follow the new literal source path.
`test_command_renames` checks former-definition exports and scans Python and
non-Python consumers; part 25 subsequently retired the remaining dataset
implementations.
Public invocations, generated references, the Ruff ratchet, the phase guard and
the one-time saved-name migration are unchanged.


## Clair3 calling (part 19)

`commands/call/clair3.py` owns the Clair3 small-variant runner, with
`clair3_models.py`, `clair3_runtime.py` and `clair3_readiness.py` beside it.
The four former VCF modules contain only import-only compatibility exports;
all moved functions and classes retain their former pickle lookups. Calling,
model export, readiness, server preflight and reference-checksum consumers use
the task-owned modules. The relative model-manifest lookup retains the same
package depth, runtime parameter annotations remain bound, and ARM64 selection
follows the new paths. CLI registration and public parameter declarations are
unchanged. DeepVariant and the bcftools contig-calling and cleanup helpers are
also split (parts 20–21); annotation support subsequently moved in parts 23
and 27–28. Actual VCF-format helpers remain in `commands/vcf/`.


## DeepVariant calling (part 20)

`commands/call/deepvariant.py` owns the DeepVariant small-variant runner, with
`deepvariant_readiness.py` and the `deepvariant_pipeline/` model, resource and
stage helpers beside it. The five former VCF implementation modules retain
only import-only compatibility exports for moved definitions, constants and
existing explicit helper aliases. Calling dispatch, readiness, server preflight,
reference-checksum consumers and behavior tests use the task-owned modules.
VCF naming, ploidy and reference-evidence helpers stay under `commands/vcf/`,
including function-local imports. Runtime parameter annotations remain bound,
ARM64 selection follows the moved paths, and CLI and public parameter declarations
are unchanged.


## bcftools calling helpers (part 21)

`commands/call/contig_calling.py` owns bcftools worker allocation, calling
pipelines and deep-site replay, beside the existing bcftools task runner.
`commands/call/call_cleanup.py` owns shared indel-call cleanup. The two former
VCF modules retain only import-only compatibility exports for all moved
functions and classes and their own constants.
Calling, read-region extraction, annotation and reference-evidence consumers
use the task-owned implementations; direct tests patch those real bindings.
VCF naming, ploidy and reference-evidence orchestration remain format-owned.
No algorithms, runtime annotations, CLI registration or public parameters change.

## Library test-genome examples (part 22)

`commands/library/mini_genome.py` owns the test-genome report, install and delete
runner for `library examples --test-genome`, beside the existing example catalog
runner. The former `commands/ref/mini_genome.py` retains only its import-only
function pickle lookup. The dispatcher keeps its function-local import and uses
the library implementation; runtime parameter annotations and the core dataset,
reference-library removal and result bindings are unchanged. Shared dataset
mechanics remain in `core/mini_genome.py`. No CLI, API, download, output or
saved-name migration behavior changes. Dense suffix-array indexing remains in
`commands/ref/dense_sa.py`, which already matches its `ref index` task.

## bigWig annotation scores (part 23)

`commands/annotate/bigwig_scores.py` owns per-base bigWig score annotation for
GERP++ and PhyloP, beside the population and deleteriousness runners that use it.
The former VCF module retains only import-only pickle exports for its three
moved definitions and its own window-size constant. Consumers and tests use the
annotation implementation, including the score-window monkeypatch binding.
The scoring algorithm, bigWig access, runtime annotations and tool pipelines
are unchanged. Part 27 subsequently moved resource build-concordance checks to
`commands/annotate/resource_ref_check.py`. Part 28 moved shared annotation
orchestration, matching, table adapters and caching together into
`commands/annotate/`.
No CLI registration, API parameter, help or saved-name migration changes.

## Library dataset runners (part 25)

`commands/data_resources/datasets.py` owns the remaining managed annotation and
analysis dataset get, check and remove runners formerly in
`commands/ref/library_commands.py`. All 29 function implementations, their
function-local imports and the dataset parameter union are unchanged. The data
dispatcher and direct behavior tests use the data-owned module, including the
actual monkeypatch bindings. The former module retains only explicit import-only
pickle lookups for the dataset definitions and its existing genome exports.

Reference-genome runners and the shared library resolver stay in
`commands/ref/genomes.py`. Part 26 subsequently split mixed status entrypoints;
shared inventory, reporting, verification and byte accounting remain in
`commands/ref/library_status.py` and `managed_resources.py`, without copied machinery.
Runtime annotations, CLI/API parameters, help, JSON schemas, downloads, removal
behavior and the one-time saved-name migration are unchanged. Selector
regressions live only in `test_ci_selection` and import no scientific modules.


## Reference and data status (part 26)

`commands/ref/status_runner.py` owns the reference status runner and CLI handler;
`commands/data_resources/status.py` owns the managed-dataset status adapter.
`commands/ref/library_status.py` owns the shared library snapshot builder,
resource status helpers and reporting used by both tasks. Shared inventory,
verification and byte accounting remain in `ref/managed_resources.py`. Neither
task duplicates these mechanics. The former `ref/status.py` retains only
import-only pickle lookups, its annotation-data constant, CLI handler binding
and existing explicit library-resolver export.

All 30 function definitions retain their source bytes, ASTs, function-local
imports and runtime parameter annotations. The data dispatcher, reference API,
lazy CLI registration and direct behavior-test imports use the actual owners.
Tests cover former-path pickle GLOBAL identities, current-module round trips,
exact shim exports, import and dotted-string monkeypatch consumers and literal
selector paths. Selector regressions live only in `test_ci_selection` and import
no scientific modules. Public parameters, help, JSON schemas, downloads,
online-only behavior and the saved-name migration are unchanged.

## Annotation resource/reference concordance (part 27)

`commands/annotate/resource_ref_check.py` owns annotation-resource checks against
query builds and reference FASTA lengths. Its 27 functions and 13 constants moved
byte-for-byte, including the single cached primary-contig length dictionary.
The former `commands/vcf/resource_ref_check.py` contains only explicit import-only
pickle lookups for those definitions, not dependency exports or wrappers.

BigWig scoring and the annotation helpers (moved in part 28) import the real
annotation module. The indexed coordinate-probe test patches that module's
subprocess binding. Tests cover every former function GLOBAL, new-module pickle
round trips, runtime annotations, constant identity, exact shim exports and
retired import, dotted-string monkeypatch and source-path references. Literal
selector regressions live only in `test_ci_selection`, without scientific imports.
The import-layer guard covers both former and current owners.

Annotation preparation, matching, table adapters and normalized-resource caching
subsequently moved together in part 28, completing this annotation boundary.
CLI/API and daemon names, help, JSON schemas, build inference, warnings, exclusion
thresholds, reference handling and the saved-name migration are unchanged.


## Annotation preparation and matching (part 28)

`commands/annotate/annotation_helpers.py`, `matching.py`, `matching_tables.py`
and `resource_cache.py` own the annotation preparation, allele matching, table
projection and normalized-resource cache pipeline. All four complete files moved
byte-for-byte from their post-part-27 implementations: 37 functions and five own
constants, including the contextmanager wrapper and unchanged relative lazy
imports. VCF-format input helpers and shared core/result objects keep their owners.

The four former VCF modules contain only explicit same-name imports for former
pickle GLOBAL lookups. Annotation runners, health ACMG and behavior-test patches
use the new implementations; the ClinVar caller retains its function-local import.
Tests cover every moved function's old GLOBAL identity, new pickle round trip,
runtime annotations and defining globals, plus shared constants, exact shim exports,
retired imports and dotted-string patch targets. Selector regressions remain in
`test_ci_selection`, separate from scientific tests. Historical audit citations
retain their original line numbers qualified by the audited commit.

This completes the annotation/build-check boundary, not all of #2836. Scientific
matching, provenance, cache schemas, subprocess order, warnings, publication,
CLI/API/daemon names, help, JSON schemas and saved-name migration are unchanged.


## Developer synthetic data (part 29)

`commands/dev/fake_data_cmd.py`, `fake_data.py` and `bam_writer.py` own the
synthetic-data runner, generator and BAM writer. All three complete implementations
moved byte-for-byte: 16 functions, the CLI handler binding, two callable type
aliases and the variant-spacing constant. Relative imports resolve to the new
peers; evaluated annotations and reference-backed sequence providers are unchanged.

The former QC modules retain only explicit same-name imports for saved-pickle
lookups, not public aliases. Developer-package lazy exports, CLI registration,
the API facade, benchmark consumers and behavior-test patches use the new owners.
Tests cover former GLOBAL identities, new-module round trips, runtime bindings,
exact shim exports, retired consumers, import layers and literal selector paths.
Public CLI/API/daemon names, help, schemas, deterministic generation, variant
placement, subprocess streaming and output behavior are unchanged.


## VCF inspection (part 30)

`commands/inspect/vcf.py` owns VCF/gVCF/BCF inspection. The complete implementation
moved byte-for-byte: seven functions and five own constants. The polymorphic
inspection dispatcher imports this module; the public inspection API and lazy
CLI target still reach that dispatcher without new names or aliases. There was
no existing `inspect/vcf.py` module or `inspect/vcf/` package to shadow.

The former `commands/vcf/info.py` contains only explicit same-name imports for
saved-pickle definition lookups. Tests cover every former function GLOBAL,
current-module round trips, evaluated annotations, defining globals, shared
constants, exact shim exports and retired consumer references. Literal selector
regressions live in `test_ci_selection`; the import-layer guard covers both owners.
Bounded unindexed scanning, indexed counts, reference detection, provenance,
rendering, CLI/API/daemon names, help and schemas are unchanged.


## VCF QC engines (part 31)

`commands/qc/vcf_tools.py` owns DISCVRSeq VariantQC and granite qcVCF report
engines. The complete implementation moved byte-for-byte: all 12 functions,
including tool lookup, input preparation, pedigree interpretation, diploid
fallback and report publication. The former VCF module retains only explicit
same-name imports for saved-pickle definition lookups, not a public alias.

The QC dispatcher and direct test patches use the actual defining module.
Tests cover each former GLOBAL lookup, new-module pickle round trip, runtime
annotations and defining globals, exact import-only exports, retired import
and dotted-string consumers, and literal selector paths. The import-layer
guard includes both owners. Public `api.qc.vcf`, CLI and daemon names, help,
parameters, warnings, report fields and behavior are unchanged.
