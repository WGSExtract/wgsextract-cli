"""``vep``: annotate variants with a Variant Effect Predictor (VEP): vep-rs, or
Ensembl VEP.

``run`` annotates a VCF, BCF, BAM or CRAM, or every such file in a folder.
A BAM or CRAM is first called with bcftools against ``ref``. Each input
gets ``<input stem>_vep.vcf.gz`` (or ``.txt``/``.json`` with ``format``) and
VEP's summary in ``outdir``, else beside the input; an input whose output
already exists is skipped unless ``force``. The result's metrics count the
inputs and how many succeeded, were skipped or failed; any failure fails the
run.

``download`` builds the engine's cache for ``species``, ``vep_version`` and
``assembly``: vep-rs's from Ensembl's files, or Ensembl VEP's indexed cache,
checked against Ensembl's CHECKSUMS and unpacked into the cache folder; ``verify`` checks that an unpacked cache has its
``info.txt`` and chromosome folders; ``delete`` removes one release and
assembly from it. The cache folder is ``vep_cache``, else
config ``vep_cache_directory``, else the ``vep`` folder of the reference
library ``ref`` names, else ``~/.vep``.

``engine`` picks the annotator: vep-rs (``vep-rs``, the default, which also
runs on Windows) or Ensembl VEP (``ensembl``). Without an engine chosen, a
run that finds only an Ensembl VEP cache keeps using Ensembl VEP and warns
``vep_engine_fallback``. vep-rs has its own cache in
the cache folder's ``vep-rs`` folder, which ``download`` builds from Ensembl's
gene set, sequences and table dumps (with ``variations``, its known variants)
and ``verify`` checks against the builder's checksums. A vep-rs run refuses
options it would ignore (``--custom``, ``--database``) and has no database
fallback. vep-rs alone annotates T2T-CHM13v2.0, from Ensembl's rapid-release
CHM13 gene set (no known variants); ``run`` takes the assembly from the
reference library's build, else the VCF's contigs. See docs/vep-engines.md.
"""

from __future__ import annotations

import re as re
from collections.abc import Iterator as Iterator
from dataclasses import dataclass as dataclass
from pathlib import Path as Path
from typing import TYPE_CHECKING as TYPE_CHECKING
from typing import Any as Any

from wgsextract_cli.core.messages import LOG_MESSAGES as LOG_MESSAGES
from wgsextract_cli.core.results import CommandResult
from wgsextract_cli.core.vep_engines import ASSEMBLIES as ASSEMBLIES

from ._params import Params as Params
from ._params import param as param
from ._runtime import CancelToken, ProgressCallback, execute
from ._shared import outdir_param as outdir_param
from ._shared import ref_param as ref_param
from ._shared import threads_param as threads_param
from ._specs.vep import VepDeleteParams as VepDeleteParams
from ._specs.vep import VepDownloadParams as VepDownloadParams
from ._specs.vep import VepRunParams as VepRunParams
from ._specs.vep import VepVerifyParams as VepVerifyParams
from ._specs.vep import _VepCacheParams as _VepCacheParams
from ._specs.vep import engine_param as engine_param

# Keep the public helper in the generated API reference.
engine_param.__module__ = __name__


def run(
    params: VepRunParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Annotate variants with VEP (see ``VepRunParams``)."""
    from wgsextract_cli.commands._vep_run import run_vep

    return execute(params, run_vep, progress=progress, cancel=cancel, check=check)


def download(
    params: VepDownloadParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Download and unpack the VEP cache (see ``VepDownloadParams``)."""
    from wgsextract_cli.commands._vep_resources import run_vep_download

    return execute(
        params, run_vep_download, progress=progress, cancel=cancel, check=check
    )


def verify(
    params: VepVerifyParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Check an unpacked VEP cache (see ``VepVerifyParams``)."""
    from wgsextract_cli.commands._vep_resources import run_vep_verify

    return execute(
        params, run_vep_verify, progress=progress, cancel=cancel, check=check
    )


def delete(
    params: VepDeleteParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Delete one release of the VEP cache (see ``VepDeleteParams``)."""
    from wgsextract_cli.commands._vep_resources import run_vep_delete

    return execute(
        params, run_vep_delete, progress=progress, cancel=cancel, check=check
    )


__all__ = [
    "VepDeleteParams",
    "VepDownloadParams",
    "VepRunParams",
    "VepVerifyParams",
    "delete",
    "download",
    "run",
    "verify",
]
