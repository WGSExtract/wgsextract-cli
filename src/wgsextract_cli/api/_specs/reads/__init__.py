"""Parameter declarations for the reads API and command runners."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

_LAZY_EXPORTS: dict[str, tuple[str, str | None]] = {
    "_FORMAT_DOC": (".align", "_FORMAT_DOC"),
    "ALIGNERS": (".align", "ALIGNERS"),
    "DORADO_MODELS": (".align", "DORADO_MODELS"),
    "GPU_HELP": (".align", "GPU_HELP"),
    "NATIVE_ALIGNER_SETTINGS": (".align", "NATIVE_ALIGNER_SETTINGS"),
    "PLATFORMS": (".align", "PLATFORMS"),
    "PRESETS": (".align", "PRESETS"),
    "REALIGN_STEPS": (".align", "REALIGN_STEPS"),
    "SHARED_CLI_HELP": (".align", "SHARED_CLI_HELP"),
    "SPECIES": (".align", "SPECIES"),
    "ReadsAlignParams": (".align", "ReadsAlignParams"),
    "ReadsBasecallParams": (".align", "ReadsBasecallParams"),
    "ReadsRealignParams": (".align", "ReadsRealignParams"),
    "_dense_suffix_array_param": (".align", "_dense_suffix_array_param"),
    "_fast_param": (".align", "_fast_param"),
    "_native_aligners_param": (".align", "_native_aligners_param"),
    "_output_profile_param": (".align", "_output_profile_param"),
    "_prefer_native_gpu_param": (".align", "_prefer_native_gpu_param"),
    "models_directory": (".align", "models_directory"),
    "ReadsBinQualityParams": (".bin_quality", "ReadsBinQualityParams"),
    "READS_CONVERT_FORMATS": (".files", "READS_CONVERT_FORMATS"),
    "ReadsArchiveParams": (".files", "ReadsArchiveParams"),
    "ReadsConvertParams": (".files", "ReadsConvertParams"),
    "ReadsIndexParams": (".files", "ReadsIndexParams"),
    "ReadsMergeParams": (".files", "ReadsMergeParams"),
    "ReadsRepairParams": (".files", "ReadsRepairParams"),
    "ReadsRestoreParams": (".files", "ReadsRestoreParams"),
    "ReadsSortParams": (".files", "ReadsSortParams"),
    "ReadsSplitParams": (".files", "ReadsSplitParams"),
    "ReadsSubsetParams": (".files", "ReadsSubsetParams"),
    "ReadsUnindexParams": (".files", "ReadsUnindexParams"),
    "ReadsUnsortParams": (".files", "ReadsUnsortParams"),
    "ExtractRegionParams": (".region", "ExtractRegionParams"),
    "REGION_FORMATS": (".region", "REGION_FORMATS"),
    "REGION_TARGETS": (".region", "REGION_TARGETS"),
}
__all__ = list(_LAZY_EXPORTS)

if TYPE_CHECKING:
    from .align import (
        _FORMAT_DOC as _FORMAT_DOC,
    )
    from .align import (
        ALIGNERS as ALIGNERS,
    )
    from .align import (
        DORADO_MODELS as DORADO_MODELS,
    )
    from .align import (
        GPU_HELP as GPU_HELP,
    )
    from .align import (
        NATIVE_ALIGNER_SETTINGS as NATIVE_ALIGNER_SETTINGS,
    )
    from .align import (
        PLATFORMS as PLATFORMS,
    )
    from .align import (
        PRESETS as PRESETS,
    )
    from .align import (
        REALIGN_STEPS as REALIGN_STEPS,
    )
    from .align import (
        SHARED_CLI_HELP as SHARED_CLI_HELP,
    )
    from .align import (
        SPECIES as SPECIES,
    )
    from .align import (
        ReadsAlignParams as ReadsAlignParams,
    )
    from .align import (
        ReadsBasecallParams as ReadsBasecallParams,
    )
    from .align import (
        ReadsRealignParams as ReadsRealignParams,
    )
    from .align import (
        _dense_suffix_array_param as _dense_suffix_array_param,
    )
    from .align import (
        _fast_param as _fast_param,
    )
    from .align import (
        _native_aligners_param as _native_aligners_param,
    )
    from .align import (
        _output_profile_param as _output_profile_param,
    )
    from .align import (
        _prefer_native_gpu_param as _prefer_native_gpu_param,
    )
    from .align import (
        models_directory as models_directory,
    )
    from .bin_quality import (
        ReadsBinQualityParams as ReadsBinQualityParams,
    )
    from .files import (
        READS_CONVERT_FORMATS as READS_CONVERT_FORMATS,
    )
    from .files import (
        ReadsArchiveParams as ReadsArchiveParams,
    )
    from .files import (
        ReadsConvertParams as ReadsConvertParams,
    )
    from .files import (
        ReadsIndexParams as ReadsIndexParams,
    )
    from .files import (
        ReadsMergeParams as ReadsMergeParams,
    )
    from .files import (
        ReadsRepairParams as ReadsRepairParams,
    )
    from .files import (
        ReadsRestoreParams as ReadsRestoreParams,
    )
    from .files import (
        ReadsSortParams as ReadsSortParams,
    )
    from .files import (
        ReadsSplitParams as ReadsSplitParams,
    )
    from .files import (
        ReadsSubsetParams as ReadsSubsetParams,
    )
    from .files import (
        ReadsUnindexParams as ReadsUnindexParams,
    )
    from .files import (
        ReadsUnsortParams as ReadsUnsortParams,
    )
    from .region import (
        REGION_FORMATS as REGION_FORMATS,
    )
    from .region import (
        REGION_TARGETS as REGION_TARGETS,
    )
    from .region import (
        ExtractRegionParams as ExtractRegionParams,
    )
else:

    def __getattr__(name: str) -> Any:
        target = _LAZY_EXPORTS.get(name)
        if target is not None:
            module_name, attr_name = target
            module = import_module(module_name, __package__)
            return module if attr_name is None else getattr(module, attr_name)
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

    def __dir__() -> list[str]:
        return sorted(globals().keys() | set(__all__) | set(_LAZY_EXPORTS))
