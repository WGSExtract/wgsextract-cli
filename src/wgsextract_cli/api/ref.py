"""``ref``: reference genomes, their indexes, N counts and library status.

``ref`` names a FASTA (``index``, ``check``) or the reference library folder,
or a FASTA inside it; unset, it is config.toml's ``reference_fasta``, else the
configured or default library. Annotation and analysis datasets live under
``api.data``::

    api.ref.check(api.RefCheckParams(ref=Path("lib/genomes/hs38DH.fa.gz")))
    api.ref.status(api.RefStatusParams()).details["genomes"]
"""

from __future__ import annotations

from wgsextract_cli.api._specs.ref import ALIGNER_INDEXES as ALIGNER_INDEXES
from wgsextract_cli.api._specs.ref import RefCheckParams as RefCheckParams
from wgsextract_cli.api._specs.ref import RefGetParams as RefGetParams
from wgsextract_cli.api._specs.ref import RefIndexParams as RefIndexParams
from wgsextract_cli.api._specs.ref import RefListParams as RefListParams
from wgsextract_cli.api._specs.ref import RefRemoveParams as RefRemoveParams
from wgsextract_cli.api._specs.ref import RefStatusParams as RefStatusParams
from wgsextract_cli.core.results import CommandResult

from ._runtime import CancelToken, ProgressCallback, execute


def list(
    params: RefListParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """List the library's catalog genomes with their status, size and N counts."""
    from wgsextract_cli.commands.ref.core_commands import run_list

    return execute(params, run_list, progress=progress, cancel=cancel, check=check)


def status(
    params: RefStatusParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Report the reference library; the report is the result's ``details``."""
    from wgsextract_cli.commands.ref.status import run_status

    return execute(params, run_status, progress=progress, cancel=cancel, check=check)


def get(
    params: RefGetParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Download ``params.genome`` into the library (output roles ``reference``
    and ``reference_sidecar``), or fetch ``params.url`` to ``params.out``
    (CLI/local only; output role ``download``)."""
    from wgsextract_cli.commands.ref.library_commands import run_get

    return execute(params, run_get, progress=progress, cancel=cancel, check=check)


def check(
    params: RefCheckParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Verify the FASTA (a mismatch fails, a missing ``.dict`` is a warning),
    or with ``count_ns=True`` count N runs (output roles ``n_counts`` and
    ``n_bins``)."""
    from wgsextract_cli.commands.ref.core_commands import run_check

    return execute(params, run_check, progress=progress, cancel=cancel, check=check)


def index(
    params: RefIndexParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Index the FASTA (output role ``reference_index`` for each file written),
    or with ``dense_sa=True`` build, list or delete dense suffix-array files."""
    from wgsextract_cli.commands.ref.core_commands import run_index

    return execute(params, run_index, progress=progress, cancel=cancel, check=check)


def remove(
    params: RefRemoveParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Delete ``params.genome``; nothing installed is no error. ``details``
    has ``library``, ``genomes_dir``, the genome's ``code`` and ``file``,
    ``deleted`` (the paths deleted, the FASTA first) and ``bytes_freed``."""
    from wgsextract_cli.commands.ref.library_commands import run_remove

    return execute(params, run_remove, progress=progress, cancel=cancel, check=check)


__all__ = [
    "ALIGNER_INDEXES",
    "RefCheckParams",
    "RefGetParams",
    "RefIndexParams",
    "RefListParams",
    "RefRemoveParams",
    "RefStatusParams",
    "check",
    "get",
    "index",
    "list",
    "remove",
    "status",
]
