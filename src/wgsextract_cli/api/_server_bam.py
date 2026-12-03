"""Typed operations backed by the server's conversion and verification jobs."""

from wgsextract_cli.api._runtime import CancelToken, ProgressCallback, execute
from wgsextract_cli.api._specs._server_bam import (
    RemoveSourceParams,
    VerifyConversionParams,
)
from wgsextract_cli.core.results import CommandResult


def verify_conversion(
    params: VerifyConversionParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    from wgsextract_cli.core.conversion_verification import verify

    return execute(
        params,
        verify,
        progress=progress,
        cancel=cancel,
        check=check,
        write_manifest=False,
    )


def remove_source(
    params: RemoveSourceParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    from wgsextract_cli.core.conversion_verification import remove

    return execute(
        params,
        remove,
        progress=progress,
        cancel=cancel,
        check=check,
        write_manifest=False,
    )
