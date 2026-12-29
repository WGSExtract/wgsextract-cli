"""Shared repair publication, result recording and pipe-mode checks."""

import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO

from wgsextract_cli.api._runtime import checkpoint
from wgsextract_cli.core.alignment.publication import (
    publish_alignment,
)
from wgsextract_cli.core.results import current_result, json_mode
from wgsextract_cli.core.utils import (
    UsageError,
    WGSExtractError,
)


def _refuse_json_in_pipe_mode() -> None:
    if json_mode():
        raise UsageError(
            "--json needs --input: in pipe mode the repaired records go to stdout."
        )


def _record_repair(path: str, role: str, counts: tuple[int, int]) -> None:
    records, repaired = counts
    current_result().add_output(path, role, metrics={"records": records})
    current_result().add_metrics(records=records, repaired_records=repaired)


@contextmanager
def _stage_repair(output: str, extension: str) -> Iterator[IO[bytes]]:
    parent = Path(output).parent
    try:
        parent.mkdir(parents=True, exist_ok=True)
        temp = tempfile.NamedTemporaryFile(
            mode="wb",
            dir=parent,
            prefix=".wgse-repair-",
            suffix=extension,
            delete=False,
        )
    except OSError as exc:
        raise WGSExtractError(
            f"Cannot stage repaired output {output}: {exc.strerror or exc}"
        ) from exc
    staged = Path(temp.name)
    identity = None
    try:
        with temp:
            identity = os.fstat(temp.fileno())
            yield temp.file
        checkpoint()
        if not os.path.samestat(staged.lstat(), identity):
            raise WGSExtractError(f"Staging file changed for repaired output {output}.")
        if extension == ".bam":
            publish_alignment(
                staged, Path(output), indexed=False, preserve_permissions=False
            )
        else:
            staged.replace(output)
    finally:
        try:
            if identity is None or os.path.samestat(staged.lstat(), identity):
                staged.unlink(missing_ok=True)
        except FileNotFoundError:
            pass


def _tail(stream: IO[bytes], max_chars: int = 2000) -> str:
    stream.seek(0, os.SEEK_END)
    # UTF-8 uses at most four bytes per character; discard any partial prefix.
    size = max_chars * 4
    stream.seek(max(0, stream.tell() - size))
    return stream.read(size).decode(errors="replace")[-max_chars:].strip()
