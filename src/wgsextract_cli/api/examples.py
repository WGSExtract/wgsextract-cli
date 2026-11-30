"""``example-genome``: the curated 1000 Genomes example datasets.

``list_examples`` describes the catalog; its result's ``details`` hold the
collection folder and each example. ``download`` fetches the chosen examples
into ``<target_root>/test-1000genomes/<example id>`` and writes each one's
``genome-config.toml``, so ``--genome test-1000genomes/<example id>`` finds
them. Completed files are kept and interrupted downloads resume unless
``force`` is set. A ``dry_run`` downloads nothing; its result's ``details``
hold the plan."""

from __future__ import annotations

from collections.abc import Iterator as Iterator
from dataclasses import dataclass as dataclass
from pathlib import Path as Path
from typing import Any as Any

from wgsextract_cli.core.results import CommandResult

from ._params import Params as Params
from ._params import param as param
from ._runtime import CancelToken, ProgressCallback, execute
from ._specs.examples import METHODS as METHODS
from ._specs.examples import ExampleGenomeDownloadParams as ExampleGenomeDownloadParams
from ._specs.examples import ExampleGenomeListParams as ExampleGenomeListParams
from ._specs.examples import _target_root_param as _target_root_param


def list_examples(
    params: ExampleGenomeListParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Describe the example catalog; the description is the result's
    ``details``."""
    from wgsextract_cli.commands.examples import run_list

    return execute(params, run_list, progress=progress, cancel=cancel, check=check)


def download(
    params: ExampleGenomeDownloadParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Download example genomes (see ``ExampleGenomeDownloadParams``); each file
    is an output with its catalog role (``bam``, ``vcf``, ``fastq_r1`` ...),
    plus each example's ``genome_config``."""
    from wgsextract_cli.commands.examples import run_download

    return execute(params, run_download, progress=progress, cancel=cancel, check=check)


__all__ = [
    "ExampleGenomeDownloadParams",
    "ExampleGenomeListParams",
    "download",
    "list_examples",
]
