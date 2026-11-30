"""``sign``: SHA-256 checksum manifests, optionally signed with an OpenSSH key,
so whoever receives a set of output files can check none changed.

``create`` hashes files (folders are walked) into a GNU coreutils
``SHA256SUMS`` manifest whose names are relative to its folder, and, given a
key, signs it to ``SHA256SUMS.sig`` with ``ssh-keygen -Y sign``. ``verify``
checks the signature, if there is one, then every listed file's hash; it
fails if any is missing or changed. Signing and checking signatures need
OpenSSH's ``ssh-keygen`` 8.1 or newer.

The result's metrics: ``files`` (listed), ``signed``, and for ``verify``
``missing_files`` and ``changed_files``."""

from __future__ import annotations

from collections.abc import Iterator as Iterator
from dataclasses import dataclass as dataclass
from pathlib import Path as Path

from wgsextract_cli.core.paths import append_suffix as append_suffix
from wgsextract_cli.core.results import CommandResult
from wgsextract_cli.core.results import manifest_path_for as manifest_path_for
from wgsextract_cli.core.utils import UsageError as UsageError
from wgsextract_cli.core.utils import WGSExtractError as WGSExtractError

from ._params import Params as Params
from ._params import param as param
from ._params import with_config_defaults as with_config_defaults
from ._runtime import CancelToken, ProgressCallback, execute
from ._shared import outdir_param as outdir_param
from ._shared import threads_param as threads_param
from ._specs.sign import MANIFEST_NAME as MANIFEST_NAME
from ._specs.sign import SignCreateParams as SignCreateParams
from ._specs.sign import SignVerifyParams as SignVerifyParams


def create(
    params: SignCreateParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Write (and sign) a checksum manifest (see ``SignCreateParams``)."""
    from wgsextract_cli.commands.sign import create_manifest

    return execute(
        params, create_manifest, progress=progress, cancel=cancel, check=check
    )


def verify(
    params: SignVerifyParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Verify a checksum manifest and its signature (see ``SignVerifyParams``)."""
    from wgsextract_cli.commands.sign import verify_manifest

    return execute(
        params, verify_manifest, progress=progress, cancel=cancel, check=check
    )


__all__ = ["SignCreateParams", "SignVerifyParams", "create", "verify"]
