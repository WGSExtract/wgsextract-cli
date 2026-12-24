"""``library``: the My Genomes library, sample facts and curated example datasets
(see docs/mygenomes.md and docs/sample-workspace.md)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from wgsextract_cli.core.results import CommandResult

from ._runtime import CancelToken, ProgressCallback, execute
from ._specs.library import METHODS as METHODS
from ._specs.library import LibraryAddParams as LibraryAddParams
from ._specs.library import LibraryExamplesGetParams as LibraryExamplesGetParams
from ._specs.library import LibraryExamplesListParams as LibraryExamplesListParams
from ._specs.library import LibraryExamplesRemoveParams as LibraryExamplesRemoveParams
from ._specs.library import LibraryFactsDetectSexParams as LibraryFactsDetectSexParams
from ._specs.library import LibraryFactsSetParams as LibraryFactsSetParams
from ._specs.library import LibraryFactsShowParams as LibraryFactsShowParams
from ._specs.library import LibraryFactsUnsetParams as LibraryFactsUnsetParams
from ._specs.library import LibraryImportParams as LibraryImportParams
from ._specs.library import LibraryListParams as LibraryListParams
from ._specs.library import LibraryMigrateParams as LibraryMigrateParams
from ._specs.library import LibraryRemoveParams as LibraryRemoveParams
from ._specs.library import LibraryScanParams as LibraryScanParams
from ._specs.library import LibrarySetParams as LibrarySetParams
from ._specs.library import LibraryShowParams as LibraryShowParams


def _run_mygenomes(name: str, params: Any, **kw: Any) -> CommandResult:
    from wgsextract_cli.commands.library import manage as mygenomes

    runner: Callable[[Any], None] = getattr(mygenomes, name)
    return execute(params, runner, **kw)


def list_entries(
    params: LibraryListParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """``details``: ``library``, ``entries`` (each ``id``, ``name``,
    ``sample_id``, ``sex``, ``build``, ``files``, ``missing``, ``size``,
    ``roles`` and ``primary``) and the ``singlets`` summary."""
    return _run_mygenomes(
        "run_list", params, progress=progress, cancel=cancel, check=check
    )


def show(
    params: LibraryShowParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """``details``: the entry's row, as ``list_entries`` gives it, and its
    ``file_list`` in display order."""
    return _run_mygenomes(
        "run_show", params, progress=progress, cancel=cancel, check=check
    )


def scan(
    params: LibraryScanParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """``details``: a plan (wgsextract.mygenomes-plan/1) of proposed
    ``entries`` and ``singlets``, each with its ``files``."""
    return _run_mygenomes(
        "run_scan", params, progress=progress, cancel=cancel, check=check
    )


def import_plan(
    params: LibraryImportParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Apply a plan; ``details.changed`` lists the entries made or updated."""
    return _run_mygenomes(
        "run_import", params, progress=progress, cancel=cancel, check=check
    )


def add(
    params: LibraryAddParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Add files or entries; ``details.changed`` as for ``import_plan``."""
    return _run_mygenomes(
        "run_add", params, progress=progress, cancel=cancel, check=check
    )


def remove(
    params: LibraryRemoveParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Remove an entry or some of its files; lab files are never deleted."""
    return _run_mygenomes(
        "run_remove", params, progress=progress, cancel=cancel, check=check
    )


def set_entry(
    params: LibrarySetParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Change an entry; ``details`` is its row afterwards."""
    return _run_mygenomes(
        "run_set", params, progress=progress, cancel=cancel, check=check
    )


def migrate(
    params: LibraryMigrateParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Rewrite retired command/op names in existing manifests and job records."""
    return _run_mygenomes(
        "run_migrate", params, progress=progress, cancel=cancel, check=check
    )


def facts_show(
    params: LibraryFactsShowParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Read the sample workspace. ``details`` holds ``genome_folder``, the
    folder-wide ``overrides``, ``files`` (each recorded file's ``status`` —
    current, changed or missing — its detected ``facts`` and its own
    ``overrides`` with their ``status`` and ``values``), ``outputs`` and,
    with an input, ``effective``: the facts in effect for it, each with its
    ``source`` (override or detected)."""
    from wgsextract_cli.commands.library.facts import run_show

    return execute(params, run_show, progress=progress, cancel=cancel, check=check)


def facts_set(
    params: LibraryFactsSetParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Set sample overrides; ``details`` is the workspace afterwards, as ``facts_show``."""
    from wgsextract_cli.commands.library.facts import run_set

    return execute(params, run_set, progress=progress, cancel=cancel, check=check)


def facts_unset(
    params: LibraryFactsUnsetParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Remove sample overrides; ``details`` is the workspace afterwards, as ``facts_show``."""
    from wgsextract_cli.commands.library.facts import run_unset

    return execute(params, run_unset, progress=progress, cancel=cancel, check=check)


def facts_detect_sex(
    params: LibraryFactsDetectSexParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Detect sample sex quickly from a local indexed alignment, single-sample
    VCF, microarray raw file or consensus FASTA without building indexes or
    overriding manual declarations."""
    from wgsextract_cli.commands.library.facts import run_detect_sex

    return execute(
        params, run_detect_sex, progress=progress, cancel=cancel, check=check
    )


def examples_list(
    params: LibraryExamplesListParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """List curated 1000 Genomes example datasets, or report the small hg19
    benchmark test genome."""
    from wgsextract_cli.commands.library.examples import run_list

    return execute(params, run_list, progress=progress, cancel=cancel, check=check)


def examples_get(
    params: LibraryExamplesGetParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Download curated 1000 Genomes example datasets, or the small hg19
    benchmark test genome."""
    from wgsextract_cli.commands.library.examples import run_get

    return execute(params, run_get, progress=progress, cancel=cancel, check=check)


def examples_remove(
    params: LibraryExamplesRemoveParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Remove the small hg19 benchmark test genome from the library."""
    from wgsextract_cli.commands.library.examples import run_remove

    return execute(params, run_remove, progress=progress, cancel=cancel, check=check)


__all__ = [
    "LibraryAddParams",
    "LibraryExamplesGetParams",
    "LibraryExamplesListParams",
    "LibraryExamplesRemoveParams",
    "LibraryFactsDetectSexParams",
    "LibraryFactsShowParams",
    "LibraryFactsSetParams",
    "LibraryFactsUnsetParams",
    "LibraryImportParams",
    "LibraryListParams",
    "LibraryMigrateParams",
    "LibraryRemoveParams",
    "LibraryScanParams",
    "LibrarySetParams",
    "LibraryShowParams",
    "METHODS",
    "add",
    "examples_get",
    "examples_list",
    "examples_remove",
    "facts_detect_sex",
    "facts_set",
    "facts_show",
    "facts_unset",
    "import_plan",
    "list_entries",
    "migrate",
    "remove",
    "scan",
    "set_entry",
    "show",
]
