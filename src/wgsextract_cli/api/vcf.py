"""``vcf``: handle variant files and run the standalone callers and QC tools.

Outputs go to ``outdir``, else beside the input."""

from __future__ import annotations

# Keep facade declarations ordered for stable public API documentation.
# ruff: noqa: E402
from collections.abc import Iterator as Iterator
from dataclasses import dataclass as dataclass
from pathlib import Path as Path
from typing import Any as Any

from wgsextract_cli.api._network import DownloadParams as DownloadParams
from wgsextract_cli.api._params import Params as Params
from wgsextract_cli.api._params import param as param
from wgsextract_cli.api._runtime import CancelToken as CancelToken
from wgsextract_cli.api._runtime import ProgressCallback as ProgressCallback
from wgsextract_cli.api._runtime import execute as execute
from wgsextract_cli.api._shared import check_confidence as check_confidence
from wgsextract_cli.api._shared import confidence_depth_param as confidence_depth_param
from wgsextract_cli.api._shared import confidence_gq_param as confidence_gq_param
from wgsextract_cli.api._shared import depth_param as depth_param
from wgsextract_cli.api._shared import dry_run_param as dry_run_param
from wgsextract_cli.api._shared import force_steps_param as force_steps_param
from wgsextract_cli.api._shared import input_param as input_param
from wgsextract_cli.api._shared import memory_param as memory_param
from wgsextract_cli.api._shared import (
    no_gpu_memory_check_param as no_gpu_memory_check_param,
)
from wgsextract_cli.api._shared import no_preflight_param as no_preflight_param
from wgsextract_cli.api._shared import optional_input_param as optional_input_param
from wgsextract_cli.api._shared import outdir_param as outdir_param
from wgsextract_cli.api._shared import ref_param as ref_param
from wgsextract_cli.api._shared import restart_param as restart_param
from wgsextract_cli.api._shared import threads_param as threads_param

# Older releases pickle this class by its original module name.
from wgsextract_cli.api._specs.call_variants import VcfSnpParams as VcfSnpParams
from wgsextract_cli.api._specs.call_variants import (
    _SmallVariantParams as _SmallVariantParams,
)
from wgsextract_cli.api._specs.consensus import HAPLOTYPES as HAPLOTYPES
from wgsextract_cli.api.vcf_specs.compare import VcfCompareParams as VcfCompareParams
from wgsextract_cli.api.vcf_specs.files import VcfCompressParams as VcfCompressParams
from wgsextract_cli.api.vcf_specs.files import VcfConvertParams as VcfConvertParams
from wgsextract_cli.api.vcf_specs.files import VcfExportParams as VcfExportParams
from wgsextract_cli.api.vcf_specs.files import VcfFilterParams as VcfFilterParams
from wgsextract_cli.api.vcf_specs.files import VcfIndexParams as VcfIndexParams
from wgsextract_cli.api.vcf_specs.files import VcfMergeParams as VcfMergeParams
from wgsextract_cli.api.vcf_specs.files import VcfRepairParams as VcfRepairParams
from wgsextract_cli.api.vcf_specs.files import VcfSortParams as VcfSortParams
from wgsextract_cli.api.vcf_specs.files import VcfTrioParams as VcfTrioParams
from wgsextract_cli.api.vcf_specs.files import VcfUnindexParams as VcfUnindexParams
from wgsextract_cli.api.vcf_specs.shared import _OVERRIDE_HELP as _OVERRIDE_HELP
from wgsextract_cli.api.vcf_specs.shared import _AnnotatorParams as _AnnotatorParams
from wgsextract_cli.api.vcf_specs.shared import _comma_items as _comma_items
from wgsextract_cli.api.vcf_specs.shared import _deepvariant_items as _deepvariant_items
from wgsextract_cli.api.vcf_specs.shared import _min_score_param as _min_score_param
from wgsextract_cli.api.vcf_specs.shared import _region_param as _region_param
from wgsextract_cli.api.vcf_specs.shared import _resource_param as _resource_param
from wgsextract_cli.api.vcf_specs.shared import _vcf_input_param as _vcf_input_param
from wgsextract_cli.api.vcf_specs.shared import _VcfFileParams as _VcfFileParams
from wgsextract_cli.api.vcf_specs.shared import (
    reference_evidence_param as reference_evidence_param,
)
from wgsextract_cli.api.vcf_specs.site_evidence import (
    VcfSiteEvidenceParams as VcfSiteEvidenceParams,
)
from wgsextract_cli.core.messages import CLI_HELP as CLI_HELP
from wgsextract_cli.core.mimalloc import SETTINGS as MIMALLOC_SETTINGS  # noqa: F401
from wgsextract_cli.core.results import CommandResult as CommandResult
from wgsextract_cli.core.settings_schema import (
    REFERENCE_EVIDENCE_MODES as REFERENCE_EVIDENCE_MODES,
)
from wgsextract_cli.core.table_writer import FORMATS as FORMATS
from wgsextract_cli.core.table_writer import table_format_type as table_format_type
from wgsextract_cli.core.utils import UsageError as UsageError


def filter(
    params: VcfFilterParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Filter; output role ``filtered_vcf``, with the record count in its metrics."""
    from wgsextract_cli.commands.vcf.filter_trio import run_filter

    return execute(params, run_filter, progress=progress, cancel=cancel, check=check)


def export(
    params: VcfExportParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Write the table (role ``variant_table``) and database (``variant_database``);
    ``rows`` is a metric."""
    from wgsextract_cli.commands.vcf.export import run_table

    return execute(params, run_table, progress=progress, cancel=cancel, check=check)


def site_evidence(
    params: VcfSiteEvidenceParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Write per-site evidence (role ``site_evidence``), without genotypes."""
    from wgsextract_cli.commands.vcf.site_evidence import run_site_evidence

    return execute(
        params, run_site_evidence, progress=progress, cancel=cancel, check=check
    )


def compare(
    params: VcfCompareParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Write local allele concordance tables and optional indexed VCF exports."""
    from wgsextract_cli.commands.vcf.compare import run_compare

    return execute(params, run_compare, progress=progress, cancel=cancel, check=check)


def repair(
    params: VcfRepairParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Write the prepared VCF (role ``prepared_vcf``, with its ``records``) and
    its index (``prepared_vcf_index``); every repair is a ``vcf_prepare_*``
    warning. With ``source="ftdna"``, write a plain VCF (role ``repaired_vcf``)
    instead, fixing legacy FILTER values."""
    from wgsextract_cli.commands.vcf.repair import run_repair

    return execute(params, run_repair, progress=progress, cancel=cancel, check=check)


def trio(
    params: VcfTrioParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Filter the trio; output roles ``trio_<mode>`` and, for VCF de novo/comphet,
    ``trio_<mode>_inconclusive`` (and ``trio_joint``,
    ``trio_denovo_isolated`` from BAM/CRAMs)."""
    from wgsextract_cli.commands.vcf.filter_trio import run_trio

    return execute(params, run_trio, progress=progress, cancel=cancel, check=check)


__all__ = [
    "HAPLOTYPES",
    "VcfFilterParams",
    "VcfRepairParams",
    "VcfIndexParams",
    "VcfUnindexParams",
    "VcfCompressParams",
    "VcfSortParams",
    "VcfConvertParams",
    "VcfMergeParams",
    "VcfExportParams",
    "VcfCompareParams",
    "VcfSiteEvidenceParams",
    "VcfTrioParams",
    "filter",
    "index",
    "unindex",
    "compress",
    "sort",
    "convert",
    "merge",
    "repair",
    "export",
    "compare",
    "site_evidence",
    "trio",
]


# The stages of a CPU DeepVariant run, and of its step journal.
from wgsextract_cli.api._specs.call_variants import CALL_TYPES as CALL_TYPES
from wgsextract_cli.api._specs.call_variants import CNV_CALLERS as CNV_CALLERS
from wgsextract_cli.api._specs.call_variants import (
    DEEPVARIANT_MODELS as DEEPVARIANT_MODELS,
)
from wgsextract_cli.api._specs.call_variants import (
    DEEPVARIANT_STEPS as DEEPVARIANT_STEPS,
)
from wgsextract_cli.api._specs.call_variants import PHASERS as PHASERS
from wgsextract_cli.api._specs.call_variants import SV_CALLERS as SV_CALLERS
from wgsextract_cli.api._specs.call_variants import _call_types_arg as _call_types_arg
from wgsextract_cli.api._specs.call_variants import _CallerParams as _CallerParams
from wgsextract_cli.api._specs.call_variants import call_types as call_types


def index(
    params: VcfIndexParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Index the VCF in place (output role ``vcf_index``)."""
    from wgsextract_cli.commands.vcf.index_files import run_vcf_index

    return execute(params, run_vcf_index, progress=progress, cancel=cancel, check=check)


def unindex(
    params: VcfUnindexParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Delete the VCF's indexes (metric ``removed_indexes``)."""
    from wgsextract_cli.commands.vcf.index_files import run_vcf_unindex

    return execute(
        params, run_vcf_unindex, progress=progress, cancel=cancel, check=check
    )


def compress(
    params: VcfCompressParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Write the VCF recompressed as BGZF (role ``bgzf_vcf``) and its index
    (``bgzf_vcf_index``), or warn ``vcf_bgzf_unindexed`` when it can't be."""
    from wgsextract_cli.commands.vcf.index_files import run_vcf_bgzf

    return execute(params, run_vcf_bgzf, progress=progress, cancel=cancel, check=check)


def sort(
    params: VcfSortParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Coordinate-sort the VCF into BGZF (role ``sorted_vcf``, with its
    ``records``) and index it (``sorted_vcf_index``)."""
    from wgsextract_cli.commands.vcf.index_files import run_vcf_sort

    return execute(params, run_vcf_sort, progress=progress, cancel=cancel, check=check)


def convert(
    params: VcfConvertParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Convert a gVCF's variant calls to a regular VCF (role ``variant_vcf``,
    with its ``records``) and its index (``variant_vcf_index``)."""
    from wgsextract_cli.commands.vcf.index_files import run_vcf_convert

    return execute(
        params, run_vcf_convert, progress=progress, cancel=cancel, check=check
    )


def merge(
    params: VcfMergeParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Join one sample's VCFs into one, sorted by position (role
    ``merged_variants``, with its ``records``), and its index
    (``merged_variants_index``); warn ``merge_sample_renamed`` for a part whose
    sample had another name."""
    from wgsextract_cli.commands.vcf.merge import run_vcf_merge

    return execute(params, run_vcf_merge, progress=progress, cancel=cancel, check=check)
