"""``dev``: developer-only test data generation and workflow benchmarking.

* ``fake_data``: generate small synthetic reference, BAM/CRAM, VCF and FASTQ
  files for tests, reproducible from ``seed``.
* ``benchmark``: time WGS Extract's operations on one dataset (generated fake
  BAM or cached real dataset). Each run gets a timestamped folder under
  ``<outdir>/runs`` holding the steps' outputs and logs,
  ``benchmark_report.md`` and ``benchmark_results.json``; the result lists the
  two reports. A failed step fails the operation once the report is written;
  with ``keep_going`` the other steps run first. A cancelled run's folder is
  removed; downloaded datasets stay cached. Local only: it downloads any
  dataset URL.
"""

from __future__ import annotations

from dataclasses import dataclass as dataclass
from pathlib import Path as Path

from wgsextract_cli.core.benchmark_models import (
    DEFAULT_REAL_DATASET_SHA256 as DEFAULT_REAL_DATASET_SHA256,
)
from wgsextract_cli.core.benchmark_models import (
    DEFAULT_REAL_DATASET_URL as DEFAULT_REAL_DATASET_URL,
)
from wgsextract_cli.core.benchmark_models import PROFILE_DEFAULTS as PROFILE_DEFAULTS
from wgsextract_cli.core.benchmark_models import (
    REAL_BENCHMARK_DATASETS as REAL_BENCHMARK_DATASETS,
)
from wgsextract_cli.core.builds import BUILD_CHOICES as BUILD_CHOICES
from wgsextract_cli.core.results import CommandResult

from ._params import Params as Params
from ._params import param as param
from ._runtime import CancelToken, ProgressCallback, execute
from ._shared import memory_param as memory_param
from ._shared import threads_param as threads_param
from ._specs.dev import DevBenchmarkParams as DevBenchmarkParams
from ._specs.dev import DevFakeDataParams as DevFakeDataParams


def benchmark(
    params: DevBenchmarkParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Run the benchmark (see ``DevBenchmarkParams``)."""
    from wgsextract_cli.commands.dev.benchmark.runner import run_benchmark

    return execute(params, run_benchmark, progress=progress, cancel=cancel, check=check)


def fake_data(
    params: DevFakeDataParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Generate the fake data (output roles ``reference``, ``alignment``,
    ``variants``, ``fastq_r1`` and ``fastq_r2``, by type)."""
    from wgsextract_cli.commands.dev import run_fake_data

    return execute(params, run_fake_data, progress=progress, cancel=cancel, check=check)


__all__ = [
    "DevBenchmarkParams",
    "DevFakeDataParams",
    "benchmark",
    "fake_data",
]
