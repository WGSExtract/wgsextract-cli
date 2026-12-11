"""``vep``: download, verify and delete Variant Effect Predictor caches.

``download`` builds the engine's cache for ``species``, ``vep_version`` and
``assembly``: vep-rs's from Ensembl's files, or Ensembl VEP's indexed cache,
checked against Ensembl's CHECKSUMS and unpacked into the cache folder; ``verify`` checks that an unpacked cache has its
``info.txt`` and chromosome folders; ``delete`` removes one release and
assembly from it. The cache folder is ``vep_cache``, else
config ``vep_cache_directory``, else the ``vep`` folder of the reference
library ``ref`` names, else ``~/.vep``.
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
from ._specs.vep import VepVerifyParams as VepVerifyParams
from ._specs.vep import _VepCacheParams as _VepCacheParams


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
    "VepVerifyParams",
    "delete",
    "download",
    "verify",
]
