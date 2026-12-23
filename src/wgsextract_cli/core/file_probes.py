"""Distinguish a failed native file check from a successful empty result."""

import subprocess
from collections.abc import Callable, Iterator
from contextlib import contextmanager

from wgsextract_cli.core.download_progress import redact_urls
from wgsextract_cli.core.errors import WGSExtractError
from wgsextract_cli.core.paths import PathInput
from wgsextract_cli.core.result_context import warn
from wgsextract_cli.core.utils import ToolExecutionError


class ProbeError(WGSExtractError):
    """The tool could not check a fact, as distinct from finding nothing."""

    def warn(self) -> None:
        warn("probe_failed", str(self))


@contextmanager
def checking(fact: str, path: PathInput) -> Iterator[None]:
    """Add the input to checked command failures without losing stderr."""
    try:
        yield
    except (OSError, subprocess.SubprocessError) as error:
        reason = (
            ToolExecutionError(error.returncode, error.cmd, stderr=error.stderr)
            if isinstance(error, subprocess.CalledProcessError)
            else error
        )
        raise ProbeError(
            f"Could not check {fact} for {redact_urls(str(path))}: {reason}"
        ) from error


def optional_probe[R, **P](
    probe: Callable[P, R], /, *args: P.args, **kwargs: P.kwargs
) -> R | None:
    """Keep a partial report, recording why this fact is unknown."""
    try:
        return probe(*args, **kwargs)
    except ProbeError as error:
        error.warn()
        return None
