"""CLI usage errors and invalid inputs must exit cleanly: no traceback, a message,
and a non-zero exit code. Entry-point and stdin cases run as real subprocesses;
argument and directory rejections run through the CLI entry point in-process."""

import functools
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.lineage_test_helpers import run_cli_in_process
from tests.smoke_utils import run_cli
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli.cli import parser as cli_parser
from wgsextract_cli.core import dependencies
from wgsextract_cli.core.config import settings

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

_REAL_BUILD_PARSER = cli_parser.build_parser


@functools.lru_cache(maxsize=16)
def _cached_parser(
    snapshot: tuple[tuple[str, str], ...], lazy: bool
) -> tuple[Any, Any]:
    del snapshot
    return _REAL_BUILD_PARSER(lazy=lazy)


def _fast_build_parser(*, lazy: bool = False) -> tuple[Any, Any]:
    snapshot = tuple(
        sorted(
            (key, repr(value))
            for key, value in settings.items()
            if key != "state_directory"
        )
    )
    return _cached_parser(snapshot, lazy)


@pytest.fixture(scope="module", autouse=True)
def _keep_pixi_caches(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Avoid re-running ``pixi info --json`` on every in-process config reload."""
    real_clear = dependencies.clear_pixi_caches
    pixi_cfg = tmp_path_factory.mktemp("robustness-pixi") / "config.toml"
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("PIXI_CONFIG_FILE", str(pixi_cfg))
        mp.setattr(dependencies, "clear_pixi_caches", lambda: None)
        try:
            yield
        finally:
            real_clear()


@pytest.fixture(autouse=True)
def _reuse_lazy_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli_parser, "build_parser", _fast_build_parser)


# Generous ceiling: the point is "exits instead of hanging", and a cold
# interpreter start on Windows CI can take several seconds.
TIMEOUT = 60

# Subcommands invoked without their required inputs.
BARE_COMMANDS = [
    ["info"],
    ["info", "--detailed"],
    ["info", "calculate-coverage"],
    ["info", "coverage-sample"],
    ["info", "chip"],
    ["reads", "sort"],
    ["reads", "index"],
    ["reads", "unindex"],
    ["reads", "unsort"],
    ["bam", "to-cram"],
    ["bam", "to-bam"],
    ["bam", "unalign"],
    ["bam", "identify"],
    ["reads", "subset"],
    ["extract", "mito"],
    ["extract", "ydna"],
    ["reads", "extract", "--region", "unmapped"],
    ["call", "small"],
    ["call", "small", "--variants", "indel"],
    ["annotate", "custom"],
    ["vcf", "filter"],
    ["qc", "vcf"],
    ["qc", "fastp"],
    ["qc", "fastqc"],
    ["qc", "coverage-wgs"],
    ["qc", "coverage-wes"],
    ["microarray"],
    ["lineage", "mt"],
    ["lineage", "y"],
    ["lineage", "y-str"],
    ["pet-align"],
    ["ref", "download"],
    ["ref", "index"],
    ["reads", "align"],
]

# Commands given a directory where a file is expected ("{dir}").
DIRECTORY_INPUTS = [
    ["--input", "{dir}", "info"],
    ["--input", "{dir}", "info", "--detailed"],
    ["--input", "{dir}", "info", "calculate-coverage"],
    ["--input", "{dir}", "info", "coverage-sample"],
    ["--input", "{dir}", "info", "chip"],
    ["--input", "{dir}", "reads", "sort"],
    ["--input", "{dir}", "reads", "index"],
    ["--input", "{dir}", "reads", "unindex"],
    ["--input", "{dir}", "reads", "unsort"],
    ["--input", "{dir}", "bam", "to-cram"],
    ["--input", "{dir}", "bam", "to-bam"],
    ["--input", "{dir}", "bam", "unalign", "--r1", "r1", "--r2", "r2"],
    ["--input", "{dir}", "bam", "identify"],
    ["--input", "{dir}", "reads", "subset", "-f", "0.1"],
    ["--input", "{dir}", "extract", "mito"],
    ["--input", "{dir}", "extract", "ydna"],
    [
        "--input",
        "{dir}",
        "reads",
        "extract",
        "--region",
        "unmapped",
        "--r1",
        "u1",
        "--r2",
        "u2",
    ],
    ["--input", "{dir}", "call", "small"],
    ["--input", "{dir}", "call", "small", "--variants", "indel"],
    ["--input", "{dir}", "annotate", "custom", "--ann-vcf", "{dir}", "--cols", "ID"],
    ["--input", "{dir}", "vcf", "filter", "--expr", "QUAL>30"],
    ["--input", "{dir}", "qc", "vcf"],
    ["--input", "{dir}", "qc", "coverage-wgs"],
    ["--input", "{dir}", "qc", "coverage-wes", "--bed", "{dir}"],
    ["--input", "{dir}", "microarray"],
    ["--input", "{dir}", "lineage", "mt"],
    ["--input", "{dir}", "lineage", "y"],
    ["--input", "{dir}", "lineage", "y-str"],
    ["--input", "{dir}", "reads", "repair"],
    ["--input", "{dir}", "vcf", "repair", "--source", "ftdna"],
    ["qc", "fastp", "--r1", "{dir}"],
    ["qc", "fastqc", "--fastq", "{dir}"],
    ["pet-align", "--r1", "{dir}", "--species", "dog", "--ref", "{dir}"],
    ["ref", "download", "--url", "http://fake", "--out", "{dir}"],
    ["--ref", "{dir}", "ref", "index"],
    ["reads", "align", "--r1", "{dir}"],
]


def _assert_clean_failure(args: list[str]) -> str:
    rc, stdout, stderr = run_cli_in_process(args, stdin_str="")
    output = stdout + stderr
    assert "Traceback" not in output, output
    assert output.strip(), f"wgsextract {' '.join(args)} printed nothing"
    assert rc != 0, f"wgsextract {' '.join(args)} exited 0:\n{output}"
    return stderr


def test_help_exits_zero() -> None:
    rc, stdout, stderr = run_cli(["--help"], timeout=TIMEOUT)
    assert rc == 0
    assert "Traceback" not in stdout + stderr
    assert "usage" in stdout.lower()


@pytest.mark.parametrize(
    "argv", [["reads", "repair"], ["vcf", "repair", "--source", "ftdna"]], ids=" ".join
)
def test_repair_accepts_empty_stdin(argv: list[str]) -> None:
    rc, stdout, stderr = run_cli(argv, stdin_str="", timeout=TIMEOUT)
    assert "Traceback" not in stdout + stderr
    assert rc == 0, stderr


@pytest.mark.parametrize("args", BARE_COMMANDS, ids=" ".join)
def test_missing_inputs_fail_cleanly(args: list[str]) -> None:
    _assert_clean_failure(args)


@pytest.mark.parametrize("args", DIRECTORY_INPUTS, ids=" ".join)
def test_directory_inputs_fail_cleanly(args: list[str], tmp_path: Path) -> None:
    directory = tmp_path / "is_a_directory"
    directory.mkdir()
    _assert_clean_failure([a.replace("{dir}", str(directory)) for a in args])


@pytest.mark.parametrize(
    "args",
    [
        ["reads", "align", "--ref", "{dir}"],
        ["qc", "fastp"],
        ["pet-align", "--species", "dog", "--ref", "{dir}"],
    ],
    ids=" ".join,
)
def test_missing_r1_is_reported(args: list[str], tmp_path: Path) -> None:
    stderr = _assert_clean_failure([a.replace("{dir}", str(tmp_path)) for a in args])
    assert "--r1 is required" in stderr
