"""Parameter declarations for the developer-only dev API and command runners."""

from __future__ import annotations

import argparse
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path

from wgsextract_cli.core.benchmark_models import (
    DEFAULT_REAL_DATASET_SHA256,
    DEFAULT_REAL_DATASET_URL,
    PROFILE_DEFAULTS,
    REAL_BENCHMARK_DATASETS,
)
from wgsextract_cli.core.builds import BUILD_CHOICES

from .._params import Params, param
from .._shared import memory_param, outdir_param, ref_param, threads_param


@dataclass(frozen=True, kw_only=True)
class DevBenchmarkParams(Params):
    """Benchmark the operations on generated or real data (see the module
    docstring). ``coverage``, ``full_size``, ``region`` and ``target_count``
    default to the profile's; ``threads`` overrides the machine's tuned count
    for every step."""

    COMMAND = "dev benchmark"
    LOCAL_ONLY = True
    SAVES_IN_WORKING_FOLDER = True

    @classmethod
    def prepare_cli_args(
        cls, args: argparse.Namespace, explicit_dests: Collection[str]
    ) -> None:
        if "outdir" not in explicit_dests:
            args.outdir = str((Path.cwd() / "out" / "benchmark").resolve())

    outdir: Path | None = param(
        None,
        doc="Folder for the benchmark runs (default: out/benchmark in the "
        "working folder; config output_directory doesn't apply).",
        flags=("--outdir", "-o"),
        path="directory",
        shared=True,
        writes=True,
    )
    threads: int | None = threads_param()
    memory: str | None = memory_param()
    profile: str = param(
        "standard",
        help=(
            "Benchmark size preset. smoke is chrM-only, standard is a scaled "
            "human-like genome, 200mb targets a ~200 MiB fake BAM, and full "
            "uses real chromosome lengths."
        ),
        choices=tuple(sorted(PROFILE_DEFAULTS)),
    )
    coverage: float | None = param(
        None, help="Override generated BAM coverage for the selected profile."
    )
    full_size: bool = param(
        False,
        help="Use real chromosome lengths for the generated benchmark reference.",
        action="store_true",
    )
    build: str = param(
        "hg38",
        help="Generated reference naming/build convention.",
        choices=tuple(BUILD_CHOICES),
    )
    seed: int = param(
        20260504, help="Random seed for deterministic benchmark data generation."
    )
    target_count: int | None = param(
        None,
        help="Approximate number of target SNPs for the microarray benchmark.",
    )
    region: str | None = param(
        None,
        help="Optional region to benchmark for region-aware operations.",
        flags=("-r", "--region"),
    )
    keep_going: bool = param(
        False,
        help="Continue independent benchmark steps after a failed step when possible.",
        action="store_true",
    )
    suite: str = param(
        "heavy",
        help="Benchmark operation coverage. core runs the lighter baseline suite.",
        choices=("core", "heavy"),
    )
    dataset: str = param(
        "fake",
        help=(
            "Benchmark foundation data. fake generates synthetic data; real uses "
            "the release-backed mini genome zip; real-1x and real-30x cache "
            "public 1000 Genomes WGS references locally."
        ),
        choices=("fake", *sorted(REAL_BENCHMARK_DATASETS)),
    )
    dataset_zip: Path | None = param(
        None,
        help="Local real benchmark dataset zip. Overrides --dataset-url when --dataset real is used.",
        path="file",
    )
    dataset_url: str = param(
        DEFAULT_REAL_DATASET_URL,
        help="URL for the release-backed real benchmark dataset zip used by --dataset real.",
    )
    dataset_sha256: str | None = param(
        DEFAULT_REAL_DATASET_SHA256,
        help="Expected SHA-256 for --dataset-url downloads. Empty disables checksum validation.",
        doc="Expected SHA-256 of the dataset zip; empty or None checks none.",
    )
    dataset_cache_dir: Path | None = param(
        None,
        help="Directory for cached real benchmark dataset downloads.",
        doc="Folder for cached real dataset downloads (default: the dev "
        "download cache when enabled, else <outdir>/datasets).",
        path="directory",
    )


@dataclass(frozen=True, kw_only=True)
class DevFakeDataParams(Params):
    """Generate a small fake genome for tests: reference, reads and calls
    named ``fake*``, reproducible from ``seed``. Uses the build's installed
    reference when there is one."""

    COMMAND = "dev fake-data"

    coverage: float = param(1.0, help="Coverage depth (e.g. 30.0)")
    build: str = param(
        "hg38",
        help="Human genome build naming convention.",
        choices=tuple(BUILD_CHOICES),
    )
    types: str = param(
        "cram",
        help="Comma-separated list of types to generate (vcf, cram, bam, fastq, "
        "all). Default: cram",
        flags=("--type",),
        dest="type",
    )
    full_size: bool = param(
        False,
        help="Use real human chromosome lengths. The default scaled mode uses "
        "shorter chromosomes.",
        action="store_true",
    )
    legacy_bam: bool = param(
        False,
        help="Use the older scaled fake BAM generator. Slower and unavailable "
        "with --full-size, but includes randomized placement and indel CIGARs.",
        action="store_true",
    )
    seed: int = param(42, help="Random seed for reproducibility")
    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param("the current folder")
