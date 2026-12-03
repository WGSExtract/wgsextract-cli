"""Read stdout from microarray tools after a successful exit."""

import tempfile
from collections.abc import Iterator

from wgsextract_cli.core.utils import run_command


def command_lines(cmd: list[str], workdir: str) -> Iterator[str]:
    """Run ``cmd`` to completion (raising on failure), then yield its stdout lines."""
    with tempfile.TemporaryFile("w+", encoding="utf-8", dir=workdir) as out:
        run_command(cmd, stdout=out)
        out.seek(0)
        yield from out
