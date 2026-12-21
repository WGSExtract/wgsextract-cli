"""``data``: managed annotation and analysis datasets (including VEP caches
and reference library bootstrap).

List, check status, download/install, verify, remove and recheck datasets::

    api.data.list(api.DataListParams())
    api.data.get(api.DataGetParams(dataset="clinvar"))
    api.data.check(api.DataCheckParams(dataset="vep", assembly="GRCh38"))
"""

from __future__ import annotations

from wgsextract_cli.core.results import CommandResult

from ._runtime import CancelToken, ProgressCallback, execute
from ._specs.data import (
    ALL_BUILDS as ALL_BUILDS,
)
from ._specs.data import (
    BUILDS as BUILDS,
)
from ._specs.data import (
    DATASETS as DATASETS,
)
from ._specs.data import (
    GNOMAD_RELEASES as GNOMAD_RELEASES,
)
from ._specs.data import (
    REMOVABLE_DATASETS as REMOVABLE_DATASETS,
)
from ._specs.data import (
    DataCheckParams as DataCheckParams,
)
from ._specs.data import (
    DataGetParams as DataGetParams,
)
from ._specs.data import (
    DataListParams as DataListParams,
)
from ._specs.data import (
    DataRecheckParams as DataRecheckParams,
)
from ._specs.data import (
    DataRemoveParams as DataRemoveParams,
)
from ._specs.data import (
    DataStatusParams as DataStatusParams,
)


def list(
    params: DataListParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """List all managed datasets with their installed status in ``details``."""
    from wgsextract_cli.commands.data import run_data_list

    return execute(params, run_data_list, progress=progress, cancel=cancel, check=check)


def status(
    params: DataStatusParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Report installed annotation and analysis datasets in ``details``."""
    from wgsextract_cli.commands.data import run_data_status

    return execute(
        params, run_data_status, progress=progress, cancel=cancel, check=check
    )


def get(
    params: DataGetParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Download, build or import ``params.dataset`` into the library."""
    from wgsextract_cli.commands.data import run_data_get

    return execute(params, run_data_get, progress=progress, cancel=cancel, check=check)


def check(
    params: DataCheckParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Verify ``params.dataset`` offline."""
    from wgsextract_cli.commands.data import run_data_check

    return execute(
        params, run_data_check, progress=progress, cancel=cancel, check=check
    )


def remove(
    params: DataRemoveParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Remove ``params.dataset`` from the library; missing files are not an error."""
    from wgsextract_cli.commands.data import run_data_remove

    return execute(
        params, run_data_remove, progress=progress, cancel=cancel, check=check
    )


def recheck(
    params: DataRecheckParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """``details``: wgsextract.recheck/1. Only ``online=True`` uses the network."""
    from wgsextract_cli.commands.data_resources.recheck import run_recheck

    return execute(params, run_recheck, progress=progress, cancel=cancel, check=check)


__all__ = [
    "ALL_BUILDS",
    "BUILDS",
    "DATASETS",
    "GNOMAD_RELEASES",
    "REMOVABLE_DATASETS",
    "DataCheckParams",
    "DataGetParams",
    "DataListParams",
    "DataRecheckParams",
    "DataRemoveParams",
    "DataStatusParams",
    "check",
    "get",
    "list",
    "recheck",
    "remove",
    "status",
]
