"""Fast argv-to-handler wiring checks for every command.

Nothing is executed: dispatch is intercepted after parsing. Running the commands
against real tools on synthetic data is covered by tests/test_smoke_real_*.py.
"""

import argparse
import functools
import sys
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from wgsextract_cli.cli import parser as cli_parser
from wgsextract_cli.cli.parser import build_parser
from wgsextract_cli.core.config import settings
from wgsextract_cli.main import main

_REAL_BUILD_PARSER = cli_parser.build_parser


@functools.lru_cache(maxsize=16)
def _cached_parser(
    snapshot: tuple[tuple[str, str], ...], lazy: bool
) -> tuple[argparse.ArgumentParser, argparse.ArgumentParser]:
    del snapshot
    return _REAL_BUILD_PARSER(lazy=lazy)


def _fast_build_parser(
    *, lazy: bool = False
) -> tuple[argparse.ArgumentParser, argparse.ArgumentParser]:
    snapshot = tuple(
        sorted(
            (key, repr(value))
            for key, value in settings.items()
            if key != "state_directory"
        )
    )
    return _cached_parser(snapshot, lazy)


@pytest.fixture(autouse=True)
def _reuse_cli_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli_parser, "build_parser", _fast_build_parser)
    monkeypatch.setattr(sys.modules[__name__], "build_parser", _fast_build_parser)


COMMANDS: list[tuple[str, list[str]]] = [
    ("inspect", ["inspect", "--input", "{bam}"]),
    ("inspect --detailed", ["inspect", "--input", "{bam}", "--detailed"]),
    ("qc coverage", ["qc", "coverage", "--input", "{bam}"]),
    ("qc coverage --quick", ["qc", "coverage", "--quick", "--input", "{bam}"]),
    ("reads sort", ["reads", "sort", "--input", "{bam}"]),
    ("reads index", ["reads", "index", "--input", "{bam}"]),
    ("reads unindex", ["reads", "unindex", "--input", "{bam}"]),
    ("reads unsort", ["reads", "unsort", "--input", "{bam}"]),
    ("reads convert cram", ["reads", "convert", "--to", "cram", "--input", "{bam}"]),
    ("reads convert bam", ["reads", "convert", "--to", "bam", "--input", "{bam}"]),
    (
        "reads convert fastq",
        [
            "reads",
            "convert",
            "--to",
            "fastq",
            "--input",
            "{bam}",
            "--r1",
            "out.r1",
            "--r2",
            "out.r2",
        ],
    ),
    ("inspect build", ["inspect", "build", "--input", "{bam}"]),
    ("reads subset", ["reads", "subset", "--input", "{bam}", "-f", "0.1"]),
    (
        "consensus mt",
        ["consensus", "mt", "--input", "{bam}", "--ref", "{ref}"],
    ),
    (
        "reads extract --region y",
        ["reads", "extract", "--region", "y", "--input", "{bam}", "--ref", "{ref}"],
    ),
    (
        "reads extract --region unmapped",
        ["reads", "extract", "--region", "unmapped", "--input", "{bam}"],
    ),
    (
        "reads extract --region mt",
        ["reads", "extract", "--region", "mt", "--input", "{bam}", "--ref", "{ref}"],
    ),
    ("call small", ["call", "small", "--input", "{bam}", "--ref", "{ref}"]),
    (
        "call small --variants indel",
        ["call", "small", "--variants", "indel", "--input", "{bam}", "--ref", "{ref}"],
    ),
    (
        "annotate custom",
        [
            "annotate",
            "custom",
            "--input",
            "{vcf}",
            "--ann-vcf",
            "{vcf}",
            "--cols",
            "ID",
        ],
    ),
    ("vcf filter", ["vcf", "filter", "--input", "{vcf}", "--expr", "QUAL>30"]),
    (
        "vcf filter --gene",
        ["vcf", "filter", "--input", "{vcf}", "--ref", "{dir}", "--gene", "BRCA1"],
    ),
    ("call cnv", ["call", "cnv", "--input", "{bam}", "--ref", "{ref}"]),
    ("call sv", ["call", "sv", "--input", "{bam}", "--ref", "{ref}"]),
    (
        "call small --caller freebayes",
        [
            "call",
            "small",
            "--caller",
            "freebayes",
            "--input",
            "{bam}",
            "--ref",
            "{ref}",
        ],
    ),
    (
        "vcf trio",
        [
            "vcf",
            "trio",
            "--proband",
            "{vcf}",
            "--mother",
            "{vcf}",
            "--father",
            "{vcf}",
            "--mode",
            "denovo",
        ],
    ),
    ("microarray make", ["microarray", "make", "--input", "{bam}", "--ref", "{ref}"]),
    (
        "lineage mt",
        ["lineage", "mt", "--input", "{vcf}", "--haplogrep-path", "x.jar"],
    ),
    (
        "lineage y",
        [
            "lineage",
            "y",
            "--input",
            "{bam}",
            "--pos-file",
            "fake.txt",
        ],
    ),
    ("lineage y-str", ["lineage", "y-str", "--input", "{bam}"]),
    ("reads repair", ["reads", "repair", "--input", "{bam}"]),
    ("vcf repair", ["vcf", "repair", "--source", "ftdna", "--input", "{vcf}"]),
    ("qc fastp", ["qc", "fastp", "--r1", "{fastq}", "--r2", "{fastq}"]),
    ("qc fastqc", ["qc", "fastqc", "--input", "{bam}"]),
    ("qc vcf", ["qc", "vcf", "--input", "{vcf}"]),
    (
        "reads align dog",
        ["reads", "align", "--r1", "{fastq}", "--species", "dog", "--ref", "{ref}"],
    ),
    ("ref get url", ["ref", "get", "--url", "http://fake", "--out", "out.fa"]),
    ("ref index", ["ref", "index", "--ref", "fake.fa"]),
    ("ref list", ["ref", "list"]),
    ("data get gene-map", ["data", "get", "gene-map"]),
    (
        "reads align",
        ["reads", "align", "--ref", "{ref}", "--r1", "{fastq}", "--r2", "{fastq}"],
    ),
    ("vep", ["annotate", "vep", "--input", "{vcf}", "--format", "vcf"]),
    ("data get vep", ["data", "get", "vep", "--assembly", "GRCh38"]),
    ("sign create", ["sign", "create", "{bam}"]),
    ("sign verify", ["sign", "verify", "{dir}/SHA256SUMS"]),
    ("health cyp2d6", ["health", "cyp2d6", "--input", "{bam}"]),
    ("health smn", ["health", "smn", "--input", "{bam}"]),
    ("health hla", ["health", "hla", "--input", "{bam}", "--hla-index", "x.fa"]),
    ("health repeats", ["health", "repeats", "--input", "{bam}", "--sex", "male"]),
]


def _leaf_parsers(
    parser: argparse.ArgumentParser, path: tuple[str, ...] = ()
) -> Iterator[tuple[tuple[str, ...], argparse.ArgumentParser]]:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, sub in action.choices.items():
                yield from _leaf_parsers(sub, (*path, name))
            return
    yield path, parser


def test_help(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--help"])
    assert exc.value.code in (0, None)
    assert "usage" in capsys.readouterr().out.lower()


def test_every_leaf_command_has_a_handler() -> None:
    parser, _ = build_parser()
    leaves = [path for path, _ in _leaf_parsers(parser) if path]
    assert leaves
    for path, sub in _leaf_parsers(parser):
        if path:
            assert callable(sub.get_default("func")), " ".join(path)


@pytest.mark.parametrize(
    "args", [pytest.param(args, id=name) for name, args in COMMANDS]
)
def test_command_dispatch(args: list[str], tmp_path: Path) -> None:
    paths = {
        "dir": str(tmp_path),
        "bam": str(tmp_path / "fake.bam"),
        "ref": str(tmp_path / "fake_ref.fa"),
        "fastq": str(tmp_path / "dummy.fastq"),
        "vcf": str(tmp_path / "dummy.vcf.gz"),
    }
    argv = ["--outdir", paths["dir"], *(a.format(**paths) for a in args)]
    with patch("wgsextract_cli.cli.dispatch.dispatch_command") as dispatch:
        main(argv)
    dispatch.assert_called_once()
    parsed = dispatch.call_args.args[0]
    assert callable(parsed.func)
    assert parsed.func.__module__.startswith("wgsextract_cli.commands")
    assert parsed.outdir == paths["dir"]
    for flag, key in (("--input", "input"), ("--ref", "ref")):
        if flag in argv:
            assert getattr(parsed, key) == argv[argv.index(flag) + 1]
