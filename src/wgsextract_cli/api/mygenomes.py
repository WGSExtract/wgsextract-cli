"""``mygenomes``: the My Genomes library, a catalog of each tester's lab
results and of what WGS Extract made from them (see docs/mygenomes.md)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from wgsextract_cli.core.results import CommandResult

from ._runtime import CancelToken, ProgressCallback, execute
from ._specs.mygenomes import MyGenomesAddParams as MyGenomesAddParams
from ._specs.mygenomes import MyGenomesImportParams as MyGenomesImportParams
from ._specs.mygenomes import MyGenomesListParams as MyGenomesListParams
from ._specs.mygenomes import MyGenomesMigrateParams as MyGenomesMigrateParams
from ._specs.mygenomes import MyGenomesRemoveParams as MyGenomesRemoveParams
from ._specs.mygenomes import MyGenomesScanParams as MyGenomesScanParams
from ._specs.mygenomes import MyGenomesSetParams as MyGenomesSetParams
from ._specs.mygenomes import MyGenomesShowParams as MyGenomesShowParams


def _run(name: str, params: Any, **kw: Any) -> CommandResult:
    from wgsextract_cli.commands import mygenomes

    runner: Callable[[Any], None] = getattr(mygenomes, name)
    return execute(params, runner, **kw)


def list_entries(
    params: MyGenomesListParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """``details``: ``library``, ``entries`` (each ``id``, ``name``,
    ``sample_id``, ``sex``, ``build``, ``files``, ``missing``, ``size``,
    ``roles`` and ``primary``) and the ``singlets`` summary."""
    return _run("run_list", params, progress=progress, cancel=cancel, check=check)


def show(
    params: MyGenomesShowParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """``details``: the entry's row, as ``list_entries`` gives it, and its
    ``file_list`` in display order."""
    return _run("run_show", params, progress=progress, cancel=cancel, check=check)


def scan(
    params: MyGenomesScanParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """``details``: a plan (wgsextract.mygenomes-plan/1) of proposed
    ``entries`` and ``singlets``, each with its ``files``."""
    return _run("run_scan", params, progress=progress, cancel=cancel, check=check)


def import_plan(
    params: MyGenomesImportParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Apply a plan; ``details.changed`` lists the entries made or updated."""
    return _run("run_import", params, progress=progress, cancel=cancel, check=check)


def add(
    params: MyGenomesAddParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Add files or entries; ``details.changed`` as for ``import_plan``."""
    return _run("run_add", params, progress=progress, cancel=cancel, check=check)


def remove(
    params: MyGenomesRemoveParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Remove an entry or some of its files; lab files are never deleted."""
    return _run("run_remove", params, progress=progress, cancel=cancel, check=check)


def set_entry(
    params: MyGenomesSetParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Change an entry; ``details`` is its row afterwards."""
    return _run("run_set", params, progress=progress, cancel=cancel, check=check)


def migrate(
    params: MyGenomesMigrateParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Rewrite retired command/op names in existing manifests and job records."""
    return _run("run_migrate", params, progress=progress, cancel=cancel, check=check)
