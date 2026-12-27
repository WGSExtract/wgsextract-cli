"""``lineage``: mtDNA haplogroups (Haplogrep 3), Y haplogroups (native Yleaf),
Y-STR repeat counts and candidate private Y SNVs."""

from __future__ import annotations

from dataclasses import dataclass as dataclass
from pathlib import Path as Path
from typing import Any as Any

from wgsextract_cli.core.haplogrep_trees import DEFAULT_TREE as DEFAULT_TREE
from wgsextract_cli.core.haplogrep_trees import TREE_IDS as TREE_IDS
from wgsextract_cli.core.messages import LOG_MESSAGES as LOG_MESSAGES
from wgsextract_cli.core.results import CommandResult
from wgsextract_cli.ydna.ystr.panel import PANELS as PANELS

from ._network import DownloadParams as DownloadParams
from ._params import Params as Params
from ._params import param as param
from ._runtime import CancelToken, ProgressCallback, execute
from ._shared import depth_param as depth_param
from ._shared import input_param as input_param
from ._shared import outdir_param as outdir_param
from ._shared import ref_param as ref_param
from ._shared import threads_param as threads_param
from ._specs.lineage import _REQUIRED as _REQUIRED
from ._specs.lineage import BUILDS as BUILDS
from ._specs.lineage import LineageMtParams as LineageMtParams
from ._specs.lineage import LineageYParams as LineageYParams
from ._specs.lineage import YPrivateParams as YPrivateParams
from ._specs.lineage import YStrParams as YStrParams
from ._specs.lineage import _build_param as _build_param


def mt(
    params: LineageMtParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """mtDNA haplogroup; ``metrics`` holds ``haplogroup`` and
    ``haplogroup_quality`` (plus ``mt_contamination`` and
    ``mt_contamination_level`` with ``contamination``). ``details`` holds the
    full Haplogrep row (``haplogrep``), ``haplogrep_version``, the ``tree``
    (id, version, name), the haplocheck row (``haplocheck``) and, when
    CHM13v2.0's chrM was mapped onto the rCRS, ``mt_reference``."""
    from wgsextract_cli.commands.lineage import run_mt_haplogroup

    return execute(
        params, run_mt_haplogroup, progress=progress, cancel=cancel, check=check
    )


def y(
    params: LineageYParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Y haplogroup; on success ``metrics`` holds ``haplogroup``,
    ``haplogroup_marker``, ``terminal_derived_markers`` and
    ``terminal_ancestral_markers`` for the called branch, ``path_derived_markers``
    and ``path_ancestral_markers`` for its full lineage, and Yleaf's ``qc_score``
    and ``qc1_score`` through ``qc3_score``. ``details["predictions"]`` holds
    every Yleaf prediction row and ``details["tree"]`` the tree's ``id``,
    ``name``, ``version``, ``date`` and ``license``. ``cross_check`` adds
    ``engine_agreement`` to both. A microarray file, or the clade-finder engine,
    gives only ``haplogroup`` in ``metrics`` and its report in ``details``."""
    from wgsextract_cli.commands._lineage.ydna import run_y_haplogroup

    return execute(
        params, run_y_haplogroup, progress=progress, cancel=cancel, check=check
    )


def y_str(
    params: YStrParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Y-STR calls; ``details["calls"]`` lists every marker with its value and
    read support."""
    from wgsextract_cli.commands._lineage.ystr import run_y_str

    return execute(params, run_y_str, progress=progress, cancel=cancel, check=check)


def y_private(
    params: YPrivateParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Candidate private Y SNVs; ``metrics`` holds ``y_private_candidates``,
    ``y_called_snvs`` and ``y_known_snvs``. ``details`` states the
    ``definition``, the ``marker_sets`` used, the ``callable_mask``, the
    ``filters`` and the ``counts`` at each step, and lists the
    ``candidates``."""
    from wgsextract_cli.commands._lineage.yprivate import run_y_private

    return execute(params, run_y_private, progress=progress, cancel=cancel, check=check)
