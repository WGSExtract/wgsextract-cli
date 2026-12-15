"""``sample``: show and correct what is recorded about a sample in its
workspace, ``wgsextract.sample.toml`` (see docs/sample-workspace.md)."""

from __future__ import annotations

import argparse as argparse
from collections.abc import Callable as Callable
from dataclasses import dataclass as dataclass
from pathlib import Path as Path
from typing import Any as Any

from wgsextract_cli.core.results import CommandResult
from wgsextract_cli.core.sample_workspace import FACTS as FACTS
from wgsextract_cli.core.sample_workspace import PLATFORMS as PLATFORMS
from wgsextract_cli.core.sample_workspace import SEXES as SEXES
from wgsextract_cli.core.utils import UsageError as UsageError

from ._params import Params as Params
from ._params import param as param
from ._runtime import CancelToken, ProgressCallback, execute
from ._shared import optional_input_param as optional_input_param
from ._specs.sample import _INPUT as _INPUT
from ._specs.sample import SampleDetectSexParams as SampleDetectSexParams
from ._specs.sample import SampleSetParams as SampleSetParams
from ._specs.sample import SampleShowParams as SampleShowParams
from ._specs.sample import SampleUnsetParams as SampleUnsetParams
from ._specs.sample import _SampleParams as _SampleParams
from ._specs.sample import _workspace_param as _workspace_param


def show(
    params: SampleShowParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Read the workspace. ``details`` holds ``genome_folder``, the
    folder-wide ``overrides``, ``files`` (each recorded file's ``status`` —
    current, changed or missing — its detected ``facts`` and its own
    ``overrides`` with their ``status`` and ``values``),
    ``outputs`` and, with an input, ``effective``: the facts in effect for it,
    each with its ``source`` (override or detected)."""
    from wgsextract_cli.commands.sample import run_show

    return execute(params, run_show, progress=progress, cancel=cancel, check=check)


def set_overrides(
    params: SampleSetParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Set overrides; ``details`` is the workspace afterwards, as ``show``."""
    from wgsextract_cli.commands.sample import run_set

    return execute(params, run_set, progress=progress, cancel=cancel, check=check)


def unset_overrides(
    params: SampleUnsetParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Remove overrides; ``details`` is the workspace afterwards, as ``show``."""
    from wgsextract_cli.commands.sample import run_unset

    return execute(params, run_unset, progress=progress, cancel=cancel, check=check)


def detect_sex(
    params: SampleDetectSexParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Detect sample sex quickly from a local indexed alignment, single-sample
    VCF, microarray raw file or diploid FASTA without building indexes or
    overriding manual declarations."""
    from wgsextract_cli.commands.sample import run_detect_sex

    return execute(
        params, run_detect_sex, progress=progress, cancel=cancel, check=check
    )
