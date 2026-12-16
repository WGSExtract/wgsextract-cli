"""The typed Python API of WGS Extract.

Every operation takes a frozen ``*Params`` dataclass and returns a
``Result`` (the ``wgsextract.result/1`` manifest model the CLI writes)::

    from pathlib import Path
    from wgsextract_cli import api

    res = api.call.small(api.CallSmallParams(input=Path("x.cram"), region="chrM"))
    res.outputs, res.metrics, res.warnings

Operations raise ``CommandFailed`` (carrying the failed ``Result``) unless
called with ``check=False``. They accept a ``progress`` callback and a
``CancelToken``. Operations that write files or run long run one at a time
per process; quick read-only ones (``info``, ``info chip``, ``lookup variant``, ``sample show``,
``ref status``, ``ref recheck``, ``ref library-list``, ``report diff``,
``example-genome list``, ``tools check``)
may run on several threads at once, each call with its own result, progress,
cancellation and settings, unless asked to save files (``info`` with
``detailed`` or ``table_format``, ``ref library-list`` with ``remote_sizes``,
``ref recheck`` with ``online``),
which makes them one at a time too. They write the same
output files and manifests as the CLI but print nothing to stdout: the
human-readable report the CLI would print is in ``Result.text`` instead, and
external tools' stdout goes to stderr.
Stdout itself is left alone, so the caller's own writes (including from a
progress callback or other threads) still reach it, e.g. a stdio JSON-RPC server.

Unset fields with a config.toml setting take it, as on the CLI. The user's
config.toml is loaded on the first call; ``use_config(path)`` selects another
for the process (from anywhere, a ``scoped_config`` block included), and ``with scoped_config(path):`` one for the calls made in
the block, on that thread and the worker threads they start.

The CLI is built on this layer: each migrated command's options are generated
from its Params fields, so the API and ``--help`` cannot drift.

Stability: the names exported here and the group modules (``api.extract``,
``api.info``, ``api.bam``, ``api.qc``, ``api.ancestry``, ``api.health``,
``api.reads``, ``api.call``, ``api.consensus``, ``api.annotate``,
``api.vcf``, ``api.lineage``, ``api.methylation``,
``api.microarray``, ``api.raw``, ``api.ref``, ``api.report``,
``api.lookup``, ``api.sample``, ``api.mygenomes``, ``api.support``,
``api.pet``, ``api.workflow``, ``api.sign``, ``api.tools``, ``api.examples``,
``api.vep``, ``api.dev``, ``api.fastq``) follow
semantic versioning from the 1.0 release; adding fields with defaults is not
a breaking change.
Modules whose names start with ``_`` are private and may change at any time.
"""

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ._public import *  # noqa: F403 -- the public re-exports

_LAZY_EXPORTS: dict[str, tuple[str, str | None]] = {
    "AncestryAdmixtureParams": ("._specs.ancestry", "AncestryAdmixtureParams"),
    "AncestryRelateParams": ("._specs.ancestry", "AncestryRelateParams"),
    "AncestryRohParams": ("._specs.ancestry", "AncestryRohParams"),
    "AnnotateAlphamissenseParams": (
        ".vcf_specs.annotations",
        "AnnotateAlphamissenseParams",
    ),
    "AnnotateCaddParams": (".vcf_specs.annotations", "AnnotateCaddParams"),
    "AnnotateChainParams": (".vcf_specs.annotations", "AnnotateChainParams"),
    "AnnotateClinvarParams": (".vcf_specs.annotations", "AnnotateClinvarParams"),
    "AnnotateCustomParams": (".vcf_specs.files", "AnnotateCustomParams"),
    "AnnotateGerpParams": (".vcf_specs.annotations", "AnnotateGerpParams"),
    "AnnotateGnomadParams": (".vcf_specs.annotations", "AnnotateGnomadParams"),
    "AnnotateGnomadSvParams": (".vcf_specs.annotations", "AnnotateGnomadSvParams"),
    "AnnotateGtexParams": (".vcf_specs.annotations", "AnnotateGtexParams"),
    "AnnotatePharmgkbParams": (".vcf_specs.annotations", "AnnotatePharmgkbParams"),
    "AnnotatePhylopParams": (".vcf_specs.annotations", "AnnotatePhylopParams"),
    "AnnotateRegulatoryParams": (".vcf_specs.annotations", "AnnotateRegulatoryParams"),
    "AnnotateRevelParams": (".vcf_specs.annotations", "AnnotateRevelParams"),
    "AnnotateSpliceaiParams": (".vcf_specs.annotations", "AnnotateSpliceaiParams"),
    "AnnotateVepParams": ("._specs.vep", "AnnotateVepParams"),
    "BamIdentifyParams": ("._specs.bam", "BamIdentifyParams"),
    "BamToBamParams": ("._specs.bam", "BamToBamParams"),
    "BamToCramParams": ("._specs.bam", "BamToCramParams"),
    "BamToUbamParams": ("._specs.bam", "BamToUbamParams"),
    "BamUnalignParams": ("._specs.bam", "BamUnalignParams"),
    "CalculateCoverageParams": ("._specs.info", "CalculateCoverageParams"),
    "CallAllParams": (".vcf_specs.calling", "CallAllParams"),
    "CallCnvParams": (".vcf_specs.calling", "CallCnvParams"),
    "CallImputeParams": (".vcf_specs.files", "CallImputeParams"),
    "CallMtParams": ("._specs.extract", "CallMtParams"),
    "CallPhaseParams": (".vcf_specs.calling", "CallPhaseParams"),
    "CallSmallParams": (".vcf_specs.calling", "CallSmallParams"),
    "CallSvParams": (".vcf_specs.calling", "CallSvParams"),
    "CallYParams": ("._specs.extract", "CallYParams"),
    "CancelToken": ("wgsextract_cli.core.operation_signals", "CancelToken"),
    "Cancelled": ("wgsextract_cli.core.operation_signals", "Cancelled"),
    "ChipParams": ("._specs.info", "ChipParams"),
    "CohortExportBeaconParams": ("._specs.cohort", "CohortExportBeaconParams"),
    "CohortExportBurdenParams": ("._specs.cohort", "CohortExportBurdenParams"),
    "CohortSummarizeParams": ("._specs.cohort", "CohortSummarizeParams"),
    "CommandFailed": ("._runtime", "CommandFailed"),
    "ConsensusApplyParams": (".vcf_specs.files", "ConsensusApplyParams"),
    "ConsensusDfastaParams": ("._specs.raw", "ConsensusDfastaParams"),
    "ConsensusMtParams": ("._specs.extract", "ConsensusMtParams"),
    "ConsensusToGvcfParams": ("._specs.raw", "ConsensusToGvcfParams"),
    "CoverageSampleParams": ("._specs.info", "CoverageSampleParams"),
    "DevBenchmarkParams": ("._specs.dev", "DevBenchmarkParams"),
    "DevFakeDataParams": ("._specs.dev", "DevFakeDataParams"),
    "ExampleGenomeDownloadParams": ("._specs.examples", "ExampleGenomeDownloadParams"),
    "ExampleGenomeListParams": ("._specs.examples", "ExampleGenomeListParams"),
    "ExtractRegionParams": ("._specs.extract", "ExtractRegionParams"),
    "FastpParams": ("._specs.qc", "FastpParams"),
    "FastqInfoParams": ("._specs.fastq", "FastqInfoParams"),
    "FastqMergeParams": ("._specs.fastq", "FastqMergeParams"),
    "FastqcParams": ("._specs.qc", "FastqcParams"),
    "FileRecord": ("wgsextract_cli.core.result_files", "FileRecord"),
    "HealthAcmgParams": ("._specs.health.clinical", "HealthAcmgParams"),
    "HealthCallabilityParams": ("._specs.health.clinical", "HealthCallabilityParams"),
    "HealthCyp2d6Params": ("._specs.health._typing_specs", "HealthCyp2d6Params"),
    "HealthHlaParams": ("._specs.health._typing_specs", "HealthHlaParams"),
    "HealthPanelAuditParams": ("._specs.health.panel", "HealthPanelAuditParams"),
    "HealthPanelBedParams": ("._specs.health.panel", "HealthPanelBedParams"),
    "HealthPanelCheckParams": ("._specs.health.panel", "HealthPanelCheckParams"),
    "HealthParalogsParams": ("._specs.health._typing_specs", "HealthParalogsParams"),
    "HealthPgsParams": ("._specs.health.clinical", "HealthPgsParams"),
    "HealthPgxParams": ("._specs.health.clinical", "HealthPgxParams"),
    "HealthRepeatsParams": ("._specs.health._typing_specs", "HealthRepeatsParams"),
    "HealthSmnParams": ("._specs.health._typing_specs", "HealthSmnParams"),
    "HealthTargetCnvParams": ("._specs.health._typing_specs", "HealthTargetCnvParams"),
    "HirisPlexParams": ("._specs.extract", "HirisPlexParams"),
    "InfoParams": ("._specs.info", "InfoParams"),
    "IssueReport": ("wgsextract_cli.core.issue_report", "IssueReport"),
    "LineageMtParams": ("._specs.lineage", "LineageMtParams"),
    "LineageYParams": ("._specs.lineage", "LineageYParams"),
    "LookupGeneParams": ("._specs.lookup", "LookupGeneParams"),
    "LookupVariantParams": ("._specs.lookup", "LookupVariantParams"),
    "MethylationPileupParams": ("._specs.methylation", "MethylationPileupParams"),
    "MethylationRegionsParams": ("._specs.methylation", "MethylationRegionsParams"),
    "MicroarrayCompareParams": ("._specs.microarray", "MicroarrayCompareParams"),
    "MicroarrayLiftoverParams": ("._specs.microarray", "MicroarrayLiftoverParams"),
    "MicroarrayMergeParams": ("._specs.microarray", "MicroarrayMergeParams"),
    "MicroarrayParams": ("._specs.microarray", "MicroarrayParams"),
    "MissingDependencyError": ("wgsextract_cli.core.utils", "MissingDependencyError"),
    "MultiqcMetricsParams": ("._specs.qc", "MultiqcMetricsParams"),
    "MultiqcParams": ("._specs.qc", "MultiqcParams"),
    "MyGenomesAddParams": ("._specs.mygenomes", "MyGenomesAddParams"),
    "MyGenomesImportParams": ("._specs.mygenomes", "MyGenomesImportParams"),
    "MyGenomesListParams": ("._specs.mygenomes", "MyGenomesListParams"),
    "MyGenomesMigrateParams": ("._specs.mygenomes", "MyGenomesMigrateParams"),
    "MyGenomesRemoveParams": ("._specs.mygenomes", "MyGenomesRemoveParams"),
    "MyGenomesScanParams": ("._specs.mygenomes", "MyGenomesScanParams"),
    "MyGenomesSetParams": ("._specs.mygenomes", "MyGenomesSetParams"),
    "MyGenomesShowParams": ("._specs.mygenomes", "MyGenomesShowParams"),
    "Params": ("._params", "Params"),
    "PetAlignParams": ("._specs.pet", "PetAlignParams"),
    "ProgressCallback": ("wgsextract_cli.core.operation_signals", "ProgressCallback"),
    "ProgressEvent": ("wgsextract_cli.core.operation_signals", "ProgressEvent"),
    "QcContaminationParams": ("._specs.qc", "QcContaminationParams"),
    "QcVcfParams": ("._specs.qc", "QcVcfParams"),
    "RawCompareParams": ("._specs.raw", "RawCompareParams"),
    "RawInfoParams": ("._specs.raw", "RawInfoParams"),
    "RawPhaseParams": ("._specs.raw", "RawPhaseParams"),
    "ReadsAlignParams": ("._specs.reads.align", "ReadsAlignParams"),
    "ReadsArchiveParams": ("._specs.reads.files", "ReadsArchiveParams"),
    "ReadsBasecallParams": ("._specs.reads.align", "ReadsBasecallParams"),
    "ReadsExtractParams": ("._specs.extract", "ReadsExtractParams"),
    "ReadsIndexParams": ("._specs.reads.files", "ReadsIndexParams"),
    "ReadsMergeParams": ("._specs.reads.files", "ReadsMergeParams"),
    "ReadsRealignParams": ("._specs.reads.align", "ReadsRealignParams"),
    "ReadsRepairParams": ("._specs.reads.files", "ReadsRepairParams"),
    "ReadsRestoreParams": ("._specs.reads.files", "ReadsRestoreParams"),
    "ReadsSortParams": ("._specs.reads.files", "ReadsSortParams"),
    "ReadsSplitParams": ("._specs.reads.files", "ReadsSplitParams"),
    "ReadsSubsetParams": ("._specs.reads.files", "ReadsSubsetParams"),
    "ReadsUnindexParams": ("._specs.reads.files", "ReadsUnindexParams"),
    "ReadsUnsortParams": ("._specs.reads.files", "ReadsUnsortParams"),
    "RefAadrParams": ("._specs.ref", "RefAadrParams"),
    "RefAcmgDataParams": ("._ref_acmg", "RefAcmgDataParams"),
    "RefAlphamissenseParams": ("._ref_resources", "RefAlphamissenseParams"),
    "RefAncestryParams": ("._specs.ref", "RefAncestryParams"),
    "RefBootstrapParams": ("._specs.ref", "RefBootstrapParams"),
    "RefCaddParams": ("._ref_resources", "RefCaddParams"),
    "RefClinvarParams": ("._ref_resources", "RefClinvarParams"),
    "RefCountNsParams": ("._ref_genomes", "RefCountNsParams"),
    "RefCytobandsParams": ("._specs.ref", "RefCytobandsParams"),
    "RefDbsnpParams": ("._ref_resources", "RefDbsnpParams"),
    "RefDenseSaParams": ("._ref_genomes", "RefDenseSaParams"),
    "RefDownloadParams": ("._ref_genomes", "RefDownloadParams"),
    "RefGeneMapParams": ("._specs.ref", "RefGeneMapParams"),
    "RefGerpParams": ("._ref_resources", "RefGerpParams"),
    "RefGnomadParams": ("._ref_resources", "RefGnomadParams"),
    "RefGnomadSvParams": ("._specs.ref", "RefGnomadSvParams"),
    "RefGtexParams": ("._ref_resources", "RefGtexParams"),
    "RefHaplogrepParams": ("._specs.ref", "RefHaplogrepParams"),
    "RefImputationParams": ("._specs.ref", "RefImputationParams"),
    "RefIndexParams": ("._ref_genomes", "RefIndexParams"),
    "RefLibraryDeleteParams": ("._ref_genomes", "RefLibraryDeleteParams"),
    "RefLibraryListParams": ("._ref_genomes", "RefLibraryListParams"),
    "RefLibraryParams": ("._ref_genomes", "RefLibraryParams"),
    "RefMicroarrayTargetsParams": ("._specs.ref", "RefMicroarrayTargetsParams"),
    "RefPharmgkbParams": ("._ref_resources", "RefPharmgkbParams"),
    "RefPhylopParams": ("._ref_resources", "RefPhylopParams"),
    "RefRecheckParams": ("._ref_recheck", "RefRecheckParams"),
    "RefRegulatoryParams": ("._specs.ref", "RefRegulatoryParams"),
    "RefRevelParams": ("._ref_resources", "RefRevelParams"),
    "RefSomalierParams": ("._specs.ref", "RefSomalierParams"),
    "RefSpliceaiParams": ("._ref_resources", "RefSpliceaiParams"),
    "RefStatusParams": ("._ref_genomes", "RefStatusParams"),
    "RefTestGenomeParams": ("._ref_genomes", "RefTestGenomeParams"),
    "RefVerifyParams": ("._ref_genomes", "RefVerifyParams"),
    "RefYbrowseParams": ("._ref_ybrowse", "RefYbrowseParams"),
    "RefYleafParams": ("._specs.ref", "RefYleafParams"),
    "ReportDiffParams": ("._specs.report", "ReportDiffParams"),
    "ReportIssueParams": ("._specs.support", "ReportIssueParams"),
    "ReportMakeParams": ("._specs.report", "ReportMakeParams"),
    "Result": ("wgsextract_cli.core.results", "CommandResult"),
    "ResultWarning": ("wgsextract_cli.core.result_warnings", "ResultWarning"),
    "SampleDetectSexParams": ("._specs.sample", "SampleDetectSexParams"),
    "SampleSetParams": ("._specs.sample", "SampleSetParams"),
    "SampleShowParams": ("._specs.sample", "SampleShowParams"),
    "SampleUnsetParams": ("._specs.sample", "SampleUnsetParams"),
    "SignCreateParams": ("._specs.sign", "SignCreateParams"),
    "SignVerifyParams": ("._specs.sign", "SignVerifyParams"),
    "ToolsCheckParams": ("._specs.tools", "ToolsCheckParams"),
    "ToolsInstallParams": ("._specs.tools", "ToolsInstallParams"),
    "ToolsListParams": ("._specs.tools", "ToolsListParams"),
    "ToolsModelClair3OnnxParams": ("._clair3_onnx", "ToolsModelClair3OnnxParams"),
    "ToolsNeedsParams": ("._specs.tools", "ToolsNeedsParams"),
    "ToolsReadyParams": ("._specs.tools", "ToolsReadyParams"),
    "ToolsRemoveParams": ("._specs.tools", "ToolsRemoveParams"),
    "UsageError": ("wgsextract_cli.core.utils", "UsageError"),
    "VcfClair3OnnxParams": ("._clair3_onnx", "VcfClair3OnnxParams"),
    "VcfCompareParams": (".vcf_specs.compare", "VcfCompareParams"),
    "VcfCompressParams": (".vcf_specs.files", "VcfCompressParams"),
    "VcfExportParams": (".vcf_specs.files", "VcfExportParams"),
    "VcfFilterParams": (".vcf_specs.files", "VcfFilterParams"),
    "VcfGvcfToVcfParams": (".vcf_specs.files", "VcfGvcfToVcfParams"),
    "VcfIndexParams": (".vcf_specs.files", "VcfIndexParams"),
    "VcfInfoParams": (".vcf_specs.files", "VcfInfoParams"),
    "VcfMergeParams": (".vcf_specs.files", "VcfMergeParams"),
    "VcfRepairParams": (".vcf_specs.files", "VcfRepairParams"),
    "VcfSnpParams": (".vcf_specs.calling", "VcfSnpParams"),
    "VcfSortParams": (".vcf_specs.files", "VcfSortParams"),
    "VcfTrioParams": (".vcf_specs.files", "VcfTrioParams"),
    "VcfUnindexParams": (".vcf_specs.files", "VcfUnindexParams"),
    "VepDeleteParams": ("._specs.vep", "VepDeleteParams"),
    "VepDownloadParams": ("._specs.vep", "VepDownloadParams"),
    "VepVerifyParams": ("._specs.vep", "VepVerifyParams"),
    "WGSExtractError": ("wgsextract_cli.core.errors", "WGSExtractError"),
    "WorkflowBatchParams": ("._specs.workflow", "WorkflowBatchParams"),
    "WorkflowRunParams": ("._specs.workflow", "WorkflowRunParams"),
    "YPrivateParams": ("._specs.lineage", "YPrivateParams"),
    "YStrParams": ("._specs.lineage", "YStrParams"),
    "ancestry": (".ancestry", None),
    "annotate": (".annotate", None),
    "bam": (".bam", None),
    "call": (".call", None),
    "cohort": (".cohort", None),
    "consensus": (".consensus", None),
    "dev": (".dev", None),
    "examples": (".examples", None),
    "extract": (".extract", None),
    "fastq": (".fastq", None),
    "health": (".health", None),
    "info": (".info", None),
    "json_schema": ("._params", "json_schema"),
    "lineage": (".lineage", None),
    "lookup": (".lookup", None),
    "methylation": (".methylation", None),
    "microarray": (".microarray", None),
    "mygenomes": (".mygenomes", None),
    "pet": (".pet", None),
    "qc": (".qc", None),
    "raw": (".raw", None),
    "reads": (".reads", None),
    "ref": (".ref", None),
    "report": (".report", None),
    "sample": (".sample", None),
    "scoped_config": ("._runtime", "scoped_config"),
    "sign": (".sign", None),
    "support": (".support", None),
    "tools": (".tools", None),
    "use_config": ("._runtime", "use_config"),
    "vcf": (".vcf", None),
    "vep": (".vep", None),
    "workflow": (".workflow", None),
}


def __getattr__(name: str) -> Any:
    if name == "__all__":
        return sorted(_LAZY_EXPORTS)
    target = _LAZY_EXPORTS.get(name)
    if target is not None:
        module_name, attr_name = target
        module = import_module(module_name, __package__)
        return module if attr_name is None else getattr(module, attr_name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_LAZY_EXPORTS))
