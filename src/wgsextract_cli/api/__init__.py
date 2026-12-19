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
per process; quick read-only ones (``inspect``, ``microarray identify``, ``lookup variant``,
``library facts``, ``library list``, ``library show``, ``library scan``,
``library examples``, ``ref status``, ``ref list``, ``data status``,
``data list``, ``data recheck``, ``report diff``, ``tools check``,
``tools list``)
may run on several threads at once, each call with its own result, progress,
cancellation and settings, unless asked to save files (``inspect`` with
``detailed`` or ``table_format``, ``library examples`` with ``download``,
``install`` or ``delete``, ``ref list`` with ``remote_sizes``,
``data recheck`` with ``online``),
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

Stability: the names exported here and the group modules (``api.inspect``,
``api.qc``, ``api.ancestry``, ``api.health``,
``api.reads``, ``api.call``, ``api.consensus``, ``api.annotate``,
``api.vcf``, ``api.lineage``, ``api.methylation``,
``api.microarray``, ``api.ref``, ``api.data``, ``api.report``,
``api.lookup``, ``api.library``, ``api.support``,
``api.workflow``, ``api.sign``, ``api.tools``,
``api.dev``) follow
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
    "AnnotateVepParams": (".vcf_specs.annotations", "AnnotateVepParams"),
    "CallAllParams": (".vcf_specs.calling", "CallAllParams"),
    "CallClair3OnnxParams": ("._specs.call_clair3_onnx", "CallClair3OnnxParams"),
    "CallCnvParams": (".vcf_specs.calling", "CallCnvParams"),
    "CallImputeParams": (".vcf_specs.files", "CallImputeParams"),
    "CallMtParams": ("._specs.call", "CallMtParams"),
    "CallPhaseParams": (".vcf_specs.calling", "CallPhaseParams"),
    "CallSmallParams": (".vcf_specs.calling", "CallSmallParams"),
    "CallSvParams": (".vcf_specs.calling", "CallSvParams"),
    "CallYParams": ("._specs.call", "CallYParams"),
    "CancelToken": ("wgsextract_cli.core.operation_signals", "CancelToken"),
    "Cancelled": ("wgsextract_cli.core.operation_signals", "Cancelled"),
    "CohortExportBeaconParams": ("._specs.cohort", "CohortExportBeaconParams"),
    "CohortExportBurdenParams": ("._specs.cohort", "CohortExportBurdenParams"),
    "CohortSummarizeParams": ("._specs.cohort", "CohortSummarizeParams"),
    "CommandFailed": ("._runtime", "CommandFailed"),
    "ConsensusApplyParams": (".vcf_specs.files", "ConsensusApplyParams"),
    "ConsensusCompareParams": ("._specs.consensus", "ConsensusCompareParams"),
    "ConsensusDfastaParams": ("._specs.consensus", "ConsensusDfastaParams"),
    "ConsensusHfastaParams": ("._specs.consensus", "ConsensusHfastaParams"),
    "ConsensusMtParams": ("._specs.consensus", "ConsensusMtParams"),
    "ConsensusPhaseParams": ("._specs.consensus", "ConsensusPhaseParams"),
    "ConsensusToGvcfParams": ("._specs.consensus", "ConsensusToGvcfParams"),
    "DataCheckParams": ("._specs.data", "DataCheckParams"),
    "DataGetParams": ("._specs.data", "DataGetParams"),
    "DataListParams": ("._specs.data", "DataListParams"),
    "DataRecheckParams": ("._specs.data", "DataRecheckParams"),
    "DataRemoveParams": ("._specs.data", "DataRemoveParams"),
    "DataStatusParams": ("._specs.data", "DataStatusParams"),
    "DevBenchmarkParams": ("._specs.dev", "DevBenchmarkParams"),
    "DevFakeDataParams": ("._specs.dev", "DevFakeDataParams"),
    "ExtractRegionParams": ("._specs.reads.region", "ExtractRegionParams"),
    "FastpParams": ("._specs.qc", "FastpParams"),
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
    "HirisPlexParams": ("._specs.report", "HirisPlexParams"),
    "InspectBuildParams": ("._specs.inspect", "InspectBuildParams"),
    "InspectParams": ("._specs.inspect", "InspectParams"),
    "IssueReport": ("wgsextract_cli.core.issue_report", "IssueReport"),
    "LibraryAddParams": ("._specs.library", "LibraryAddParams"),
    "LibraryExamplesParams": ("._specs.library", "LibraryExamplesParams"),
    "LibraryFactsDetectSexParams": ("._specs.library", "LibraryFactsDetectSexParams"),
    "LibraryFactsParams": ("._specs.library", "LibraryFactsParams"),
    "LibraryFactsSetParams": ("._specs.library", "LibraryFactsSetParams"),
    "LibraryFactsUnsetParams": ("._specs.library", "LibraryFactsUnsetParams"),
    "LibraryImportParams": ("._specs.library", "LibraryImportParams"),
    "LibraryListParams": ("._specs.library", "LibraryListParams"),
    "LibraryMigrateParams": ("._specs.library", "LibraryMigrateParams"),
    "LibraryRemoveParams": ("._specs.library", "LibraryRemoveParams"),
    "LibraryScanParams": ("._specs.library", "LibraryScanParams"),
    "LibrarySetParams": ("._specs.library", "LibrarySetParams"),
    "LibraryShowParams": ("._specs.library", "LibraryShowParams"),
    "LineageMtParams": ("._specs.lineage", "LineageMtParams"),
    "LineageYParams": ("._specs.lineage", "LineageYParams"),
    "LookupGeneParams": ("._specs.lookup", "LookupGeneParams"),
    "LookupVariantParams": ("._specs.lookup", "LookupVariantParams"),
    "MethylationPileupParams": ("._specs.methylation", "MethylationPileupParams"),
    "MethylationRegionsParams": ("._specs.methylation", "MethylationRegionsParams"),
    "MicroarrayCompareParams": ("._specs.microarray", "MicroarrayCompareParams"),
    "MicroarrayIdentifyParams": ("._specs.microarray", "MicroarrayIdentifyParams"),
    "MicroarrayToVcfParams": ("._specs.microarray", "MicroarrayToVcfParams"),
    "MicroarrayLiftoverParams": ("._specs.microarray", "MicroarrayLiftoverParams"),
    "MicroarrayMakeParams": ("._specs.microarray", "MicroarrayMakeParams"),
    "MicroarrayMergeParams": ("._specs.microarray", "MicroarrayMergeParams"),
    "MissingDependencyError": ("wgsextract_cli.core.utils", "MissingDependencyError"),
    "MultiqcParams": ("._specs.qc", "MultiqcParams"),
    "Params": ("._params", "Params"),
    "ProgressCallback": ("wgsextract_cli.core.operation_signals", "ProgressCallback"),
    "ProgressEvent": ("wgsextract_cli.core.operation_signals", "ProgressEvent"),
    "QcContaminationParams": ("._specs.qc", "QcContaminationParams"),
    "QcCoverageParams": ("._specs.qc", "QcCoverageParams"),
    "QcVcfParams": ("._specs.qc", "QcVcfParams"),
    "ReadsAlignParams": ("._specs.reads.align", "ReadsAlignParams"),
    "ReadsArchiveParams": ("._specs.reads.files", "ReadsArchiveParams"),
    "ReadsBasecallParams": ("._specs.reads.align", "ReadsBasecallParams"),
    "ReadsConvertParams": ("._specs.reads.files", "ReadsConvertParams"),
    "ReadsExtractParams": ("._specs.reads.extract", "ReadsExtractParams"),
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
    "RefCheckParams": ("._ref_genomes", "RefCheckParams"),
    "RefGetParams": ("._ref_genomes", "RefGetParams"),
    "RefIndexParams": ("._ref_genomes", "RefIndexParams"),
    "RefListParams": ("._ref_genomes", "RefListParams"),
    "RefRemoveParams": ("._ref_genomes", "RefRemoveParams"),
    "RefStatusParams": ("._ref_genomes", "RefStatusParams"),
    "ReportDiffParams": ("._specs.report", "ReportDiffParams"),
    "ReportIssueParams": ("._specs.support", "ReportIssueParams"),
    "ReportMakeParams": ("._specs.report", "ReportMakeParams"),
    "Result": ("wgsextract_cli.core.results", "CommandResult"),
    "ResultWarning": ("wgsextract_cli.core.result_warnings", "ResultWarning"),
    "SignCreateParams": ("._specs.sign", "SignCreateParams"),
    "SignVerifyParams": ("._specs.sign", "SignVerifyParams"),
    "ToolsCheckParams": ("._specs.tools", "ToolsCheckParams"),
    "ToolsInstallParams": ("._specs.tools", "ToolsInstallParams"),
    "ToolsListParams": ("._specs.tools", "ToolsListParams"),
    "ToolsModelClair3OnnxParams": (
        "._specs.tools_model_clair3_onnx",
        "ToolsModelClair3OnnxParams",
    ),
    "ToolsNeedsParams": ("._specs.tools", "ToolsNeedsParams"),
    "ToolsReadyParams": ("._specs.tools", "ToolsReadyParams"),
    "ToolsRemoveParams": ("._specs.tools", "ToolsRemoveParams"),
    "UsageError": ("wgsextract_cli.core.utils", "UsageError"),
    "VcfSiteEvidenceParams": (".vcf_specs.site_evidence", "VcfSiteEvidenceParams"),
    "VcfCompareParams": (".vcf_specs.compare", "VcfCompareParams"),
    "VcfCompressParams": (".vcf_specs.files", "VcfCompressParams"),
    "VcfConvertParams": (".vcf_specs.files", "VcfConvertParams"),
    "VcfExportParams": (".vcf_specs.files", "VcfExportParams"),
    "VcfFilterParams": (".vcf_specs.files", "VcfFilterParams"),
    "VcfIndexParams": (".vcf_specs.files", "VcfIndexParams"),
    "VcfMergeParams": (".vcf_specs.files", "VcfMergeParams"),
    "VcfRepairParams": (".vcf_specs.files", "VcfRepairParams"),
    "VcfSnpParams": (".vcf_specs.calling", "VcfSnpParams"),
    "VcfSortParams": (".vcf_specs.files", "VcfSortParams"),
    "VcfTrioParams": (".vcf_specs.files", "VcfTrioParams"),
    "VcfUnindexParams": (".vcf_specs.files", "VcfUnindexParams"),
    "WGSExtractError": ("wgsextract_cli.core.errors", "WGSExtractError"),
    "WorkflowBatchParams": ("._specs.workflow", "WorkflowBatchParams"),
    "WorkflowRunParams": ("._specs.workflow", "WorkflowRunParams"),
    "YPrivateParams": ("._specs.lineage", "YPrivateParams"),
    "YStrParams": ("._specs.lineage", "YStrParams"),
    "ancestry": (".ancestry", None),
    "annotate": (".annotate", None),
    "call": (".call", None),
    "cohort": (".cohort", None),
    "consensus": (".consensus", None),
    "data": (".data", None),
    "dev": (".dev", None),
    "health": (".health", None),
    "inspect": (".inspect", None),
    "json_schema": ("._params", "json_schema"),
    "library": (".library", None),
    "lineage": (".lineage", None),
    "lookup": (".lookup", None),
    "methylation": (".methylation", None),
    "microarray": (".microarray", None),
    "qc": (".qc", None),
    "reads": (".reads", None),
    "ref": (".ref", None),
    "report": (".report", None),
    "scoped_config": ("._runtime", "scoped_config"),
    "sign": (".sign", None),
    "support": (".support", None),
    "tools": (".tools", None),
    "use_config": ("._runtime", "use_config"),
    "vcf": (".vcf", None),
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
