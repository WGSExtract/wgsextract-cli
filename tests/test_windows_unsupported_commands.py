import logging
import sys
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path
from typing import Any

import pytest

from tests.vcf_pipeline_helpers import _command_names_snapshot
from wgsextract_cli import api
from wgsextract_cli.api._params import Params
from wgsextract_cli.cli import dispatch
from wgsextract_cli.cli.parser import build_parser, parse_args
from wgsextract_cli.cli.platform_support import verify_platform_support
from wgsextract_cli.core import native_deepvariant, windows_arm64
from wgsextract_cli.core.config import settings

UNSUPPORTED = [
    (["annotate", "phylop"], "pyBigWig"),
    (["annotate", "gerp"], "pyBigWig"),
    (["data", "get", "phylop"], "pyBigWig"),
    (["data", "get", "gerp"], "pyBigWig"),
    (["call", "cnv"], "delly"),
    (["call", "sv"], "delly"),
    (["call", "sv", "--caller", "pbsv"], "pbsv"),
    (["call", "sv", "--caller", "sniffles"], "sniffles"),
    (["call", "sv", "--pacbio"], "pbsv/sniffles"),
    (["call", "small", "--caller", "freebayes"], "FreeBayes"),
    (["call", "small", "--caller", "deepvariant"], "DeepVariant"),
    (["annotate", "vep", "--engine", "ensembl"], "Ensembl VEP"),
    (["data", "get", "vep", "--engine", "ensembl"], "Ensembl VEP"),
    (["data", "check", "vep", "--engine", "ensembl"], "Ensembl VEP"),
    (["health", "cyp2d6"], "Cyrius"),
    (["health", "hla"], "T1K"),
    (["health", "smn"], "SMNCopyNumberCaller"),
    (["health", "repeats"], "ExpansionHunter"),
    (["qc", "contamination"], "VerifyBamID2"),
    (["reads", "align", "--aligner", "pbmm2"], "pbmm2"),
    (["reads", "realign", "--aligner", "pbmm2"], "pbmm2"),
]


@pytest.fixture(autouse=True)
def no_native_deepvariant(monkeypatch: pytest.MonkeyPatch) -> None:
    """No wgse-deepvariant here; its Windows selection has its own tests, and
    shutil.which can't look for one on a simulated Windows."""
    monkeypatch.setattr(native_deepvariant, "installed", lambda: None)


@pytest.fixture
def genome(tmp_path: Path) -> Path:
    """A genome folder in the library: `--genome joe` writes its
    genome-config.toml and makes it the output folder once resolved."""
    folder = tmp_path / "library" / "joe"
    folder.mkdir(parents=True)
    settings["genome_library"] = str(folder.parent)
    return folder


# Settings keys verified never read by build_parser or command registration
# (phylop_tsv_path IS a Params config_key and stays in the snapshot).
_PARSER_IGNORED_SETTINGS = frozenset(
    {"state_directory", "reference_library", "genome_library"}
)


def _parser_settings_snapshot() -> tuple[tuple[str, str], ...]:
    return tuple(
        sorted(
            (key, repr(value))
            for key, value in settings.items()
            if key not in _PARSER_IGNORED_SETTINGS
        )
    )


@lru_cache(maxsize=8)
def _cached_lazy_parser(
    settings_snapshot: tuple[tuple[str, str], ...],
    command_names: tuple[tuple[str, str], ...],
) -> tuple[Any, Any]:
    del settings_snapshot, command_names
    return build_parser(lazy=True)


def _dispatch(
    argv: list[str], platform: str, monkeypatch: pytest.MonkeyPatch
) -> int | str | None:
    """Run a command line through dispatch as `platform`; its exit code."""
    args, explicit = parse_args(
        *_cached_lazy_parser(_parser_settings_snapshot(), _command_names_snapshot()),
        argv,
    )
    monkeypatch.setattr(sys, "platform", platform)
    try:
        dispatch.dispatch_command(args, explicit)
    except SystemExit as e:
        return e.code
    return 0


@pytest.mark.parametrize(("command", "tool"), UNSUPPORTED)
def test_unsupported_windows_command_fails_before_work(
    command: list[str],
    tool: str,
    genome: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Windows ARM64 has its own messages (test_windows_arm64.py).
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: 0x8664)
    outdir = tmp_path / "must-not-exist"
    argv = [*command, "--genome", "joe", "--input", "missing.bam",
            "--outdir", str(outdir)]  # fmt: skip
    with caplog.at_level(logging.ERROR):
        code = _dispatch(argv, "win32", monkeypatch)
    # Only an option choice (--aligner pbmm2) is a usage error; whole commands fail.
    assert code == (2 if "--aligner" in command else 1)
    assert f"{tool} is not supported on Windows" in caplog.text
    assert "unexpected error" not in caplog.text.lower()
    assert not outdir.exists()
    assert list(genome.iterdir()) == []


@pytest.mark.parametrize(
    "command",
    [
        ["reads", "align", "--gpu"],
        ["reads", "realign", "--gpu"],
        ["call", "small", "--caller", "gatk", "--gpu"],
        ["call", "small", "--caller", "deepvariant", "--gpu"],
    ],
)
@pytest.mark.parametrize("platform", ["win32", "darwin"])
def test_gpu_modes_fail_before_work_on_non_linux(
    command: list[str],
    platform: str,
    genome: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.ERROR):
        code = _dispatch([*command, "--genome", "joe"], platform, monkeypatch)
    assert code == 2
    assert "--gpu is not supported on this platform" in caplog.text
    assert list(genome.iterdir()) == []


def _passes_platform_check(
    argv: list[str], platform: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The command line gets past the platform check: dispatch refuses
    nothing for it. Running the command itself would need the platform's tools,
    which a faked sys.platform can't find."""
    args, _ = parse_args(
        *_cached_lazy_parser(_parser_settings_snapshot(), _command_names_snapshot()),
        argv,
    )
    monkeypatch.setattr(sys, "platform", platform)
    verify_platform_support(args)


@pytest.mark.parametrize("extension", [".tsv.gz", ".vcf.gz"])
@pytest.mark.parametrize("source", ["explicit", "config", "library"])
def test_windows_phylop_tables_remain_supported(
    extension: str,
    source: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library = tmp_path / "hg38"
    library.mkdir()
    resource = library / f"phylop_hg38{extension}"
    resource.touch()
    settings["reference_library"] = str(library)
    argv = ["annotate", "phylop"]
    if source == "explicit":
        argv += ["--phylop-file", str(resource)]
    elif source == "config":
        settings["phylop_tsv_path"] = str(resource)
    _passes_platform_check(argv, "win32", monkeypatch)


@pytest.mark.parametrize("dataset", ["phylop", "gerp"])
def test_windows_data_check_of_score_tracks_remains_supported(
    dataset: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Only `data get` downloads a bigWig; `data check` replaces
    # `ref status --verify-resource`, which Windows never refused.
    _passes_platform_check(["data", "check", dataset], "win32", monkeypatch)


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_windows_restrictions_do_not_change_unix_dispatch(
    platform: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _passes_platform_check(["annotate", "phylop"], platform, monkeypatch)


def test_issue_629_acmg_packaging_removes_windows_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _passes_platform_check(["health", "acmg", "--research-acmg"], "win32", monkeypatch)


@pytest.mark.parametrize(
    ("argv", "params_factory"),
    [
        (
            ["data", "remove", "vep", "--engine", "ensembl"],
            lambda: api.DataRemoveParams(dataset="vep", engine="ensembl"),
        ),
        (
            ["data", "remove", "phylop"],
            lambda: api.DataRemoveParams(dataset="phylop"),
        ),
        (
            ["data", "remove", "gerp"],
            lambda: api.DataRemoveParams(dataset="gerp"),
        ),
    ],
)
def test_windows_cleanup_deletes_remain_supported(
    argv: list[str],
    params_factory: Callable[[], Params],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _passes_platform_check(argv, "win32", monkeypatch)
    monkeypatch.setattr(sys, "platform", "win32")
    verify_platform_support(params_factory())
